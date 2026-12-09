"""Gemini Developer API streamGenerateContent and lossless native Part replay."""

import asyncio
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from hashlib import sha256
from typing import Never
from uuid import uuid4

from ..model_client import (
    AssistantMessage, AssistantTextDelta, Completed, OutputItemDone, SamplingEvent, SamplingRequest, SamplingUsage,
)
from ..model_info import ReasoningLevel
from ..tool_types import ToolCall
from ._common import (
    AssistantResponse, ModelAdapter, WireTools, array, as_object, call_arguments,
    history_groups, json_text, required_string, resource_segment, result_data, result_image, usage_counts,
    user_images, user_text, wire_name,
)
from ._sse import JsonObject, ModelAPIError, NativeEvent, NativeResponse, StreamTiming, api_error


_OUTPUT_LIMIT_TAIL_TIMEOUT = 5.0


def _gemini_usage(usage: JsonObject) -> SamplingUsage | None:
    output_tokens = usage.get("candidatesTokenCount")
    thought_tokens = usage.get("thoughtsTokenCount", 0)
    usage["outputTokenCount"] = (
        output_tokens + thought_tokens
        if type(output_tokens) is int and output_tokens >= 0 and type(thought_tokens) is int and thought_tokens >= 0
        else None
    )
    return usage_counts(
        usage, "promptTokenCount", "outputTokenCount", "totalTokenCount", cached=usage.get("cachedContentTokenCount"),
    )


async def _raise_output_limit(events: AsyncIterator[JsonObject | None], usage: JsonObject) -> Never:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _OUTPUT_LIMIT_TAIL_TIMEOUT
    tail_error = None
    try:
        async with asyncio.timeout_at(deadline):
            async for event in events:
                if loop.time() >= deadline:
                    raise TimeoutError("Gemini output-limit tail timed out")
                if event is None:
                    raise ModelAPIError("unexpected [DONE] sentinel in Gemini stream")
                if event.get("error") is not None or event.get("type") == "error":
                    raise api_error(event)
                usage.update(as_object(event.get("usageMetadata") or {}, "Gemini usage"))
    except (ModelAPIError, TimeoutError) as error:
        tail_error = error
    raise ModelAPIError(
        "Gemini reached its output limit", kind="output_limit", code="max_output_tokens", usage=_gemini_usage(usage),
    ) from tail_error


class GeminiAdapter(ModelAdapter):
    protocol = "gemini"
    default_base_url = "https://generativelanguage.googleapis.com/v1beta"
    api_key_header = "x-goog-api-key"
    native_stream_flag = False
    native_stream_query = {"alt": "sse"}
    native_framed_eof = True

    def _model_path(self, model: str | None) -> str:
        name = required_string(model, "Gemini model name").removeprefix("models/")
        return f"/models/{resource_segment(name, 'Gemini model name')}"

    def _native_create_path(self, model: str | None, *, stream: bool) -> str:
        operation = "streamGenerateContent" if stream else "generateContent"
        return f"{self._model_path(model)}:{operation}"

    def request_path(self, request: SamplingRequest) -> str:
        return self._native_create_path(request.model_selection.model_id, stream=True)

    async def count_tokens_native(self, model: str, payload: JsonObject) -> NativeResponse:
        return await self._native_request("POST", f"{self._model_path(model)}:countTokens", payload=payload)

    async def stream_native(self, payload: JsonObject, *, model: str | None = None) -> AsyncGenerator[NativeEvent, None]:
        """Drain late metadata before checking candidate or prompt termination."""
        config = payload.get("generationConfig")
        expected = config.get("candidateCount") if isinstance(config, dict) else None
        expected = expected if type(expected) is int and expected > 0 else 1
        finished: set[int] = set()
        blocked = False
        request_id = None
        async with aclosing(super().stream_native(payload, model=model)) as frames:
            async for frame in frames:
                request_id = frame.request_id
                if frame.data is not None:
                    feedback = as_object(frame.data.get("promptFeedback") or {}, "Gemini prompt feedback")
                    reason = feedback.get("blockReason")
                    blocked |= isinstance(reason, str) and reason not in ("", "BLOCK_REASON_UNSPECIFIED")
                    for candidate in array(frame.data.get("candidates", []), "Gemini candidates"):
                        candidate = as_object(candidate, "Gemini candidate")
                        index = candidate.get("index", 0)
                        if type(index) is not int or not 0 <= index < expected:
                            raise ModelAPIError("invalid Gemini candidate index", request_id=request_id)
                        reason = candidate.get("finishReason")
                        if isinstance(reason, str) and reason not in ("", "FINISH_REASON_UNSPECIFIED"):
                            finished.add(index)
                yield frame
        if not blocked and len(finished) != expected:
            raise ModelAPIError("Gemini stream closed before candidate termination", kind="incomplete", request_id=request_id)

    def request_body(self, request: SamplingRequest, tools: WireTools) -> JsonObject:
        contents: list[JsonObject] = []
        model = request.model_selection.model_id.rsplit("/", 1)[-1]
        family = re.match(r"gemini-(\d+)(?:\.(\d+))?(?:[.-]|$)", model)
        native_image_results = family is not None and int(family[1]) >= 3
        for group in history_groups(request.history):
            if not isinstance(group, AssistantResponse):
                text = user_text(group)
                parts = [{"text": text}] if text else []
                parts.extend({"inlineData": {"mimeType": image.mime_type, "data": image.data}} for image in user_images(group))
                contents.append({"role": "user", "parts": parts or [{"text": text}]})
                continue
            pairs = list(group.paired_results())
            native_calls = [self.native(call, request) for call, _ in pairs]
            foreign_calls = any(part is None for part in native_calls)
            parts: list[JsonObject] = []
            for item in group.items:
                native = None if foreign_calls else self.native(item, request)
                if native is not None:
                    parts.append(native)
                elif isinstance(item, AssistantMessage) and item.text:
                    parts.append({"text": item.text})
            if parts:
                contents.append({"role": "model", "parts": parts})
            if not pairs:
                continue
            results: list[JsonObject] = []
            images: list[JsonObject] = []
            for (call, output), native in zip(pairs, native_calls):
                image = result_image(output, request)
                if foreign_calls:
                    # Foreign calls have no Gemini thought signature. Keep their
                    # effects in the transcript as historical tool results.
                    transcript = json_text({
                        "name": wire_name(call.tool_name), "arguments": call_arguments(call),
                        "result": result_data(output),
                    })
                    results.append({"text": f"Prior tool result: {transcript}"})
                else:
                    assert native is not None
                    original = native["functionCall"]
                    response = result_data(output)
                    result: JsonObject = {"name": original["name"], "response": response}
                    if original.get("id") is not None:
                        result["id"] = original["id"]
                    if image is not None and native_image_results:
                        filename = f"image-{call.call_id}.{image.mime_type.split('/')[-1]}"
                        response["image_content"] = {"$ref": filename}
                        result["parts"] = [{"inlineData": {
                            "mimeType": image.mime_type, "data": image.data, "displayName": filename,
                        }}]
                        image = None
                    if "error" not in response:
                        result["response"] = {"output": response}
                    results.append({"functionResponse": result})
                if image is not None:
                    images.extend([
                        {"text": f"Image from tool result {call.call_id}: {image.path}"},
                        {"inlineData": {"mimeType": image.mime_type, "data": image.data}},
                    ])
            contents.append({"role": "user", "parts": results})
            if images:
                contents.append({"role": "user", "parts": images})
        if contents and contents[-1]["role"] == "model":
            contents.append({"role": "user", "parts": [{"text": "Continue from where you stopped."}]})
        body: JsonObject = {"contents": contents}
        if tools.declarations:
            declarations = []
            for declaration in tools.declarations:
                function: JsonObject = {
                    "name": declaration["name"], "description": declaration["description"],
                    "parametersJsonSchema": declaration["parameters"],
                }
                schema = tools.output_schemas.get(declaration["name"])
                if request.model_info.supports_tool_output_schema is True and schema is not None:
                    function["responseJsonSchema"] = schema
                declarations.append(function)
            body["tools"] = [{"functionDeclarations": declarations}]
            if tools.strict_names and request.model_info.supports_strict_tool_schemas is True:
                body["toolConfig"] = {"functionCallingConfig": {"mode": "VALIDATED"}}
        if self.instructions:
            body["systemInstruction"] = {"parts": [{"text": self.instructions}]}
        generation: JsonObject = {}
        if (limit := self.output_limit(request)) is not None:
            generation["maxOutputTokens"] = limit
        level = request.model_info.resolve_reasoning(request.turn.reasoning_level)
        if level is not None:
            model_id = request.model_selection.model_id.lower()
            uses_thinking_level = re.search(r"\bgemini-[34](?:[.-]|$)", model_id) is not None
            thinking: JsonObject = {"includeThoughts": True}
            if uses_thinking_level and level is not ReasoningLevel.AUTO:
                thinking["thinkingLevel"] = {
                    ReasoningLevel.OFF: "minimal",
                    ReasoningLevel.LOW: "low",
                    ReasoningLevel.MEDIUM: "medium",
                }.get(level, "high")
            elif level is ReasoningLevel.OFF and not re.search(r"2\.5.*pro", model_id):
                thinking.update(thinkingBudget=0, includeThoughts=False)
            elif level not in (ReasoningLevel.OFF, ReasoningLevel.AUTO):
                thinking["thinkingBudget"] = level.budget_tokens
            generation["thinkingConfig"] = thinking
        if generation:
            body["generationConfig"] = generation
        return body

    async def decode(
        self, request: SamplingRequest, tools: WireTools, events: AsyncIterator[JsonObject | None],
        timing: StreamTiming | None = None,
    ) -> AsyncGenerator[SamplingEvent, None]:
        timing = timing if timing is not None else StreamTiming()
        message_id = uuid4().hex
        response_id = None
        position = 0
        has_calls = False
        finished = False
        usage: JsonObject = {}
        pending: list[OutputItemDone] = []
        async for event in events:
            if event is None:
                raise ModelAPIError("unexpected [DONE] sentinel in Gemini stream")
            if event.get("error") is not None or event.get("type") == "error":
                raise api_error(event)
            feedback = as_object(event.get("promptFeedback") or {}, "Gemini prompt feedback")
            if feedback.get("blockReason") not in (None, "BLOCK_REASON_UNSPECIFIED"):
                raise ModelAPIError(f"Gemini blocked the prompt ({feedback['blockReason']})")
            response_id = event.get("responseId") or response_id
            usage.update(as_object(event.get("usageMetadata") or {}, "Gemini usage"))
            for candidate in array(event.get("candidates", []), "Gemini candidates"):
                candidate = as_object(candidate, "Gemini candidate")
                if candidate.get("index", 0) != 0:
                    timing.covered = False
                    continue
                reason = candidate.get("finishReason")
                content = as_object(candidate.get("content") or {}, "Gemini content")
                for raw in array(content.get("parts", []), "Gemini parts"):
                    part = as_object(raw, "Gemini part")
                    position += 1
                    if finished or part.get("thought") is True:
                        timing.covered = False
                    if "functionCall" in part:
                        if reason not in (None, "FINISH_REASON_UNSPECIFIED", "STOP"):
                            continue
                        call = as_object(part["functionCall"], "Gemini function call")
                        args = as_object(call.get("args", {}), "Gemini function arguments")
                        call_id = call.get("id")
                        if call_id is None:
                            source = f"{response_id or message_id}:{position}"
                            call_id = "gemini_" + sha256(source.encode()).hexdigest()[:40]
                        timing.output()
                        pending.append(self.call(
                            request, tools, part, name=call.get("name"), call_id=call_id,
                            arguments=json_text(args),
                        ))
                        has_calls = True
                    elif part.get("thought") is not True and isinstance(part.get("text"), str) and part["text"]:
                        timing.output()
                        if timing.first_text_ns is None and part["text"].strip():
                            timing.text(timing.received_ns)
                        pending.append(self.text(request, part, part["text"], message_id=message_id))
                        yield AssistantTextDelta(message_id, part["text"])
                    else:
                        if any(value for key, value in part.items() if key not in ("text", "thoughtSignature")):
                            timing.covered = False
                        pending.append(self.opaque(request, part))
                if reason not in (None, "FINISH_REASON_UNSPECIFIED"):
                    if reason not in ("STOP", "MAX_TOKENS"):
                        raise ModelAPIError(f"Gemini stopped with {reason}")
                    for item in pending:
                        yield item
                    pending.clear()
                    if reason == "MAX_TOKENS":
                        await _raise_output_limit(events, usage)
                    if not finished and timing.first_output_ns is not None:
                        timing.output()
                    finished = True
        if finished:
            for item in pending:
                yield item
            counts = _gemini_usage(usage)
            thought_tokens = usage.get("thoughtsTokenCount", 0)
            yield Completed(
                end_turn=not has_calls,
                usage=counts, first_text_ns=timing.first_text_delay(),
                output_window_ns=timing.output_window(
                    counts is not None and bool(counts.output_tokens) and type(thought_tokens) is int and thought_tokens == 0,
                ),
            )
