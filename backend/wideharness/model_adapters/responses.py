"""OpenAI Responses HTTP operations and harness sampling projection."""

from collections.abc import AsyncGenerator, AsyncIterator
from hashlib import sha256
from uuid import uuid4

from ..apply_patch import TOOL_NAME as APPLY_PATCH
from ..model_client import (
    AssistantMessage, AssistantPhase, AssistantTextDelta, Completed, ModelOutputItem, ModelResponseEnd, ResponseStatus,
    OutputItemDone, SamplingEvent, SamplingRequest, ToolOutput,
)
from ..model_info import ReasoningLevel, ResponsesPatchMode
from ..process_manager import ShellBatchOutput
from ..tool_types import CustomToolPayload, PatchOperationPayload, ShellBatchPayload, ToolCall
from ..unified_exec import EXEC_COMMAND
from ._common import (
    AssistantResponse, ModelAdapter, WireTools, array, as_object, call_arguments,
    history_groups, json_text, output_tokens_without, required_string, resource_segment, result_data, result_image,
    usage_counts, usage_detail, user_images, user_text, wire_name,
)
from ._sse import JsonObject, ModelAPIError, NativeEvent, NativeResponse, StreamTiming, api_error


_OPTIONAL_CALL_TYPES = {
    "apply_patch_call": "apply_patch_call", "apply_patch_call_output": "apply_patch_call",
    "custom_tool_call": "custom_tool_call", "custom_tool_call_output": "custom_tool_call",
    "shell_call": "shell_call", "shell_call_output": "shell_call",
}


class _StreamedValue:
    __slots__ = ("digest", "first_text_ns", "first_prefix")

    def __init__(self) -> None:
        self.digest = sha256()
        self.first_text_ns: int | None = None
        self.first_prefix: str | None = None

    def append(self, fragment: str, received: int | None) -> None:
        self.digest.update(fragment.encode("utf-8", errors="surrogatepass"))
        if self.first_prefix is None and (visible := fragment.lstrip()):
            self.first_text_ns = received
            self.first_prefix = visible


def _shell_output(call: ToolCall, output: ToolOutput) -> JsonObject:
    assert isinstance(call.payload, ShellBatchPayload)
    action = call.payload.action
    limit = action.get("max_output_length") if isinstance(action, dict) else None
    if type(limit) is not int or not 0 <= limit < 2**64:
        limit = None
    remaining = limit
    result = output.result
    commands = result.commands if isinstance(result, ShellBatchOutput) else ()
    outputs = []
    for command in commands:
        if not command.timed_out and command.exit_code is None:
            break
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
    native_resource = "/responses"
    native_end_events = frozenset({
        "response.completed", "response.failed", "response.incomplete", "response.cancelled", "response.canceled",
    })

    def request_path(self, request: SamplingRequest) -> str:
        return self.native_resource

    def _response_path(self, response_id: str) -> str:
        return f"{self.native_resource}/{resource_segment(response_id, 'response ID')}"

    async def retrieve_native(self, response_id: str, *, query: JsonObject | None = None) -> NativeResponse:
        if query is not None and query.get("stream") not in (None, False):
            raise ValueError("use resume_native to stream a stored response")
        return await self._native_request("GET", self._response_path(response_id), query=query)

    def resume_native(
        self, response_id: str, *, starting_after: int | None = None, query: JsonObject | None = None,
    ) -> AsyncGenerator[NativeEvent, None]:
        """Stream an existing response, rather than submitting a new generation."""
        query = {} if query is None else dict(query)
        if query.get("stream", True) is not True or (starting_after is not None and "starting_after" in query):
            raise ValueError("conflicting response resume options")
        query["stream"] = True
        if starting_after is not None:
            if type(starting_after) is not int or starting_after < -1:
                raise ValueError("starting_after must be a sequence number")
            query["starting_after"] = starting_after
        return self._native_stream("GET", self._response_path(response_id), query=query)

    async def list_input_items_native(self, response_id: str, *, query: JsonObject | None = None) -> NativeResponse:
        return await self._native_request("GET", f"{self._response_path(response_id)}/input_items", query=query)

    async def delete_native(self, response_id: str) -> NativeResponse:
        return await self._native_request("DELETE", self._response_path(response_id))

    async def cancel_native(self, response_id: str) -> NativeResponse:
        return await self._native_request("POST", f"{self._response_path(response_id)}/cancel")

    async def compact_native(self, payload: JsonObject) -> NativeResponse:
        return await self._native_request("POST", f"{self.native_resource}/compact", payload=payload)

    async def count_input_tokens_native(self, payload: JsonObject) -> NativeResponse:
        return await self._native_request("POST", f"{self.native_resource}/input_tokens", payload=payload)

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
        model = request.model_info
        patch_mode = model.responses_patch_mode
        patch = next((tool for tool in tools.declarations if tool["name"] == APPLY_PATCH.name), None)
        native_patch = (patch_mode is ResponsesPatchMode.NATIVE and patch is not None
                        and "environment_id" not in patch["parameters"].get("properties", {}))
        freeform = patch_mode is ResponsesPatchMode.CUSTOM and APPLY_PATCH.name in tools.freeform_grammars
        native_shell = model.supports_native_shell is True and tools.accepts_shell_batch
        supported_types = {
            kind for kind, enabled in (
                ("custom_tool_call", freeform), ("apply_patch_call", native_patch), ("shell_call", native_shell),
            ) if enabled
        }
        items: list[JsonObject] = []
        for group in history_groups(request.history):
            if not isinstance(group, AssistantResponse):
                text = user_text(group)
                images = user_images(group)
                content = text
                if images:
                    content = [{"type": "input_text", "text": text}] if text else []
                    content.extend({"type": "input_image", "image_url": image.data_url} for image in images)
                items.append({"role": "user", "content": content})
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
                    ) else "high"
                    image_part = {"type": "input_image", "image_url": image.data_url, "detail": detail}
                    contents = [{"type": "input_text", "text": contents}, image_part]
                items.append({
                    "type": output_type, "call_id": call.call_id,
                    "output": contents,
                })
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
        if model.supports_encrypted_reasoning is True and model.supports_reasoning is True:
            body["include"] = ["reasoning.encrypted_content"]
        level = model.resolve_reasoning(request.turn.reasoning_level)
        if level is not None and level is not ReasoningLevel.AUTO:
            body["reasoning"] = {"effort": level.value}
        if tools.declarations:
            strict = model.supports_strict_tool_schemas is True
            declarations = []
            for declaration in tools.declarations:
                is_patch = declaration["name"] == APPLY_PATCH.name
                if is_patch and patch_mode is ResponsesPatchMode.DISABLED:
                    continue
                if native_patch and is_patch:
                    declarations.append({"type": "apply_patch"})
                    continue
                grammar = tools.freeform_grammars.get(declaration["name"]) if freeform and is_patch else None
                if grammar is None:
                    function = tools.openai_function(declaration, strict=strict)
                    function = {"type": "function", "strict": False, **function}
                    if (
                        model.supports_tool_output_schema is True
                        and (schema := tools.output_schemas.get(declaration["name"])) is not None
                    ):
                        function["output_schema"] = schema
                    declarations.append(function)
                else:
                    declarations.append({
                        "type": "custom", "name": declaration["name"], "description": declaration["description"],
                        "format": {"type": "grammar", "syntax": "lark", "definition": grammar},
                    })
            if native_shell:
                declarations.append({"type": "shell", "environment": {"type": "local"}})
            if declarations:
                body["tools"] = declarations
                if model.supports_parallel_tool_calls is False:
                    body["parallel_tool_calls"] = False
        if self.instructions:
            body["instructions"] = self.instructions
        if (limit := self.output_limit(request)) is not None:
            body["max_output_tokens"] = limit
        return body

    def _item(
        self, request: SamplingRequest, tools: WireTools, item: JsonObject,
        *, message_id: str | None, allow_incomplete_text: bool = False,
    ) -> SamplingEvent | None:
        status = item.get("status")
        if status not in (None, "completed") and not (
            allow_incomplete_text and status == "incomplete" and item.get("type") == "message"
            and item.get("role") == "assistant"
        ):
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
                    continuation_state=self.capture_native(request, item),
                ))
            case "apply_patch_call":
                call_id = required_string(item.get("call_id"), "tool call ID")
                return OutputItemDone(ToolCall(
                    tool_name=APPLY_PATCH, call_id=call_id, delivery_id=uuid4().hex,
                    payload=PatchOperationPayload(item.get("operation")),
                    continuation_state=self.capture_native(request, item),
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
                    continuation_state=self.capture_native(request, item),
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
                    if status == "incomplete":
                        return OutputItemDone(AssistantMessage(text, phase=phase, message_id=message_id))
                    return self.text(request, item, text, phase=phase, message_id=message_id)
        return self.opaque(request, item)

    async def decode(
        self, request: SamplingRequest, tools: WireTools, events: AsyncIterator[JsonObject | None],
        timing: StreamTiming | None = None,
    ) -> AsyncGenerator[SamplingEvent, None]:
        timing = timing if timing is not None else StreamTiming()
        seen_indices: set[int] = set()
        seen_ids: set[str] = set()
        done_items: list[tuple[JsonObject, object, int | None]] = []
        message_ids: dict[str | int, str] = {}
        streamed: dict[tuple[str | None, int], _StreamedValue] = {}
        final_parts: dict[tuple[str | None, int], tuple[bytes, int | None]] = {}
        tool_names: dict[str, str] = {}
        has_calls = False
        has_reasoning = False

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

        def accept(item: JsonObject, index: object, *, allow_incomplete_text: bool = False) -> SamplingEvent | None:
            nonlocal has_calls
            item_id = item.get("id")
            if type(index) is int and index in seen_indices:
                return None
            if isinstance(item_id, str) and item_id in seen_ids:
                return None
            result = self._item(
                request, tools, item, message_id=message_id(item_id, index), allow_incomplete_text=allow_incomplete_text,
            )
            if result is not None:
                if type(index) is int:
                    seen_indices.add(index)
                if isinstance(item_id, str):
                    seen_ids.add(item_id)
                has_calls |= isinstance(result, OutputItemDone) and isinstance(result.item, ToolCall)
            return result

        def measure_item(item: JsonObject, index: object, received: int | None) -> None:
            nonlocal has_reasoning
            display_id = message_id(item.get("id"), index)
            kind = item.get("type")
            if kind == "message" and item.get("role") == "assistant":
                for part_index, part in enumerate(item.get("content", [])):
                    if not isinstance(part, dict) or part.get("type") not in ("output_text", "refusal"):
                        timing.covered = False
                        continue
                    value = part.get("text" if part["type"] == "output_text" else "refusal", "")
                    if not isinstance(value, str) or not value:
                        continue
                    key = (display_id, part_index)
                    digest = sha256(value.encode("utf-8", errors="surrogatepass")).digest()
                    received_value = streamed.get(key)
                    complete = received_value is not None and received_value.digest.digest() == digest
                    if not complete or part.get("annotations"):
                        timing.covered = False
                    if (visible := value.lstrip()):
                        final = final_parts.get(key)
                        if received_value is not None and received_value.first_prefix and visible.startswith(received_value.first_prefix):
                            timing.text(received_value.first_text_ns)
                        if final is not None and final[0] == digest:
                            timing.text(final[1])
                        timing.text(received)
            elif kind in ("function_call", "custom_tool_call"):
                value = item.get("arguments" if kind == "function_call" else "input")
                received_value = streamed.get((display_id, -1))
                if (
                    not isinstance(value, str) or tool_names.get(display_id) != item.get("name")
                    or (received_value is None and value != "") or (
                        received_value is not None
                        and received_value.digest.digest() != sha256(value.encode("utf-8", errors="surrogatepass")).digest()
                    )
                ):
                    timing.covered = False
            elif kind == "reasoning":
                has_reasoning = True
            else:
                timing.covered = False

        stream_error = None
        while True:
            try:
                event = await anext(events, None)
            except ModelAPIError as error:
                if not error.stream_interrupted:
                    raise
                stream_error = error
                break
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
                        timing.output()
                        part_index = event.get("content_index", 0)
                        if type(part_index) is int:
                            key = (display_id, part_index)
                            value = streamed.get(key)
                            if value is None:
                                value = streamed[key] = _StreamedValue()
                            value.append(fragment, timing.received_ns)
                        yield AssistantTextDelta(display_id, fragment)
                case "response.output_text.done" | "response.refusal.done" | "response.content_part.done":
                    part_index = event.get("content_index", 0)
                    part = event.get("part")
                    data = part if isinstance(part, dict) else event
                    value = data.get("text", data.get("refusal"))
                    if type(part_index) is int and isinstance(value, str) and value.strip():
                        display_id = message_id(event.get("item_id"), event.get("output_index"))
                        key = (display_id, part_index)
                        if key not in final_parts:
                            final_parts[key] = (sha256(value.encode("utf-8", errors="surrogatepass")).digest(), timing.received_ns)
                case "response.output_item.added":
                    item = event.get("item")
                    if isinstance(item, dict) and item.get("type") in ("function_call", "custom_tool_call"):
                        display_id = message_id(item.get("id"), event.get("output_index"))
                        if isinstance(name := item.get("name"), str) and name and display_id is not None:
                            timing.output()
                            tool_names[display_id] = name
                            value = item.get("arguments" if item["type"] == "function_call" else "input")
                            if isinstance(value, str) and value:
                                recorded = streamed[(display_id, -1)] = _StreamedValue()
                                recorded.append(value, timing.received_ns)
                case "response.function_call_arguments.delta" | "response.custom_tool_call_input.delta":
                    fragment = event.get("delta")
                    if isinstance(fragment, str) and fragment:
                        timing.output()
                        display_id = message_id(event.get("item_id"), event.get("output_index"))
                        key = (display_id, -1)
                        value = streamed.get(key)
                        if value is None:
                            value = streamed[key] = _StreamedValue()
                        value.append(fragment, timing.received_ns)
                case "response.output_item.done":
                    item = as_object(event.get("item"), "Responses output item")
                    done_items.append((item, event.get("output_index"), timing.received_ns))
                case "response.completed":
                    response = as_object(event.get("response"), "completed Responses response")
                    output = array(response.get("output", []), "Responses output")
                    if output:
                        receipts = {index: (item, received) for item, index, received in done_items if type(index) is int}
                        items = []
                        for index, item in enumerate(output):
                            item = as_object(item, "Responses output item")
                            receipt = receipts.get(index)
                            received = receipt[1] if receipt and receipt[0].get("content") == item.get("content") else timing.received_ns
                            items.append((item, index, received))
                    elif all(type(index) is int for _, index, _ in done_items):
                        items = sorted(done_items, key=lambda entry: entry[1])
                    else:
                        items = done_items
                    for item, index, received in items:
                        if (result := accept(item, index)) is not None:
                            measure_item(item, index, received)
                            yield result
                    end_turn = response.get("end_turn")
                    raw_usage = response.get("usage")
                    reasoning = usage_detail(raw_usage, "output_tokens_details", "reasoning_tokens")
                    usage = usage_counts(raw_usage, "input_tokens", "output_tokens", cached=usage_detail(
                        raw_usage, "input_tokens_details", "cached_tokens",
                    ))
                    if reasoning is None and not has_reasoning:
                        reasoning = 0
                    tokens, window = timing.output_rate_sample(output_tokens_without(
                        usage.output_tokens if usage is not None else None, reasoning,
                    ))
                    yield Completed(
                        end_turn=end_turn if type(end_turn) is bool else not has_calls,
                        usage=usage,
                        first_text_ns=timing.first_text_delay(),
                        output_window_ns=window, timed_output_tokens=tokens,
                    )
                    return
                case "response.failed":
                    raise api_error(as_object(event.get("response"), "failed Responses response"))
                case "response.incomplete":
                    response = as_object(event.get("response"), "incomplete Responses response")
                    details = as_object(response.get("incomplete_details") or {}, "incomplete details")
                    reason = details.get("reason", "unknown")
                    if reason == "max_output_tokens":
                        output = array(response.get("output", []), "Responses output")
                        if output:
                            done_items = [(as_object(item, "Responses output item"), index, timing.received_ns)
                                          for index, item in enumerate(output)]
                        stream_error = ModelAPIError(
                            "Responses reached its output limit", kind="output_limit", code="max_output_tokens", body=event,
                        )
                        break
                    raise ModelAPIError(
                        f"Responses stopped with an incomplete response ({reason})", kind="remote_incomplete", body=event,
                    )
                case "response.cancelled" | "response.canceled":
                    raise ModelAPIError("Responses cancelled the response", kind="remote_cancelled", body=event)
                case "error":
                    raise api_error(event)

        if all(type(index) is int for _, index, _ in done_items):
            done_items.sort(key=lambda entry: entry[1])
        truncated = stream_error is not None and stream_error.kind == "output_limit"
        for item, index, _ in done_items:
            if item.get("type") == "message" and item.get("role") == "assistant":
                result = accept(item, index, allow_incomplete_text=truncated)
                if isinstance(result, OutputItemDone) and isinstance(result.item, AssistantMessage):
                    yield result
        if stream_error is not None:
            raise stream_error
