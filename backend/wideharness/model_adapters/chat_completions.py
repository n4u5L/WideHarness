"""OpenAI Chat Completions with indexed streaming tool-call assembly."""

import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import uuid4

from ..model_client import (
    AssistantMessage, AssistantTextDelta, Completed, ModelContinuation, SamplingEvent, SamplingRequest,
)
from ..model_info import ReasoningLevel
from ..tool_types import ToolCall
from ._common import (
    AssistantResponse, ModelAdapter, WireTools, array, as_object, call_arguments,
    history_groups, json_text, output_tokens_without, resource_segment, result_data, result_image,
    usage_counts, usage_detail, user_images, user_text, wire_name,
)
from ._sse import JsonObject, ModelAPIError, NativeEvent, NativeResponse, StreamTiming, api_error


_THINKING_TYPE_HOSTS = frozenset({
    "ark.cn-beijing.volces.com", "open.bigmodel.cn", "api.xiaomimimo.com",
    "token-plan-cn.xiaomimimo.com", "api.moonshot.cn", "api.deepseek.com",
})
_REASONING_REPLAY_HOSTS = frozenset({"api.moonshot.cn", "api.deepseek.com"})
_REASONING_DELTA_FIELDS = frozenset({"reasoning_content", "reasoning", "reasoning_details"})
_KNOWN_DELTA_FIELDS = _REASONING_DELTA_FIELDS | {"role", "content", "refusal", "tool_calls"}
_SILICONFLOW_THINKING_MODELS = frozenset({
    "Pro/moonshotai/Kimi-K2.5", "Pro/zai-org/GLM-5", "Pro/zai-org/GLM-5.1",
    "Pro/zai-org/GLM-4.7", "deepseek-ai/DeepSeek-V3.2", "Pro/deepseek-ai/DeepSeek-V3.2",
    "Qwen/Qwen3.5-397B-A17B", "Qwen/Qwen3.5-122B-A10B", "Qwen/Qwen3.5-27B",
    "Qwen/Qwen3.5-35B-A3B", "Qwen/Qwen3.5-9B", "Qwen/Qwen3.5-4B",
    "zai-org/GLM-4.6", "Qwen/Qwen3-8B", "Qwen/Qwen3-14B", "Qwen/Qwen3-32B",
    "Qwen/Qwen3-30B-A3B", "tencent/Hunyuan-A13B-Instruct", "zai-org/GLM-4.5V",
    "deepseek-ai/DeepSeek-V3.1-Terminus", "Pro/deepseek-ai/DeepSeek-V3.1-Terminus",
    "deepseek-ai/DeepSeek-V4-Flash", "Pro/deepseek-ai/DeepSeek-V4-Flash",
    "deepseek-ai/DeepSeek-V4-Pro", "Pro/deepseek-ai/DeepSeek-V4-Pro",
})


def _reasoning_options(host: str | None, model: str, level: ReasoningLevel | None) -> JsonObject:
    """RikkaHub's request options for native and compatible Chat Completions hosts."""
    if level is None:
        return {}
    enabled = level is not ReasoningLevel.OFF
    automatic = level is ReasoningLevel.AUTO
    if host == "openrouter.ai":
        return {"reasoning": {"enabled": True} if automatic else {"effort": level.value}}
    if host in _THINKING_TYPE_HOSTS:
        thinking: JsonObject = {"type": "enabled" if enabled else "disabled"}
        options: JsonObject = {"thinking": thinking}
        if host == "api.deepseek.com" and enabled and not automatic:
            options["reasoning_effort"] = "high" if level is ReasoningLevel.MEDIUM else level.value
        if host == "api.moonshot.cn" and enabled and re.search(r"\bkimi[-_.]k[-_.]?2[-_.]6\b", model.lower()):
            thinking["keep"] = "all"
        return options
    if host == "chat.intern-ai.org.cn":
        return {"thinking_mode": enabled}
    if host == "aiping.cn" or (host == "api.siliconflow.cn" and model in _SILICONFLOW_THINKING_MODELS):
        return {"enable_thinking": enabled}
    if automatic or host in {"api.mistral.ai", "api.siliconflow.cn"}:
        return {}
    if host == "integrate.api.nvidia.com":
        if "deepseek-v4" in model.lower():
            effort = {
                ReasoningLevel.XHIGH: "max",
                ReasoningLevel.MAX: "max",
                ReasoningLevel.OFF: "none",
            }.get(level, "high")
        else:
            effort = level.value if enabled else "low"
        return {"reasoning_effort": effort}
    return {"reasoning_effort": level.value}


@dataclass(slots=True)
class _Call:
    call_id: str | None = None
    name: list[str] = field(default_factory=list)
    arguments: list[str] = field(default_factory=list)

    def add(self, delta: JsonObject) -> None:
        if delta.get("type") not in (None, "function"):
            raise ModelAPIError("unsupported Chat Completions tool call type")
        call_id = delta.get("id")
        if call_id is not None:
            if not isinstance(call_id, str) or self.call_id not in (None, call_id):
                raise ModelAPIError("inconsistent Chat Completions tool call ID")
            self.call_id = call_id
        function = as_object(delta.get("function", {}), "Chat Completions function delta")
        for key, fragments in (("name", self.name), ("arguments", self.arguments)):
            fragment = function.get(key)
            if fragment is not None:
                if not isinstance(fragment, str):
                    raise ModelAPIError(f"invalid Chat Completions function {key} delta")
                fragments.append(fragment)

    def message_call(self) -> JsonObject:
        return {
            "type": "function", "id": self.call_id,
            "function": {"name": "".join(self.name), "arguments": "".join(self.arguments)},
        }


class ChatCompletionsAdapter(ModelAdapter):
    protocol = "chat_completions"
    default_base_url = "https://api.openai.com/v1"
    api_key_header = "Authorization"
    api_key_prefix = "Bearer "
    native_resource = "/chat/completions"
    native_done_sentinel = True

    def request_path(self, request: SamplingRequest) -> str:
        return self.native_resource

    def _completion_path(self, completion_id: str) -> str:
        return f"{self.native_resource}/{resource_segment(completion_id, 'completion ID')}"

    async def retrieve_native(self, completion_id: str) -> NativeResponse:
        return await self._native_request("GET", self._completion_path(completion_id))

    async def update_native(self, completion_id: str, payload: JsonObject) -> NativeResponse:
        return await self._native_request("POST", self._completion_path(completion_id), payload=payload)

    async def delete_native(self, completion_id: str) -> NativeResponse:
        return await self._native_request("DELETE", self._completion_path(completion_id))

    async def list_native(self, *, query: JsonObject | None = None) -> NativeResponse:
        return await self._native_request("GET", self.native_resource, query=query)

    async def list_messages_native(self, completion_id: str, *, query: JsonObject | None = None) -> NativeResponse:
        return await self._native_request("GET", f"{self._completion_path(completion_id)}/messages", query=query)

    async def stream_native(self, payload: JsonObject, *, model: str | None = None) -> AsyncGenerator[NativeEvent, None]:
        expected = payload.get("n")
        expected = expected if type(expected) is int and expected > 0 else 1
        options = payload.get("stream_options")
        expect_usage = isinstance(options, dict) and options.get("include_usage") is True
        finished: set[int] = set()
        has_usage = False
        async with aclosing(super().stream_native(payload, model=model)) as frames:
            async for frame in frames:
                if frame.data is None:
                    if len(finished) != expected or (expect_usage and not has_usage):
                        raise ModelAPIError(
                            "Chat Completions ended without all choices or requested usage",
                            kind="incomplete", request_id=frame.request_id,
                        )
                else:
                    choices = array(frame.data.get("choices", []), "Chat Completions choices")
                    has_usage |= frame.data.get("choices") == [] and isinstance(frame.data.get("usage"), dict)
                    for choice in choices:
                        choice = as_object(choice, "Chat Completions choice")
                        index = choice.get("index")
                        if type(index) is not int or not 0 <= index < expected:
                            raise ModelAPIError("invalid Chat Completions choice index", request_id=frame.request_id)
                        if isinstance(choice.get("finish_reason"), str) and choice["finish_reason"]:
                            finished.add(index)
                yield frame

    def request_body(self, request: SamplingRequest, tools: WireTools) -> JsonObject:
        host = urlsplit(self.base_url).hostname
        messages: list[JsonObject] = []
        if self.instructions:
            messages.append({"role": "system", "content": self.instructions})
        for group in history_groups(request.history):
            if not isinstance(group, AssistantResponse):
                text = user_text(group)
                images = user_images(group)
                content = text
                if images:
                    content = [{"type": "text", "text": text}] if text else []
                    content.extend({"type": "image_url", "image_url": {"url": image.data_url}} for image in images)
                messages.append({"role": "user", "content": content})
                continue
            texts: list[str] = []
            refusals: list[str] = []
            reasoning: list[str] = []
            calls: list[JsonObject] = []
            for item in group.items:
                native = self.native(item, request)
                if isinstance(item, ToolCall):
                    calls.append(native if native is not None else {
                        "type": "function", "id": item.call_id,
                        "function": {"name": wire_name(item.tool_name), "arguments": call_arguments(item)},
                    })
                elif native is not None:
                    if isinstance(content := native.get("content"), str):
                        texts.append(content)
                    if isinstance(refusal := native.get("refusal"), str):
                        refusals.append(refusal)
                    if host in _REASONING_REPLAY_HOSTS and isinstance(thought := native.get("reasoning_content"), str):
                        reasoning.append(thought)
                elif isinstance(item, AssistantMessage):
                    texts.append(item.text)
            if texts or refusals or calls or reasoning:
                assistant: JsonObject = {"role": "assistant"}
                if texts:
                    assistant["content"] = "".join(texts)
                if refusals:
                    assistant["refusal"] = "".join(refusals)
                if calls:
                    assistant["tool_calls"] = calls
                if reasoning:
                    assistant["reasoning_content"] = "".join(reasoning)
                messages.append(assistant)
            images: list[JsonObject] = []
            for call, output in group.paired_results():
                messages.append({
                    "role": "tool", "tool_call_id": call.call_id,
                    "content": json_text(result_data(output)),
                })
                if (image := result_image(output, request)) is not None:
                    detail = "original" if (
                        image.detail == "original" and request.model_info.supports_image_detail_original
                    ) else "high"
                    images.extend([
                        {"type": "text", "text": f"Image from tool result {call.call_id}: {image.path}"},
                        {"type": "image_url", "image_url": {"url": image.data_url, "detail": detail}},
                    ])
            if images:
                # Tool role accepts text only. Keep all call/result pairs adjacent before adding images.
                messages.append({"role": "user", "content": images})
        body: JsonObject = {
            "model": request.model_selection.model_id, "messages": messages,
            "stream": True, "stream_options": {"include_usage": True},
        }
        level = request.model_info.resolve_reasoning(request.turn.reasoning_level)
        body.update(_reasoning_options(host, request.model_selection.model_id, level))
        if tools.declarations:
            # Chat streaming exposes function deltas. Use strict structured inputs when supported.
            strict = request.model_info.supports_strict_tool_schemas is True
            body["tools"] = [
                {"type": "function", "function": tools.openai_function(declaration, strict=strict)}
                for declaration in tools.declarations
            ]
            if request.model_info.supports_parallel_tool_calls is False:
                body["parallel_tool_calls"] = False
        if (limit := self.output_limit(request)) is not None:
            body["max_completion_tokens"] = limit
        return body

    async def decode(
        self, request: SamplingRequest, tools: WireTools, events: AsyncIterator[JsonObject | None],
        timing: StreamTiming | None = None,
    ) -> AsyncGenerator[SamplingEvent, None]:
        timing = timing if timing is not None else StreamTiming()
        message_id = uuid4().hex
        text: list[str] = []
        refusal: list[str] = []
        reasoning: list[str] = []
        replay_reasoning = urlsplit(self.base_url).hostname in _REASONING_REPLAY_HOSTS
        calls: dict[int, _Call] = {}
        finish_reason = None
        usage = None
        output_details = None
        has_reasoning = False
        received_done = False
        async for event in events:
            if event is None:
                received_done = True
                break
            if event.get("error") is not None or event.get("type") == "error":
                raise api_error(event)
            choices = array(event.get("choices", []), "Chat Completions choices")
            raw_usage = event.get("usage")
            final_usage = finish_reason is not None and not choices and raw_usage is not None
            inline_final_usage = raw_usage is not None and any(
                isinstance(choice, dict) and choice.get("index", 0) == 0 and choice.get("finish_reason") is not None
                for choice in choices
            )
            if final_usage or inline_final_usage:
                usage = usage_counts(raw_usage, "prompt_tokens", "completion_tokens", cached=usage_detail(
                    raw_usage, "prompt_tokens_details", "cached_tokens",
                ))
                output_details = raw_usage.get("completion_tokens_details") if isinstance(raw_usage, dict) else None
            for choice in choices:
                choice = as_object(choice, "Chat Completions choice")
                if choice.get("index", 0) != 0:
                    timing.covered = False
                    continue
                if finish_reason is not None:
                    raise ModelAPIError("Chat Completions delivered a choice after it finished")
                delta = as_object(choice.get("delta", {}), "Chat Completions choice delta")
                has_reasoning |= any(delta.get(key) for key in _REASONING_DELTA_FIELDS)
                if any(value for key, value in delta.items() if key not in _KNOWN_DELTA_FIELDS):
                    timing.covered = False
                for key, fragments in (("content", text), ("refusal", refusal)):
                    fragment = delta.get(key)
                    if fragment is not None:
                        if not isinstance(fragment, str):
                            raise ModelAPIError(f"invalid Chat Completions {key} delta")
                        fragments.append(fragment)
                        if fragment:
                            timing.output()
                            if timing.first_text_ns is None and fragment.strip():
                                timing.text(timing.received_ns)
                            yield AssistantTextDelta(message_id, fragment)
                if replay_reasoning and isinstance(thought := delta.get("reasoning_content"), str) and thought:
                    reasoning.append(thought)
                if delta.get("function_call") is not None:
                    raise ModelAPIError("Chat Completions returned a legacy function_call instead of tool_calls")
                for raw in array(delta.get("tool_calls") or [], "Chat Completions tool deltas"):
                    raw = as_object(raw, "Chat Completions tool delta")
                    index = raw.get("index")
                    if type(index) is not int or index < 0:
                        raise ModelAPIError("invalid Chat Completions tool index")
                    function = raw.get("function")
                    if isinstance(function, dict) and (function.get("name") or function.get("arguments")):
                        timing.output()
                    calls.setdefault(index, _Call()).add(raw)
                finish_reason = choice.get("finish_reason")
                if finish_reason is None:
                    continue
                if text or refusal or reasoning:
                    native: JsonObject = {}
                    if text:
                        native["content"] = "".join(text)
                    if refusal:
                        native["refusal"] = "".join(refusal)
                    if reasoning:
                        native["reasoning_content"] = "".join(reasoning)
                    visible = native.get("content", "") + native.get("refusal", "")
                    if visible:
                        yield self.text(request, native, visible, message_id=message_id)
                    elif reasoning:
                        yield self.opaque(request, native)
                if finish_reason == "length":
                    raise ModelAPIError("Chat Completions reached its output limit", kind="output_limit", code="max_output_tokens")
                if finish_reason not in ("stop", "tool_calls"):
                    raise ModelAPIError(f"Chat Completions stopped with {finish_reason}")
                if finish_reason == "tool_calls":
                    if not calls:
                        raise ModelAPIError("Chat Completions ended with no tool calls")
                    ready = []
                    for _, pending in sorted(calls.items()):
                        raw = pending.message_call()
                        function = raw["function"]
                        ready.append(self.call(
                            request, tools, raw, name=function["name"], call_id=raw["id"],
                            arguments=function["arguments"],
                        ))
                    for result in ready:
                        yield result
                elif calls:
                    raise ModelAPIError("Chat Completions stopped with unfinished tool calls")
        if received_done and finish_reason is not None:
            details = {} if output_details is None else output_details
            output_tokens = None
            if usage is not None and isinstance(details, dict):
                output_tokens = output_tokens_without(
                    usage.output_tokens, details.get("reasoning_tokens", None if has_reasoning else 0),
                    details.get("audio_tokens", 0), details.get("rejected_prediction_tokens", 0),
                )
            tokens, window = timing.output_rate_sample(output_tokens)
            yield Completed(
                end_turn=finish_reason != "tool_calls", usage=usage, first_text_ns=timing.first_text_delay(),
                output_window_ns=window, timed_output_tokens=tokens,
            )
