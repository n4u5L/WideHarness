"""Request configuration, native history and tool result projection."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from ..apply_patch import PatchError, TOOL_NAME as APPLY_PATCH, operation_patch_text
from ..exec_process import HeadTailBuffer
from ..file_tools import ImageToolResult
from ..model_client import (
    AssistantMessage, AssistantPhase, ConversationItem, ModelContinuation,
    ModelOutputItem, ModelResponseEnd, OutputItemDone, SamplingEvent, SamplingRequest,
    SamplingUsage, ToolCallFailure, ToolOutput, TurnInterrupted, UserMessage,
)
from ..process_manager import ExecCommandToolOutput, ShellBatchOutput
from ..model_info import InputModality
from ..session import ModelSelection
from ..tool_name import ToolName
from ..tool_types import (
    CustomToolPayload, FunctionToolPayload, PatchOperationPayload, ShellBatchPayload, ToolCall,
    ToolSearchPayload, ToolSpecification,
)
from ._sse import JsonObject, ModelAPIError, load_json, stream_sse
from ._tool_capabilities import ToolCapability, rejected_capability


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def estimated_input_tokens(value: object) -> int:
    def size(part: object) -> int:
        if isinstance(part, str):
            if part.startswith("data:image/"):
                return 4096 * 4
            return len(json.dumps(part, ensure_ascii=False).encode("utf-8", errors="replace"))
        if isinstance(part, dict):
            if part.get("type") == "base64" and str(part.get("media_type", "")).startswith("image/"):
                return 4096 * 4
            if str(part.get("mimeType", "")).startswith("image/") and "data" in part:
                return 4096 * 4
            return 2 + sum(size(key) + size(element) + 2 for key, element in part.items())
        if isinstance(part, (list, tuple)):
            return 2 + sum(size(element) + 1 for element in part)
        return len(json_text(part))

    return (size(value) + 3) // 4


def as_object(value: object, description: str) -> JsonObject:
    if not isinstance(value, dict):
        raise ModelAPIError(f"{description} must be a JSON object")
    return value


def required_string(value: object, description: str) -> str:
    if not isinstance(value, str) or not value:
        raise ModelAPIError(f"{description} must be a nonempty string")
    return value


def array(value: object, description: str) -> list:
    if not isinstance(value, list):
        raise ModelAPIError(f"{description} must be a JSON array")
    return value


def usage_counts(
    data: object, input_key: str, output_key: str, total_key: str = "total_tokens",
) -> SamplingUsage | None:
    if not isinstance(data, dict):
        return None
    input_tokens = data.get(input_key)
    output_tokens = data.get(output_key)
    total_tokens = data.get(total_key)
    if type(input_tokens) is not int or input_tokens < 0:
        return None
    if type(output_tokens) is not int or output_tokens < 0:
        return None
    return SamplingUsage(
        input_tokens=input_tokens, output_tokens=output_tokens,
        total_tokens=total_tokens if type(total_tokens) is int and total_tokens >= 0 else None,
    )


def wire_name(name: ToolName) -> str:
    if (
        name.namespace is None and not name.name.startswith("wh_")
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", name.name)
    ):
        return name.name
    digest = sha256(json_text((name.namespace, name.name)).encode()).hexdigest()
    return f"wh_{digest[:56]}"


class WireTools:
    def __init__(
        self, specifications: tuple[ToolSpecification, ...], *, disabled: set[ToolCapability] | None = None,
    ) -> None:
        self._disabled = disabled if disabled is not None else set()
        self.used: set[ToolCapability] = set()
        self.declarations: list[JsonObject] = []
        self.names: dict[str, ToolName] = {}
        self.freeform_grammars: dict[str, str] = {}
        self.strict_names: set[str] = set()
        self.output_schemas: dict[str, JsonObject] = {}
        self.accepts_shell_batch = False
        for spec in specifications:
            name = wire_name(spec.name)
            if name in self.names:
                raise ModelAPIError(f"duplicate wire tool name {name}")
            self.names[name] = spec.name
            if spec.freeform_grammar is not None:
                self.freeform_grammars[name] = spec.freeform_grammar
            try:
                schema = as_object(load_json(spec.parameters), "tool parameters")
                if spec.output_schema is not None:
                    self.output_schemas[name] = as_object(load_json(spec.output_schema), "tool output schema")
            except ValueError as error:
                raise ModelAPIError(f"invalid schema for {name}") from error
            self.declarations.append({
                "name": name, "description": spec.description, "parameters": schema,
            })
            if spec.strict_parameters:
                self.strict_names.add(name)
            self.accepts_shell_batch |= spec.accepts_shell_batch

    def resolve(self, name: str) -> ToolName:
        if name in self.names:
            return self.names[name]
        return ToolName(name=name)

    def use(self, feature: ToolCapability) -> bool:
        if feature in self._disabled:
            return False
        self.used.add(feature)
        return True

    def openai_function(self, declaration: JsonObject, *, strict: bool) -> JsonObject:
        if not strict or declaration["name"] not in self.strict_names or not self.use(ToolCapability.STRICT):
            return declaration
        schema = declaration["parameters"]
        required = set(schema["required"])
        properties = {}
        # Strict OpenAI schemas require every property. The local tools treat
        # null like omission for options that have execution defaults.
        for name, field_schema in schema["properties"].items():
            if name not in required:
                field_schema = {**field_schema, "type": [field_schema["type"], "null"]}
                if "enum" in field_schema:
                    field_schema["enum"] = [*field_schema["enum"], None]
            properties[name] = field_schema
        return {
            **declaration, "strict": True,
            "parameters": {
                **schema, "properties": properties, "required": list(properties), "additionalProperties": False,
            },
        }


def supports_openai_strict_tools(model_id: str) -> bool:
    # Skip known legacy models. A compatible endpoint can support strict tools
    # under its own model aliases, so leave other names to capability negotiation.
    model = model_id.rsplit("/", 1)[-1].lower()
    return re.fullmatch(r"gpt-(?:3\.5-turbo.*|4(?:-.*)?|4o-2024-05-13)", model) is None


@dataclass(frozen=True, slots=True)
class NativeItem:
    protocol: str
    model: ModelSelection
    value: JsonObject = field(repr=False)


@dataclass(frozen=True, slots=True)
class AssistantResponse:
    items: tuple[ModelOutputItem, ...]
    results: tuple[ToolOutput, ...]
    end: ModelResponseEnd | None

    def paired_results(self) -> Iterator[tuple[ToolCall, ToolOutput]]:
        calls = tuple(item for item in self.items if isinstance(item, ToolCall))
        if len(calls) != len(self.results):
            raise ModelAPIError("tool calls and results are unpaired in sampling history")
        for call, result in zip(calls, self.results):
            if (call.call_id, call.tool_name, call.delivery_id) != (
                result.call_id, result.tool_name, result.delivery_id
            ):
                raise ModelAPIError("a tool result does not match its call in sampling history")
            yield call, result


def history_groups(
    history: tuple[ConversationItem, ...],
) -> Iterator[UserMessage | TurnInterrupted | AssistantResponse]:
    items: list[ModelOutputItem] = []
    results: list[ToolOutput] = []
    end: ModelResponseEnd | None = None

    for item in history:
        if isinstance(item, ToolOutput):
            results.append(item)
            continue
        boundary = isinstance(item, (UserMessage, TurnInterrupted))
        if boundary or end is not None or results:
            if items or results:
                yield AssistantResponse(tuple(items), tuple(results), end)
            items.clear()
            results.clear()
            end = None
        if isinstance(item, (UserMessage, TurnInterrupted)):
            yield item
        elif isinstance(item, ModelResponseEnd):
            end = item
        else:
            items.append(item)
    if items or results:
        yield AssistantResponse(tuple(items), tuple(results), end)


def user_text(item: UserMessage | TurnInterrupted) -> str:
    return item.text if isinstance(item, UserMessage) else item.message


def call_arguments(call: ToolCall) -> str:
    payload = call.payload
    if isinstance(payload, FunctionToolPayload):
        return payload.arguments
    if isinstance(payload, CustomToolPayload):
        key = "patch" if call.tool_name == APPLY_PATCH else "input"
        return json_text({key: payload.input})
    if isinstance(payload, PatchOperationPayload):
        try:
            return json_text({"patch": operation_patch_text(payload.operation)})
        except PatchError:
            return json_text({"operation": payload.operation})
    if isinstance(payload, ShellBatchPayload):
        action = payload.action
        if isinstance(action, dict) and isinstance(commands := action.get("commands"), list) and all(
            isinstance(command, str) for command in commands
        ):
            return json_text({"cmd": "\n".join(commands)})
        return json_text({"action": action})
    assert isinstance(payload, ToolSearchPayload)
    return json_text({"query": payload.query, "limit": payload.limit})


def historic_arguments(call: ToolCall) -> JsonObject:
    raw = call_arguments(call)
    try:
        value = load_json(raw)
    except ValueError:
        value = None
    return value if isinstance(value, dict) else {"invalid_arguments": raw}


def result_data(output: ToolOutput) -> JsonObject:
    result = output.result
    if isinstance(result, ImageToolResult):
        return {"image": {"path": result.path, "width": result.width, "height": result.height,
                          "source_width": result.source_width, "source_height": result.source_height}}
    if isinstance(result, ToolCallFailure):
        return {"error": result.message, "kind": result.kind.value}
    if isinstance(result, ShellBatchOutput):
        return {"commands": [asdict(command) for command in result.commands]}
    if output.tool_name == APPLY_PATCH and isinstance(result, dict):
        return result
    if isinstance(result, ExecCommandToolOutput):
        text = result.raw_output.text
        limit = result.max_output_tokens
        if limit is not None:
            encoded = text.encode()
            if len(encoded) > limit * 4:
                buffer = HeadTailBuffer(limit * 4)
                buffer.push_chunk(encoded)
                text = buffer.capture().text
        projected: JsonObject = {
            "output": text, "chunk_id": result.chunk_id, "wall_time_seconds": result.wall_time_seconds,
            "original_token_count": result.original_token_count,
        }
        if result.process_id is not None:
            projected["session_id"] = result.process_id
        if result.exit_code is not None:
            projected["exit_code"] = result.exit_code
        if result.timed_out:
            projected["timed_out"] = True
        return projected
    try:
        json_text(result)
    except (TypeError, ValueError) as error:
        raise ModelAPIError("tool result is not JSON serializable") from error
    return {"result": result}


def result_image(output: ToolOutput, request: SamplingRequest) -> ImageToolResult | None:
    if isinstance(output.result, ImageToolResult) and InputModality.IMAGE in (request.model_info.input_modalities or ()):
        return output.result
    return None


class ModelAdapter(ABC):
    """A single connection. The caller owns any injected HTTP client."""

    protocol: str
    default_base_url: str
    api_key_header: str
    api_key_prefix = ""

    def supports_original_image_detail(self, model_id: str) -> bool:
        return (
            self.protocol in ("responses", "chat_completions")
            and re.match(r"gpt-(?:5\.[456]|6(?:\.\d+)?)(?:$|-)", model_id.rsplit("/", 1)[-1]) is not None
        )

    def __init__(
        self, *, connection_id: str, api_key: str | None, base_url: str | None = None,
        instructions: str | None = None, max_output_tokens: int | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not isinstance(connection_id, str) or not connection_id.strip():
            raise ValueError("connection_id must be nonempty")
        if max_output_tokens is not None and (
            type(max_output_tokens) is not int or max_output_tokens <= 0
        ):
            raise ValueError("max_output_tokens must be a positive integer")
        self.connection_id = connection_id
        self.base_url = (self.default_base_url if base_url is None else base_url).rstrip("/")
        url = urlsplit(self.base_url)
        if (
            url.scheme not in ("http", "https") or not url.hostname
            or url.username is not None or url.query or url.fragment
        ):
            raise ValueError("base_url must be an HTTP API root without credentials, query or fragment")
        self._headers = (
            {self.api_key_header: self.api_key_prefix + api_key} if api_key is not None else {}
        )
        self.instructions = instructions
        self.max_output_tokens = max_output_tokens
        self._http_client = http_client
        self._disabled_tool_capabilities: dict[str, set[ToolCapability]] = {}

    def same_configuration(self, other: "ModelAdapter") -> bool:
        return (
            type(self) is type(other)
            and self.base_url == other.base_url
            and self._headers == other._headers
            and self.instructions == other.instructions
            and self.max_output_tokens == other.max_output_tokens
            and self._http_client is other._http_client
        )

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[httpx.AsyncClient]:
        if self._http_client is not None:
            yield self._http_client
        else:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=15)) as client:
                yield client

    @abstractmethod
    def request_body(self, request: SamplingRequest, tools: WireTools) -> JsonObject: ...

    @abstractmethod
    def request_path(self, request: SamplingRequest) -> str: ...

    @abstractmethod
    def decode(
        self, request: SamplingRequest, tools: WireTools, events: AsyncIterator[JsonObject | None],
    ) -> AsyncGenerator[SamplingEvent, None]: ...

    def request_headers(self) -> dict[str, str]:
        return self._headers

    def output_limit(self, request: SamplingRequest) -> int | None:
        return request.max_output_tokens or self.max_output_tokens or request.model_info.max_output_tokens

    def measure_input(self, request: SamplingRequest) -> int:
        disabled = self._disabled_tool_capabilities.get(request.model_selection.model_id, set())
        body = self.request_body(request, WireTools(request.tools, disabled=disabled))
        return estimated_input_tokens(body)

    async def stream(self, request: SamplingRequest, /) -> AsyncGenerator[SamplingEvent, None]:
        if request.model_selection.connection_id != self.connection_id:
            raise ModelAPIError("sampling request belongs to a different model connection")
        disabled = self._disabled_tool_capabilities.setdefault(request.model_selection.model_id, set())
        path = self.request_path(request)
        async with self._client() as client:
            while True:
                tools = WireTools(request.tools, disabled=disabled)
                payload = self.request_body(request, tools)
                events = stream_sse(client, self.base_url + path, self.request_headers(), payload)
                emitted = False
                try:
                    async with aclosing(events):
                        async with aclosing(self.decode(request, tools, events)) as decoded:
                            async for event in decoded:
                                emitted = True
                                yield event
                except ModelAPIError as error:
                    capability = None if emitted else rejected_capability(error, payload, tools.used)
                    if capability is None:
                        raise
                    disabled.add(capability)
                else:
                    return

    def native(self, item: ModelOutputItem, request: SamplingRequest) -> JsonObject | None:
        state = item.state if isinstance(item, ModelContinuation) else item.continuation_state
        return self.native_state(state, request)

    def native_state(self, state: object, request: SamplingRequest) -> JsonObject | None:
        if isinstance(state, NativeItem) and (
            state.protocol == self.protocol and state.model == request.model_selection
        ):
            return state.value
        return None

    def text(
        self, request: SamplingRequest, raw: JsonObject, text: str, *,
        phase: AssistantPhase = AssistantPhase.FINAL_ANSWER, message_id: str | None = None,
    ) -> OutputItemDone:
        state = NativeItem(self.protocol, request.model_selection, raw)
        return OutputItemDone(AssistantMessage(
            text, phase=phase, message_id=message_id, continuation_state=state,
        ))

    def opaque(self, request: SamplingRequest, raw: JsonObject) -> OutputItemDone:
        return OutputItemDone(ModelContinuation(NativeItem(self.protocol, request.model_selection, raw)))

    def call(
        self, request: SamplingRequest, tools: WireTools, raw: JsonObject, *,
        name: object, call_id: object, arguments: str,
    ) -> OutputItemDone:
        name = required_string(name, "tool name")
        call_id = required_string(call_id, "tool call ID")
        return OutputItemDone(ToolCall(
            tool_name=tools.resolve(name), call_id=call_id, delivery_id=uuid4().hex,
            payload=FunctionToolPayload(arguments),
            continuation_state=NativeItem(self.protocol, request.model_selection, raw),
        ))
