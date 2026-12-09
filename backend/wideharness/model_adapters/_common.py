"""Request configuration, native history and tool result projection."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import aclosing
from dataclasses import asdict, dataclass, field
from functools import cached_property
from hashlib import sha256
from hmac import digest
from http.cookiejar import CookieJar, DefaultCookiePolicy
from secrets import token_bytes
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx

from ..apply_patch import PatchError, TOOL_NAME as APPLY_PATCH, operation_patch_text
from ..exec_process import HeadTailBuffer
from ..file_tools import ImageToolResult
from ..model_client import (
    AssistantMessage, AssistantPhase, Completed, ConversationItem, ModelContinuation,
    ModelOutputItem, ModelResponseEnd, OutputItemDone, RetryableSamplingError, SamplingEvent, SamplingRequest,
    SamplingUsage, ToolCallFailure, ToolOutput, TurnInterrupted, UserMessage,
)
from ..process_manager import ExecCommandToolOutput, ShellBatchOutput
from ..model_info import InputModality
from ..session import ModelSelection
from ..tool_name import ToolName
from ..tool_types import (
    CustomToolPayload, FunctionToolPayload, PatchOperationPayload, ShellBatchPayload, ToolCall,
    ToolFailureKind, ToolSearchPayload, ToolSpecification,
)
from ._sse import (
    JsonObject, ModelAPIError, NativeEvent, NativeResponse, StreamTiming, api_error, load_json, request_json,
    stream_events, stream_sse,
)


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


def resource_segment(value: str, description: str) -> str:
    value = required_string(value, description)
    if value in (".", ".."):
        raise ValueError(f"invalid {description}")
    return quote(value, safe="")


def array(value: object, description: str) -> list:
    if not isinstance(value, list):
        raise ModelAPIError(f"{description} must be a JSON array")
    return value


def usage_counts(
    data: object, input_key: str, output_key: str, total_key: str = "total_tokens",
    *, cached: object = None,
) -> SamplingUsage | None:
    if not isinstance(data, dict):
        return None
    input_tokens = token_count(data.get(input_key))
    output_tokens = token_count(data.get(output_key))
    total_tokens = token_count(data.get(total_key))
    cached_tokens = token_count(cached)
    if input_tokens is not None and cached_tokens is not None and cached_tokens > input_tokens:
        cached_tokens = None
    if input_tokens is None and output_tokens is None and total_tokens is None and cached_tokens is None:
        return None
    return SamplingUsage(
        input_tokens=input_tokens, output_tokens=output_tokens,
        total_tokens=total_tokens, cached_tokens=cached_tokens,
    )


def token_count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def output_tokens_without(output_tokens: int | None, *excluded: object) -> int | None:
    if output_tokens is None:
        return None
    for value in excluded:
        tokens = token_count(value)
        if tokens is None:
            return None
        output_tokens -= tokens
    return output_tokens if output_tokens >= 0 else None


def usage_detail(data: object, key: str, field: str) -> object:
    details = data.get(key) if isinstance(data, dict) else None
    return details.get(field) if isinstance(details, dict) else None


def wire_name(name: ToolName) -> str:
    if (
        name.namespace is None and not name.name.startswith("wh_")
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", name.name)
    ):
        return name.name
    digest = sha256(json_text((name.namespace, name.name)).encode()).hexdigest()
    return f"wh_{digest[:56]}"


class WireTools:
    def __init__(self, specifications: tuple[ToolSpecification, ...]) -> None:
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

    def openai_function(self, declaration: JsonObject, *, strict: bool) -> JsonObject:
        if not strict or declaration["name"] not in self.strict_names:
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


@dataclass(frozen=True, slots=True)
class NativeItem:
    protocol: str
    model: ModelSelection
    value: JsonObject = field(repr=False)
    origin: str | None = field(default=None, repr=False)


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
    if isinstance(item, TurnInterrupted):
        return item.message
    if item.image_paths and not item.images:
        return f"{item.text}\n[Image attachment]".strip()
    return item.text


def user_images(item: UserMessage | TurnInterrupted) -> tuple[ImageToolResult, ...]:
    return item.images if isinstance(item, UserMessage) else ()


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
        data: JsonObject = {"commands": [asdict(command) for command in result.commands]}
        if result.not_started:
            data["not_started"] = result.not_started
        if result.error is not None:
            data.update(error=result.error, kind=ToolFailureKind.EFFECT_UNKNOWN.value)
        return data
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
            projected["kind"] = ToolFailureKind.EFFECT_UNKNOWN.value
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


_PROCESS_REPLAY_SECRET = token_bytes(32)


class DefaultModelHttpClient:
    """Lazily open a connection pool on its owner's event loop."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._closed = False

    def get(self) -> httpx.AsyncClient:
        if self._closed:
            raise RuntimeError("model HTTP client is closed")
        if self._client is None:
            # Keep provider cookies from carrying over to another request.
            cookies = CookieJar(policy=DefaultCookiePolicy(allowed_domains=()))
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=15), cookies=cookies)
        return self._client

    async def aclose(self) -> None:
        self._closed = True
        if self._client is not None:
            await self._client.aclose()


class ModelAdapter(ABC):
    """A single connection. Call aclose() to release its owned HTTP client."""

    protocol: str
    default_base_url: str
    api_key_header: str
    api_key_prefix = ""
    native_resource = ""
    native_stream_flag = True
    native_stream_query: JsonObject | None = None
    native_end_events: frozenset[str] = frozenset()
    native_done_sentinel = False
    native_framed_eof = False

    def __init__(
        self, *, connection_id: str, api_key: str | None, base_url: str | None = None,
        instructions: str | None = None, max_output_tokens: int | None = None,
        http_client: httpx.AsyncClient | None = None,
        default_http_client: DefaultModelHttpClient | None = None,
        replay_secret: bytes | None = None,
        headers: dict[str, str] | None = None,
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
        if headers is not None and (not isinstance(headers, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in headers.items()
        )):
            raise TypeError("headers must be an object with string names and values")
        self._headers = {self.api_key_header.lower(): self.api_key_prefix + api_key} if api_key is not None else {}
        self._headers.update({key.lower(): value for key, value in (headers or {}).items()})
        self.instructions = instructions
        self.max_output_tokens = max_output_tokens
        self._http_client = http_client
        self._default_http_client = default_http_client or DefaultModelHttpClient()
        self._owns_default_http_client = default_http_client is None and http_client is None
        self._replay_secret = replay_secret if replay_secret is not None else _PROCESS_REPLAY_SECRET
        self._transport_scope = uuid4().hex if http_client is not None else None

    @cached_property
    def replay_origin(self) -> str:
        identity = (
            self.protocol, self.connection_id, self.base_url,
            sorted((key.lower(), value) for key, value in self.request_headers().items()),
            self._transport_scope,
        )
        return digest(self._replay_secret, json_text(identity).encode(), "sha256").hex()

    def same_configuration(self, other: "ModelAdapter") -> bool:
        return (
            type(self) is type(other)
            and self.base_url == other.base_url
            and self.request_headers() == other.request_headers()
            and self.instructions == other.instructions
            and self.max_output_tokens == other.max_output_tokens
            and self._http_client is other._http_client
        )

    def _client(self) -> httpx.AsyncClient:
        return self._http_client if self._http_client is not None else self._default_http_client.get()

    async def aclose(self) -> None:
        if self._owns_default_http_client:
            await self._default_http_client.aclose()

    @abstractmethod
    def request_body(self, request: SamplingRequest, tools: WireTools) -> JsonObject: ...

    @abstractmethod
    def request_path(self, request: SamplingRequest) -> str: ...

    @abstractmethod
    def decode(
        self, request: SamplingRequest, tools: WireTools, events: AsyncIterator[JsonObject | None],
        timing: StreamTiming | None = None,
    ) -> AsyncGenerator[SamplingEvent, None]: ...

    def request_headers(self) -> dict[str, str]:
        return self._headers

    def _native_create_path(self, model: str | None, *, stream: bool) -> str:
        if model is not None:
            raise ValueError("select the model in the native JSON payload")
        return self.native_resource

    async def _native_request(
        self, method: str, path: str, *, payload: JsonObject | None = None, query: JsonObject | None = None,
    ) -> NativeResponse:
        return await request_json(
            self._client(), method, self.base_url + path, self.request_headers(), payload, query,
        )

    async def create_native(self, payload: JsonObject, *, model: str | None = None) -> NativeResponse:
        """Send a provider-native JSON request. The caller interprets the result status and fields."""
        if self.native_stream_flag and (stream := payload.get("stream")) is not None and stream is not False:
            raise ValueError("create_native cannot request streaming")
        return await self._native_request("POST", self._native_create_path(model, stream=False), payload=payload)

    async def _native_stream(
        self, method: str, path: str, *, payload: JsonObject | None = None, query: JsonObject | None = None,
    ) -> AsyncGenerator[NativeEvent, None]:
        request_id = None
        async with aclosing(stream_events(
            self._client(), method, self.base_url + path, self.request_headers(), payload, query,
            require_framed_eof=self.native_framed_eof,
        )) as frames:
            async for frame in frames:
                request_id = frame.request_id
                if frame.data is None and not self.native_done_sentinel:
                    raise ModelAPIError("unexpected [DONE] sentinel", request_id=request_id)
                if frame.data is not None and (frame.type == "error" or frame.data.get("error") is not None):
                    raise api_error(frame.data, request_id=request_id)
                finished = frame.data is None or frame.type in self.native_end_events
                yield frame
                if finished:
                    return
        if not self.native_framed_eof:
            raise ModelAPIError("model stream closed before its terminal event", kind="incomplete", request_id=request_id)

    async def stream_native(self, payload: JsonObject, *, model: str | None = None) -> AsyncGenerator[NativeEvent, None]:
        """Yield unchanged JSON frames through protocol end, which need not mean generation success."""
        if self.native_stream_flag:
            if "stream" in payload and payload["stream"] is not True:
                raise ValueError("stream_native requires stream to be absent or true")
            payload = {**payload, "stream": True}
        path = self._native_create_path(model, stream=True)
        async with aclosing(self._native_stream("POST", path, payload=payload, query=self.native_stream_query)) as frames:
            async for frame in frames:
                yield frame

    def output_limit(self, request: SamplingRequest) -> int | None:
        requested = request.max_output_tokens or self.max_output_tokens
        maximum = request.model_info.max_output_tokens
        if requested is not None and maximum is not None:
            return min(requested, maximum)
        return requested or maximum

    def measure_input(self, request: SamplingRequest) -> int:
        body = self.request_body(request, WireTools(request.tools))
        return estimated_input_tokens(body)

    async def stream(self, request: SamplingRequest, /) -> AsyncGenerator[SamplingEvent, None]:
        if request.model_selection.connection_id != self.connection_id:
            raise ModelAPIError("sampling request belongs to a different model connection")
        path = self.request_path(request)
        tools = WireTools(request.tools)
        payload = self.request_body(request, tools)
        timing = StreamTiming()
        events = stream_sse(
            self._client(), self.base_url + path, self.request_headers(), payload, params=self.native_stream_query,
            require_framed_eof=self.native_framed_eof, timing=timing,
        )
        try:
            async with aclosing(events), aclosing(self.decode(request, tools, events, timing)) as decoded:
                async for event in decoded:
                    yield event
                    if isinstance(event, Completed):
                        return
        except ModelAPIError as error:
            if error.retryable_before_send:
                raise RetryableSamplingError(str(error)) from error
            raise
        raise ModelAPIError("model stream closed before completion", kind="incomplete")

    def native(self, item: ModelOutputItem, request: SamplingRequest) -> JsonObject | None:
        state = item.state if isinstance(item, ModelContinuation) else item.continuation_state
        return self.native_state(state, request)

    def native_state(self, state: object, request: SamplingRequest) -> JsonObject | None:
        if isinstance(state, NativeItem) and (
            state.protocol == self.protocol and state.model == request.model_selection
            and state.origin == self.replay_origin
        ):
            return state.value
        return None

    def capture_native(self, request: SamplingRequest, raw: JsonObject) -> NativeItem:
        return NativeItem(self.protocol, request.model_selection, raw, self.replay_origin)

    def text(
        self, request: SamplingRequest, raw: JsonObject, text: str, *,
        phase: AssistantPhase = AssistantPhase.FINAL_ANSWER, message_id: str | None = None,
    ) -> OutputItemDone:
        state = self.capture_native(request, raw)
        return OutputItemDone(AssistantMessage(
            text, phase=phase, message_id=message_id, continuation_state=state,
        ))

    def opaque(self, request: SamplingRequest, raw: JsonObject) -> OutputItemDone:
        return OutputItemDone(ModelContinuation(self.capture_native(request, raw)))

    def call(
        self, request: SamplingRequest, tools: WireTools, raw: JsonObject, *,
        name: object, call_id: object, arguments: str,
    ) -> OutputItemDone:
        name = required_string(name, "tool name")
        call_id = required_string(call_id, "tool call ID")
        return OutputItemDone(ToolCall(
            tool_name=tools.resolve(name), call_id=call_id, delivery_id=uuid4().hex,
            payload=FunctionToolPayload(arguments),
            continuation_state=self.capture_native(request, raw),
        ))
