"""OpenAI Responses over HTTP, replaying full history without stored responses."""

import re
from collections.abc import AsyncGenerator, AsyncIterator
from uuid import uuid4

from ..apply_patch import TOOL_NAME as APPLY_PATCH
from ..model_client import (
    AssistantMessage, AssistantPhase, AssistantTextDelta, Completed, ModelOutputItem, ModelResponseEnd, ResponseStatus,
    OutputItemDone, SamplingEvent, SamplingRequest, ToolOutput,
)
from ..model_info import ReasoningLevel
from ..process_manager import ShellBatchOutput, ShellCommandResult
from ..tool_types import CustomToolPayload, PatchOperationPayload, ShellBatchPayload, ToolCall
from ..unified_exec import EXEC_COMMAND
from ._common import (
    AssistantResponse, ModelAdapter, NativeItem, WireTools, array, as_object, call_arguments,
    history_groups, json_text, required_string, result_data, result_image, supports_openai_strict_tools,
    usage_counts, user_text, wire_name,
)
from ._sse import JsonObject, ModelAPIError, api_error
from ._tool_capabilities import ToolCapability


_NATIVE_PATCH_MODELS = frozenset({
    "gpt-5.1", "gpt-5.2", "gpt-5.4", "gpt-5.4-mini", "gpt-5.4-pro", "gpt-5.5",
    "gpt-5.6-cyber", "gpt-5.6-luna", "gpt-5.6-sol", "gpt-5.6-terra",
    "gpt-6-astra", "gpt-6-cyber", "gpt-6-luna", "gpt-6-sol",
    "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol",
})
_NATIVE_SHELL_MODELS = frozenset({
    "gpt-5.1", "gpt-5.2", "gpt-5.4", "gpt-5.4-mini", "gpt-5.4-pro", "gpt-5.5", "gpt-6.2-astra",
})
_OPTIONAL_CALL_TYPES = {
    "apply_patch_call": "apply_patch_call", "apply_patch_call_output": "apply_patch_call",
    "custom_tool_call": "custom_tool_call", "custom_tool_call_output": "custom_tool_call",
    "shell_call": "shell_call", "shell_call_output": "shell_call",
}


def _shell_output(call: ToolCall, output: ToolOutput) -> JsonObject:
    assert isinstance(call.payload, ShellBatchPayload)
    action = call.payload.action
    limit = action.get("max_output_length") if isinstance(action, dict) else None
    if type(limit) is not int or not 0 <= limit < 2**64:
        limit = None
    remaining = limit
    result = output.result
    commands = result.commands if isinstance(result, ShellBatchOutput) else (
        ShellCommandResult(stdout="", stderr=result_data(output).get("error", "Shell batch failed"), exit_code=1),
    )
    outputs = []
    for command in commands:
        stdout, stderr = command.stdout, command.stderr
        if remaining is not None:
            stdout, stderr = stdout[:remaining], stderr[:max(0, remaining - len(stdout))]
            remaining -= len(stdout) + len(stderr)
        outputs.append({
            "stdout": stdout, "stderr": stderr,
            "outcome": (
                {"type": "timeout"} if command.timed_out else {"type": "exit", "exit_code": command.exit_code}
            ),
        })
    output = {"type": "shell_call_output", "call_id": call.call_id, "output": outputs}
    if limit is not None:
        output["max_output_length"] = limit
    return output


class ResponsesAdapter(ModelAdapter):
    protocol = "responses"
    default_base_url = "https://api.openai.com/v1"
    api_key_header = "Authorization"
    api_key_prefix = "Bearer "

    def request_path(self, request: SamplingRequest) -> str:
        return "/responses"

    def _supports_freeform(self, request: SamplingRequest) -> bool:
        return request.model_selection.model_id.rsplit("/", 1)[-1].startswith(
            ("gpt-5", "gpt-6", "codex"),
        )

    def _native_for_replay(
        self, item: ModelOutputItem, request: SamplingRequest, supported_types: set[str],
    ) -> JsonObject | None:
        native = self.native(item, request)
        if native is not None:
            item_type = native.get("type")
            if isinstance(item_type, str):
                call_type = _OPTIONAL_CALL_TYPES.get(item_type)
                if call_type is not None and call_type not in supported_types:
                    return None
        return native

    def request_body(self, request: SamplingRequest, tools: WireTools) -> JsonObject:
        freeform = self._supports_freeform(request) and tools.use(ToolCapability.CUSTOM)
        model = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", request.model_selection.model_id.rsplit("/", 1)[-1])
        native_patch = model in _NATIVE_PATCH_MODELS and tools.use(ToolCapability.NATIVE_PATCH)
        native_shell = model in _NATIVE_SHELL_MODELS and tools.use(ToolCapability.NATIVE_SHELL)
        supported_types = {
            kind for kind, enabled in (
                ("custom_tool_call", freeform), ("apply_patch_call", native_patch), ("shell_call", native_shell),
            ) if enabled
        }
        items: list[JsonObject] = []
        for group in history_groups(request.history):
            if not isinstance(group, AssistantResponse):
                items.append({"role": "user", "content": user_text(group)})
                continue
            response_items: list[JsonObject] = []
            for item in group.items:
                native = self._native_for_replay(item, request, supported_types)
                if native is not None:
                    response_items.append(native)
                elif isinstance(item, AssistantMessage):
                    response_items.append({"role": "assistant", "content": item.text})
                elif isinstance(item, ToolCall):
                    response_items.append({
                        "type": "function_call", "call_id": item.call_id,
                        "name": wire_name(item.tool_name), "arguments": call_arguments(item),
                    })
            if group.end is None or group.end.status is not ResponseStatus.COMPLETED:
                # A cut stream can leave completed reasoning without the output
                # item the API requires to follow it. Keep it in local history.
                while response_items and response_items[-1].get("type") == "reasoning":
                    response_items.pop()
            items.extend(response_items)
            images: list[JsonObject] = []
            for call, output in group.paired_results():
                native = self._native_for_replay(call, request, supported_types)
                if native is not None and native.get("type") == "shell_call":
                    items.append(_shell_output(call, output))
                    continue
                data = result_data(output)
                if native is not None and native.get("type") == "apply_patch_call":
                    items.append({
                        "type": "apply_patch_call_output", "call_id": call.call_id,
                        "status": "failed" if "error" in data else "completed",
                        "output": json_text(data),
                    })
                    continue
                output_type = (
                    "custom_tool_call_output" if native and native.get("type") == "custom_tool_call"
                    else "function_call_output"
                )
                contents: str | list[JsonObject] = json_text(data)
                if (image := result_image(output, request)) is not None:
                    detail = "original" if (
                        image.detail == "original" and request.model_info.supports_image_detail_original
                        and tools.use(ToolCapability.ORIGINAL_DETAIL)
                    ) else "high"
                    image_part = {"type": "input_image", "image_url": image.data_url, "detail": detail}
                    if tools.use(ToolCapability.IMAGE_RESULT):
                        contents = [{"type": "input_text", "text": contents}, image_part]
                    else:
                        images.extend([
                            {"type": "input_text", "text": f"Image from tool result {call.call_id}: {image.path}"},
                            image_part,
                        ])
                items.append({
                    "type": output_type, "call_id": call.call_id,
                    "output": contents,
                })
            if images:
                items.append({"role": "user", "content": images})
        if (
            request.history and isinstance(end := request.history[-1], ModelResponseEnd)
            and end.status is ResponseStatus.DISCONNECTED
            and items and items[-1].get("role") == "assistant"
        ):
            items.append({"role": "user", "content": "Continue from where you stopped."})
        body: JsonObject = {
            "model": request.model_selection.model_id, "input": items,
            "stream": True, "store": False,
        }
        if request.model_info.supports_reasoning is not False:
            body["include"] = ["reasoning.encrypted_content"]
            level = request.turn.reasoning_level
            if level is not None and level is not ReasoningLevel.AUTO:
                body["reasoning"] = {"effort": level.value}
        if tools.declarations:
            strict = supports_openai_strict_tools(request.model_selection.model_id)
            declarations = []
            for declaration in tools.declarations:
                if (
                    native_patch and declaration["name"] == APPLY_PATCH.name
                    and "environment_id" not in declaration["parameters"].get("properties", {})
                ):
                    declarations.append({"type": "apply_patch"})
                    continue
                grammar = tools.freeform_grammars.get(declaration["name"]) if freeform else None
                if grammar is None:
                    function = tools.openai_function(declaration, strict=strict)
                    function = {"type": "function", "strict": False, **function}
                    if (
                        model.startswith(("gpt-5", "gpt-6", "codex"))
                        and (schema := tools.output_schemas.get(declaration["name"])) is not None
                        and tools.use(ToolCapability.OUTPUT_SCHEMA)
                    ):
                        function["output_schema"] = schema
                    declarations.append(function)
                else:
                    declarations.append({
                        "type": "custom", "name": declaration["name"], "description": declaration["description"],
                        "format": {"type": "grammar", "syntax": "lark", "definition": grammar},
                    })
            if native_shell and tools.accepts_shell_batch:
                declarations.append({"type": "shell", "environment": {"type": "local"}})
            body["tools"] = declarations
            if request.model_info.supports_parallel_tool_calls is False:
                body["parallel_tool_calls"] = False
        if self.instructions:
            body["instructions"] = self.instructions
        if (limit := self.output_limit(request)) is not None:
            body["max_output_tokens"] = limit
        return body

    def _item(
        self, request: SamplingRequest, tools: WireTools, item: JsonObject,
        *, message_id: str | None,
    ) -> SamplingEvent | None:
        if item.get("status") not in (None, "completed"):
            return None
        match item.get("type"):
            case "shell_call":
                environment = item.get("environment")
                if environment is not None and as_object(environment, "shell environment").get("type") != "local":
                    return self.opaque(request, item)
                call_id = required_string(item.get("call_id"), "tool call ID")
                return OutputItemDone(ToolCall(
                    tool_name=EXEC_COMMAND, call_id=call_id, delivery_id=uuid4().hex,
                    payload=ShellBatchPayload(item.get("action")),
                    continuation_state=NativeItem(self.protocol, request.model_selection, item),
                ))
            case "apply_patch_call":
                call_id = required_string(item.get("call_id"), "tool call ID")
                return OutputItemDone(ToolCall(
                    tool_name=APPLY_PATCH, call_id=call_id, delivery_id=uuid4().hex,
                    payload=PatchOperationPayload(item.get("operation")),
                    continuation_state=NativeItem(self.protocol, request.model_selection, item),
                ))
            case "custom_tool_call":
                text = item.get("input")
                if not isinstance(text, str):
                    raise ModelAPIError("Responses custom_tool_call has no input string")
                name = required_string(item.get("name"), "tool name")
                call_id = required_string(item.get("call_id"), "tool call ID")
                return OutputItemDone(ToolCall(
                    tool_name=tools.resolve(name), call_id=call_id, delivery_id=uuid4().hex,
                    payload=CustomToolPayload(text),
                    continuation_state=NativeItem(self.protocol, request.model_selection, item),
                ))
            case "function_call":
                arguments = item.get("arguments")
                if not isinstance(arguments, str):
                    raise ModelAPIError("Responses function_call has no arguments string")
                return self.call(
                    request, tools, item, name=item.get("name"), call_id=item.get("call_id"),
                    arguments=arguments,
                )
            case "message" if item.get("role") == "assistant":
                parts = array(item.get("content"), "Responses assistant content")
                text = "".join(
                    part.get("text", "") if part.get("type") == "output_text"
                    else part.get("refusal", "") if part.get("type") == "refusal" else ""
                    for part in parts if isinstance(part, dict)
                )
                if text:
                    phase = {
                        "commentary": AssistantPhase.COMMENTARY,
                        "partial_answer": AssistantPhase.PARTIAL_ANSWER,
                    }.get(item.get("phase"), AssistantPhase.FINAL_ANSWER)
                    return self.text(request, item, text, phase=phase, message_id=message_id)
        return self.opaque(request, item)

    async def decode(
        self, request: SamplingRequest, tools: WireTools, events: AsyncIterator[JsonObject | None],
    ) -> AsyncGenerator[SamplingEvent, None]:
        seen_indices: set[int] = set()
        seen_ids: set[str] = set()
        done_items: list[tuple[JsonObject, object]] = []
        message_ids: dict[str | int, str] = {}
        has_calls = False

        def message_id(item_id: object, index: object) -> str | None:
            keys: list[str | int] = []
            if isinstance(item_id, str) and item_id:
                keys.append(item_id)
            if type(index) is int:
                keys.append(index)
            if not keys:
                return None
            value = next((message_ids[key] for key in keys if key in message_ids), None)
            if value is None:
                value = uuid4().hex
            for key in keys:
                message_ids[key] = value
            return value

        def accept(item: JsonObject, index: object) -> SamplingEvent | None:
            nonlocal has_calls
            item_id = item.get("id")
            if type(index) is int and index in seen_indices:
                return None
            if isinstance(item_id, str) and item_id in seen_ids:
                return None
            result = self._item(
                request, tools, item, message_id=message_id(item_id, index),
            )
            if result is not None:
                if type(index) is int:
                    seen_indices.add(index)
                if isinstance(item_id, str):
                    seen_ids.add(item_id)
                has_calls |= isinstance(result, OutputItemDone) and isinstance(result.item, ToolCall)
            return result

        async for event in events:
            if event is None:
                break
            if event.get("error") is not None:
                raise api_error(event)
            match event.get("type"):
                case "response.output_text.delta" | "response.refusal.delta":
                    fragment = event.get("delta")
                    if not isinstance(fragment, str):
                        raise ModelAPIError("invalid Responses text delta")
                    index, item_id = event.get("output_index"), event.get("item_id")
                    if (type(index) is int and index in seen_indices) or (
                        isinstance(item_id, str) and item_id in seen_ids
                    ):
                        continue
                    if fragment and (display_id := message_id(item_id, index)) is not None:
                        yield AssistantTextDelta(display_id, fragment)
                case "response.output_item.done":
                    item = as_object(event.get("item"), "Responses output item")
                    done_items.append((item, event.get("output_index")))
                case "response.completed":
                    response = as_object(event.get("response"), "completed Responses response")
                    output = array(response.get("output", []), "Responses output")
                    if output:
                        items = [(as_object(item, "Responses output item"), index) for index, item in enumerate(output)]
                    elif all(type(index) is int for _, index in done_items):
                        items = sorted(done_items, key=lambda entry: entry[1])
                    else:
                        items = done_items
                    for item, index in items:
                        if (result := accept(item, index)) is not None:
                            yield result
                    end_turn = response.get("end_turn")
                    yield Completed(
                        end_turn=end_turn if type(end_turn) is bool else not has_calls,
                        usage=usage_counts(response.get("usage"), "input_tokens", "output_tokens"),
                    )
                    return
                case "response.failed":
                    raise api_error(as_object(event.get("response"), "failed Responses response"))
                case "response.incomplete":
                    response = as_object(event.get("response"), "incomplete Responses response")
                    details = as_object(response.get("incomplete_details") or {}, "incomplete details")
                    reason = details.get("reason", "unknown")
                    raise ModelAPIError(f"Responses stopped with an incomplete response ({reason})")
                case "response.cancelled" | "response.canceled":
                    raise ModelAPIError("Responses cancelled the response")
                case "error":
                    raise api_error(event)
