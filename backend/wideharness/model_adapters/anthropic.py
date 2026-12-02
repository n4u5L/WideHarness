"""Anthropic Messages with completed blocks and native thinking replay."""

from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from uuid import uuid4

from ..model_client import (
    AssistantMessage, AssistantTextDelta, Completed, ModelResponseEnd, SamplingEvent, SamplingRequest,
    SamplingUsage,
)
from ..model_info import ReasoningLevel
from ..tool_types import ToolCall
from ._common import (
    AssistantResponse, ModelAdapter, NativeItem, WireTools, as_object, historic_arguments, history_groups,
    json_text, result_data, result_image, usage_counts, user_text, wire_name,
)
from ._sse import JsonObject, ModelAPIError, api_error, load_json
from ._tool_capabilities import ToolCapability


@dataclass(slots=True)
class _Block:
    data: JsonObject
    fragments: dict[str, list[str]] = field(default_factory=dict)

    def add(self, delta: JsonObject) -> str | None:
        kind = delta.get("type")
        if kind == "citations_delta":
            citation = as_object(delta.get("citation"), "Messages citation")
            self.data.setdefault("citations", []).append(citation)
            return None
        keys = {
            "text_delta": "text",
            "thinking_delta": "thinking",
            "signature_delta": "signature",
            "input_json_delta": "partial_json",
        }
        key = keys.get(kind)
        if key is not None:
            fragment = delta.get(key)
            if not isinstance(fragment, str):
                raise ModelAPIError(f"invalid Messages {kind} fragment")
            self.fragments.setdefault(key, []).append(fragment)
            if kind == "text_delta" and self.data.get("type") == "text":
                return fragment
        return None

    def visible_text(self) -> str:
        if self.data.get("type") != "text":
            return ""
        return self.data.get("text", "") + "".join(self.fragments.get("text", ()))

    def finish(self) -> JsonObject:
        for key, fragments in self.fragments.items():
            if key == "partial_json":
                try:
                    value = load_json("".join(fragments))
                except ValueError as error:
                    raise ModelAPIError("invalid JSON in Messages tool input") from error
                self.data["input"] = as_object(value, "Messages tool input")
            else:
                self.data[key] = self.data.get(key, "") + "".join(fragments)
        return self.data


class AnthropicMessagesAdapter(ModelAdapter):
    protocol = "anthropic_messages"
    default_base_url = "https://api.anthropic.com/v1"
    api_key_header = "x-api-key"

    def request_headers(self) -> dict[str, str]:
        return {**super().request_headers(), "anthropic-version": "2023-06-01"}

    def request_path(self, request: SamplingRequest) -> str:
        return "/messages"

    def output_limit(self, request: SamplingRequest) -> int:
        return request.max_output_tokens or self.max_output_tokens or min(request.model_info.max_output_tokens or 4096, 4096)

    def request_body(self, request: SamplingRequest, tools: WireTools) -> JsonObject:
        messages: list[JsonObject] = []
        for group in history_groups(request.history):
            if not isinstance(group, AssistantResponse):
                messages.append({"role": "user", "content": user_text(group)})
                continue
            blocks: list[JsonObject] = []
            for item in group.items:
                native = self.native(item, request)
                if native is not None:
                    blocks.append(native)
                elif isinstance(item, AssistantMessage) and item.text:
                    blocks.append({"type": "text", "text": item.text})
                elif isinstance(item, ToolCall):
                    blocks.append({
                        "type": "tool_use", "id": item.call_id, "name": wire_name(item.tool_name),
                        "input": historic_arguments(item),
                    })
            if blocks:
                messages.append({"role": "assistant", "content": blocks})
            results: list[JsonObject] = []
            for call, output in group.paired_results():
                data = result_data(output)
                result: JsonObject = {
                    "type": "tool_result", "tool_use_id": call.call_id,
                    "content": json_text(data),
                }
                if "error" in data:
                    result["is_error"] = True
                if (image := result_image(output, request)) is not None:
                    result["content"] = [
                        {"type": "text", "text": result["content"]},
                        {"type": "image", "source": {"type": "base64", "media_type": image.mime_type,
                                                     "data": image.data}},
                    ]
                results.append(result)
            if results:
                messages.append({"role": "user", "content": results})
        last = request.history[-1] if request.history else None
        terminal = (
            self.native_state(last.continuation_state, request)
            if isinstance(last, ModelResponseEnd) else None
        )
        if messages and messages[-1]["role"] == "assistant" and not (
            terminal and terminal.get("stop_reason") == "pause_turn"
        ):
            # Some models reject assistant prefill. An interrupted, text-only
            # response is kept as history and followed by a continuation prompt.
            messages.append({"role": "user", "content": "Continue from where you stopped."})
        max_tokens = self.output_limit(request)
        body: JsonObject = {
            "model": request.model_selection.model_id, "messages": messages,
            "stream": True, "max_tokens": max_tokens,
        }
        level = request.turn.reasoning_level
        if level is ReasoningLevel.OFF:
            body["thinking"] = {"type": "disabled"}
        elif level is not None:
            body["thinking"] = {"type": "adaptive", "display": "summarized"}
            if level is not ReasoningLevel.AUTO:
                body["output_config"] = {"effort": level.value}
        if tools.declarations:
            declarations = []
            for declaration in tools.declarations:
                tool: JsonObject = {
                    "name": declaration["name"], "description": declaration["description"],
                    "input_schema": declaration["parameters"],
                }
                if declaration["name"] in tools.strict_names and tools.use(ToolCapability.STRICT):
                    tool["strict"] = True
                    tool["input_schema"] = {**declaration["parameters"], "additionalProperties": False}
                declarations.append(tool)
            body["tools"] = declarations
            if request.model_info.supports_parallel_tool_calls is False:
                body["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
        if self.instructions:
            body["system"] = self.instructions
        return body

    async def decode(
        self, request: SamplingRequest, tools: WireTools, events: AsyncIterator[JsonObject | None],
    ) -> AsyncGenerator[SamplingEvent, None]:
        active: dict[int, _Block] = {}
        finished: dict[int, JsonObject] = {}
        next_index = 0
        message_id = None
        stop_reason = None
        usage: JsonObject = {}
        async for event in events:
            if event is None:
                break
            kind = event.get("type")
            if event.get("error") is not None or kind == "error":
                raise api_error(event)
            if kind == "message_start":
                if message_id is not None:
                    raise ModelAPIError("Messages delivered multiple message_start events")
                message = as_object(event.get("message"), "Messages message_start")
                message_id = uuid4().hex
                usage.update(as_object(message.get("usage") or {}, "Messages usage"))
            elif kind in ("content_block_start", "content_block_delta", "content_block_stop"):
                index = event.get("index")
                if message_id is None or type(index) is not int or index < next_index:
                    raise ModelAPIError("invalid Messages block index or missing message_start")
                if kind == "content_block_start":
                    if index in active or index in finished:
                        raise ModelAPIError("duplicate Messages block start")
                    raw = as_object(event.get("content_block"), "Messages content block")
                    active[index] = _Block(dict(raw))
                    if index == next_index and (text := active[index].visible_text()):
                        yield AssistantTextDelta(message_id, text)
                elif index not in active:
                    raise ModelAPIError("Messages block delta or stop without a start")
                elif kind == "content_block_delta":
                    fragment = active[index].add(as_object(event.get("delta"), "Messages block delta"))
                    if index == next_index and fragment:
                        yield AssistantTextDelta(message_id, fragment)
                else:
                    finished[index] = active.pop(index).finish()
                    previous_index = next_index
                    while next_index in finished:
                        block = finished.pop(next_index)
                        next_index += 1
                        match block.get("type"):
                            case "text":
                                if isinstance(block.get("text"), str) and block["text"]:
                                    yield self.text(request, block, block["text"], message_id=message_id)
                            case "tool_use":
                                args = as_object(block.get("input"), "Messages tool input")
                                yield self.call(
                                    request, tools, block, name=block.get("name"),
                                    call_id=block.get("id"), arguments=json_text(args),
                                )
                            case _:
                                yield self.opaque(request, block)
                    # Only the first unfinished block can replace a draft for this message.
                    if next_index != previous_index and (block := active.get(next_index)) is not None:
                        if text := block.visible_text():
                            yield AssistantTextDelta(message_id, text)
            elif kind == "message_delta":
                delta = as_object(event.get("delta"), "Messages delta")
                stop_reason = delta.get("stop_reason") or stop_reason
                usage.update(as_object(event.get("usage") or {}, "Messages usage"))
            elif kind == "message_stop":
                if message_id is None or active or finished or stop_reason is None:
                    raise ModelAPIError("Messages stopped before its blocks or stop reason were complete")
                if stop_reason not in ("end_turn", "tool_use", "stop_sequence", "refusal", "pause_turn"):
                    raise ModelAPIError(f"Messages stopped with {stop_reason}")
                counts = usage_counts(usage, "input_tokens", "output_tokens")
                if counts is not None:
                    cached = sum(
                        usage[key] for key in ("cache_creation_input_tokens", "cache_read_input_tokens")
                        if type(usage.get(key)) is int and usage[key] > 0
                    )
                    counts = SamplingUsage(
                        input_tokens=counts.input_tokens + cached, output_tokens=counts.output_tokens,
                        total_tokens=counts.input_tokens + cached + counts.output_tokens,
                    )
                yield Completed(
                    end_turn=stop_reason not in ("tool_use", "pause_turn"), usage=counts,
                    continuation_state=NativeItem(
                        self.protocol, request.model_selection, {"stop_reason": stop_reason},
                    ),
                )
                return
