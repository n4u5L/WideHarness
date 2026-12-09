"""Anthropic Messages with completed blocks and native thinking replay."""

import re
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from uuid import uuid4

from ..model_client import (
    AssistantMessage, AssistantTextDelta, Completed, ModelResponseEnd, SamplingEvent, SamplingRequest,
)
from ..model_info import ReasoningLevel
from ..tool_types import ToolCall
from ._common import (
    AssistantResponse, ModelAdapter, WireTools, as_object, historic_arguments, history_groups,
    json_text, result_data, result_image, token_count, usage_counts, user_images, user_text, wire_name,
)
from ._sse import JsonObject, ModelAPIError, NativeResponse, StreamTiming, api_error, load_json


@dataclass(slots=True)
class _Block:
    data: JsonObject
    fragments: dict[str, list[str]] = field(default_factory=dict)
    first_text_ns: int | None = None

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
    native_resource = "/messages"
    native_end_events = frozenset({"message_stop"})

    def __init__(self, *, api_version: str = "2023-06-01", **configuration) -> None:
        if not isinstance(api_version, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", api_version) is None:
            raise ValueError("Anthropic API version must have YYYY-MM-DD format")
        super().__init__(**configuration)
        self.api_version = api_version

    def request_headers(self) -> dict[str, str]:
        return {"anthropic-version": self.api_version, **super().request_headers()}

    def request_path(self, request: SamplingRequest) -> str:
        return self.native_resource

    async def count_tokens_native(self, payload: JsonObject) -> NativeResponse:
        return await self._native_request("POST", f"{self.native_resource}/count_tokens", payload=payload)

    def output_limit(self, request: SamplingRequest) -> int:
        limit = super().output_limit(request)
        if request.max_output_tokens is None and self.max_output_tokens is None:
            return min(limit or 4096, 4096)
        return limit or 4096

    def request_body(self, request: SamplingRequest, tools: WireTools) -> JsonObject:
        messages: list[JsonObject] = []
        for group in history_groups(request.history):
            if not isinstance(group, AssistantResponse):
                text = user_text(group)
                images = user_images(group)
                content = text
                if images:
                    content = [{"type": "text", "text": text}] if text else []
                    content.extend(
                        {"type": "image", "source": {"type": "base64", "media_type": image.mime_type, "data": image.data}}
                        for image in images
                    )
                messages.append({"role": "user", "content": content})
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
        level = request.model_info.resolve_reasoning(request.turn.reasoning_level)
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
                if request.model_info.supports_strict_tool_schemas is True and declaration["name"] in tools.strict_names:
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
        timing: StreamTiming | None = None,
    ) -> AsyncGenerator[SamplingEvent, None]:
        timing = timing if timing is not None else StreamTiming()
        active: dict[int, _Block] = {}
        finished: dict[int, _Block] = {}
        next_index = 0
        message_id = None
        stop_reason = None
        usage: JsonObject = {}
        final_output_usage = False
        async for event in events:
            if event is None:
                raise ModelAPIError("unexpected [DONE] sentinel in Messages stream")
            kind = event.get("type")
            if event.get("error") is not None or kind == "error":
                raise api_error(event)
            if kind == "message_start":
                if message_id is not None:
                    raise ModelAPIError("Messages delivered multiple message_start events")
                message = as_object(event.get("message"), "Messages message_start")
                if message.get("content"):
                    timing.covered = False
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
                    block = active[index] = _Block(dict(raw))
                    text = block.visible_text()
                    if text or (raw.get("type") == "tool_use" and raw.get("name")):
                        timing.output()
                    if raw.get("type") not in ("text", "tool_use") or raw.get("citations"):
                        timing.covered = False
                    if text.strip():
                        block.first_text_ns = timing.received_ns
                    if index == next_index and text:
                        yield AssistantTextDelta(message_id, text)
                elif index not in active:
                    raise ModelAPIError("Messages block delta or stop without a start")
                elif kind == "content_block_delta":
                    block = active[index]
                    delta = as_object(event.get("delta"), "Messages block delta")
                    fragment = block.add(delta)
                    if delta.get("type") == "text_delta" and block.data.get("type") == "text":
                        if fragment:
                            timing.output()
                    elif delta.get("type") == "input_json_delta" and block.data.get("type") == "tool_use":
                        if delta.get("partial_json"):
                            timing.output()
                    else:
                        timing.covered = False
                    if block.first_text_ns is None and fragment and fragment.strip():
                        block.first_text_ns = timing.received_ns
                    if index == next_index and fragment:
                        yield AssistantTextDelta(message_id, fragment)
                else:
                    block = active.pop(index)
                    block.finish()
                    finished[index] = block
                    previous_index = next_index
                    while next_index in finished:
                        completed_block = finished.pop(next_index)
                        block = completed_block.data
                        timing.text(completed_block.first_text_ns)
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
                if stop_reason is None and delta.get("stop_reason") and timing.first_output_ns is not None:
                    timing.output()
                stop_reason = delta.get("stop_reason") or stop_reason
                update = as_object(event.get("usage") or {}, "Messages usage")
                final_output_usage |= "output_tokens" in update
                usage.update(update)
            elif kind == "message_stop":
                if message_id is None or active or finished or stop_reason is None:
                    raise ModelAPIError("Messages stopped before its blocks or stop reason were complete")
                if stop_reason == "max_tokens":
                    raise ModelAPIError("Messages reached its output limit", kind="output_limit", code="max_output_tokens")
                if stop_reason not in ("end_turn", "tool_use", "stop_sequence", "refusal", "pause_turn"):
                    raise ModelAPIError(f"Messages stopped with {stop_reason}")
                uncached = token_count(usage.get("input_tokens"))
                written = token_count(usage.get("cache_creation_input_tokens", 0))
                read = token_count(usage.get("cache_read_input_tokens", 0))
                input_tokens = uncached + written + read if None not in (uncached, written, read) else None
                output_tokens = token_count(usage.get("output_tokens")) if final_output_usage else None
                counts = usage_counts(
                    {"input": input_tokens, "output": output_tokens, "total_tokens": (
                        input_tokens + output_tokens if input_tokens is not None and output_tokens is not None else None
                    )}, "input", "output",
                    cached=usage.get("cache_read_input_tokens"),
                )
                yield Completed(
                    end_turn=stop_reason not in ("tool_use", "pause_turn"), usage=counts,
                    continuation_state=self.capture_native(request, {"stop_reason": stop_reason}),
                    first_text_ns=timing.first_text_delay(), output_window_ns=timing.output_window(bool(output_tokens)),
                )
                return
