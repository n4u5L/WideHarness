"""Gemini Developer API streamGenerateContent and lossless native Part replay."""

import re
from collections.abc import AsyncGenerator, AsyncIterator
from hashlib import sha256
from urllib.parse import quote
from uuid import uuid4

from ..model_client import AssistantMessage, Completed, SamplingEvent, SamplingRequest
from ..model_info import ReasoningLevel
from ..tool_router import ToolCall
from ._common import (
    AssistantResponse, ModelAdapter, WireTools, array, as_object, call_arguments,
    history_groups, json_text, result_data, result_image, usage_counts, user_text, wire_name,
)
from ._sse import JsonObject, ModelAPIError, api_error
from ._tool_capabilities import ToolCapability


class GeminiAdapter(ModelAdapter):
    protocol = "gemini"
    default_base_url = "https://generativelanguage.googleapis.com/v1beta"
    api_key_header = "x-goog-api-key"

    def request_path(self, request: SamplingRequest) -> str:
        name = request.model_selection.model_id.removeprefix("models/")
        if not name:
            raise ModelAPIError("Gemini model name is empty")
        return f"/models/{quote(name, safe='')}:streamGenerateContent?alt=sse"

    def request_body(self, request: SamplingRequest, tools: WireTools) -> JsonObject:
        contents: list[JsonObject] = []
        model = request.model_selection.model_id.rsplit("/", 1)[-1]
        family = re.match(r"gemini-(\d+)(?:\.(\d+))?(?:[.-]|$)", model)
        native_image_results = family is not None and int(family[1]) >= 3
        for group in history_groups(request.history):
            if not isinstance(group, AssistantResponse):
                contents.append({"role": "user", "parts": [{"text": user_text(group)}]})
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
                    if image is not None and native_image_results and tools.use(ToolCapability.IMAGE_RESULT):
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
                if schema is not None and tools.use(ToolCapability.OUTPUT_SCHEMA):
                    function["responseJsonSchema"] = schema
                declarations.append(function)
            body["tools"] = [{"functionDeclarations": declarations}]
            if (
                tools.strict_names
                and (family is None or (int(family[1]), int(family[2] or 0)) >= (2, 5))
                and tools.use(ToolCapability.VALIDATED)
            ):
                body["toolConfig"] = {"functionCallingConfig": {"mode": "VALIDATED"}}
        if self.instructions:
            body["systemInstruction"] = {"parts": [{"text": self.instructions}]}
        generation: JsonObject = {}
        if self.max_output_tokens is not None:
            generation["maxOutputTokens"] = self.max_output_tokens
        level = request.turn.reasoning_level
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
    ) -> AsyncGenerator[SamplingEvent, None]:
        message_id = uuid4().hex
        response_id = None
        position = 0
        has_calls = False
        finished = False
        usage: JsonObject = {}
        async for event in events:
            if event is None:
                break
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
                    continue
                reason = candidate.get("finishReason")
                content = as_object(candidate.get("content") or {}, "Gemini content")
                for raw in array(content.get("parts", []), "Gemini parts"):
                    part = as_object(raw, "Gemini part")
                    position += 1
                    if "functionCall" in part:
                        if reason not in (None, "FINISH_REASON_UNSPECIFIED", "STOP"):
                            continue
                        call = as_object(part["functionCall"], "Gemini function call")
                        args = as_object(call.get("args", {}), "Gemini function arguments")
                        call_id = call.get("id")
                        if call_id is None:
                            source = f"{response_id or message_id}:{position}"
                            call_id = "gemini_" + sha256(source.encode()).hexdigest()[:40]
                        yield self.call(
                            request, tools, part, name=call.get("name"), call_id=call_id,
                            arguments=json_text(args),
                        )
                        has_calls = True
                    elif part.get("thought") is not True and isinstance(part.get("text"), str) and part["text"]:
                        yield self.text(request, part, part["text"], message_id=message_id)
                    else:
                        yield self.opaque(request, part)
                if reason not in (None, "FINISH_REASON_UNSPECIFIED"):
                    if reason != "STOP":
                        raise ModelAPIError(f"Gemini stopped with {reason}")
                    finished = True
        if finished:
            output_tokens = usage.get("candidatesTokenCount", 0)
            thought_tokens = usage.get("thoughtsTokenCount", 0)
            if type(output_tokens) is int and type(thought_tokens) is int:
                usage["outputTokenCount"] = output_tokens + thought_tokens
            yield Completed(
                end_turn=not has_calls,
                usage=usage_counts(usage, "promptTokenCount", "outputTokenCount", "totalTokenCount"),
            )
