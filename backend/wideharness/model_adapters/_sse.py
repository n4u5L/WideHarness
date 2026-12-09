"""Native JSON and SSE transport shared by the model adapters."""

import asyncio
import json
import re
import socket
import ssl
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import isfinite
from time import monotonic_ns
from typing import Any, Never

import httpx

from ..model_client import RetryableSamplingError, SamplingUsage

JsonObject = dict[str, Any]

_SSE_PROGRESS_TIMEOUT = 600.0
_SSE_HEARTBEAT_TYPES = frozenset({"ping", "heartbeat", "keepalive", "keep-alive"})


@dataclass(slots=True)
class StreamTiming:
    sent_ns: int | None = None
    received_ns: int | None = None
    first_output_ns: int | None = None
    last_output_ns: int | None = None
    first_text_ns: int | None = None
    covered: bool = True

    def output(self) -> None:
        if self.first_output_ns is None:
            self.first_output_ns = self.received_ns
        self.last_output_ns = self.received_ns

    def text(self, received_ns: int | None) -> None:
        if received_ns is not None and (self.first_text_ns is None or received_ns < self.first_text_ns):
            self.first_text_ns = received_ns

    def first_text_delay(self) -> int | None:
        if self.sent_ns is not None and self.first_text_ns is not None:
            return self.first_text_ns - self.sent_ns
        return None

    def output_rate_sample(self, output_tokens: int | None) -> tuple[int | None, int | None]:
        start, end = self.first_output_ns, self.last_output_ns
        if not self.covered or output_tokens is None or output_tokens <= 1 or start is None or end is None or end <= start:
            return None, None
        # The first token starts the clock. SSE can batch tokens, so this is a client-side estimate.
        return output_tokens - 1, end - start


@dataclass(frozen=True, slots=True)
class NativeResponse:
    status: int
    request_id: str | None
    data: JsonObject = field(repr=False)


@dataclass(frozen=True, slots=True)
class NativeEvent:
    event: str
    event_id: str | None
    request_id: str | None
    data: JsonObject | None = field(repr=False)

    @property
    def type(self) -> str:
        kind = self.data.get("type") if self.data is not None else None
        return kind if isinstance(kind, str) else self.event

    @property
    def is_heartbeat(self) -> bool:
        return self.data is not None and self.data.get("error") is None and self.type in _SSE_HEARTBEAT_TYPES


def _unique_fields(pairs: list[tuple[str, Any]]) -> JsonObject:
    value: JsonObject = {}
    for key, field in pairs:
        if key in value:
            raise ValueError("duplicate JSON field")
        value[key] = field
    return value


def _reject_constant(value: str) -> Never:
    raise ValueError(f"invalid JSON constant {value}")


def load_json(data: str | bytes | bytearray) -> Any:
    return json.loads(data, object_pairs_hook=_unique_fields, parse_constant=_reject_constant)


class ModelAPIError(RuntimeError):
    """A terminal provider error or invalid response."""

    def __init__(
        self, message: str, *, code: str | None = None, status: int | None = None, param: str | None = None,
        validation_issues: tuple[tuple[str, str, str], ...] = (),
        kind: str = "invalid_response", request_id: str | None = None,
        body: JsonObject | None = None, outcome_unknown: bool = False, retryable_before_send: bool = False,
        retry_after: float | None = None, usage: SamplingUsage | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.status = status
        self.param = param
        self.validation_issues = validation_issues
        self.kind = kind
        self.request_id = request_id
        self.body = body
        self.outcome_unknown = outcome_unknown or kind == "incomplete"
        self.retryable_before_send = retryable_before_send
        self.retry_after = retry_after
        self.usage = usage

    @property
    def stream_interrupted(self) -> bool:
        return self.outcome_unknown and self.kind in ("transport", "incomplete")

    @property
    def context_window_exceeded(self) -> bool:
        if self.kind != "http" or self.status not in (400, 413):
            return False
        if self.code in ("context_length_exceeded", "context_window_exceeded", "max_input_tokens_exceeded"):
            return True
        message = str(self).lower()
        return message.startswith(("prompt is too long:", "the input token count ")) and "token" in message


def sampling_retry_delay(error: ModelAPIError | RetryableSamplingError, attempt: int) -> float | None:
    backoff = 0.2 * 2 ** min(attempt, 4)
    if isinstance(error, RetryableSamplingError):
        return backoff
    if error.retry_after is not None:
        return max(backoff, error.retry_after)
    return None


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        seconds = float(value)
        return seconds if isfinite(seconds) else None
    try:
        deadline = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return None
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    return max(0.0, (deadline - datetime.now(UTC)).total_seconds())


def api_error(
    event: JsonObject, *, status: int | None = None, request_id: str | None = None,
    retry_after: float | None = None,
) -> ModelAPIError:
    data = event.get("error", event)
    if not isinstance(data, dict):
        data = {}
    codes = [
        value.lower() for key in ("code", "type", "status")
        if isinstance(value := data.get(key), str) and value.lower() != "error"
    ]
    code = codes[0] if codes else None
    message = data.get("message") or event.get("message")
    if not isinstance(message, str) or not message:
        message = f"model API returned HTTP {status}" if status is not None else "model stream failed"
    param = data.get("param")
    issues = []
    details = data.get("detail")
    if isinstance(details, list):
        for issue in details:
            if not isinstance(issue, dict):
                continue
            kind, location, description = issue.get("type"), issue.get("loc"), issue.get("msg")
            if isinstance(kind, str) and isinstance(location, list) and isinstance(description, str):
                issues.append((kind, ".".join(str(part) for part in location), description))
    return ModelAPIError(
        message, code=code, status=status, param=param if isinstance(param, str) else None,
        validation_issues=tuple(issues), kind="http" if status is not None else "stream",
        request_id=request_id, body=event,
        outcome_unknown=status is not None and (status == 408 or status >= 500),
        retry_after=retry_after,
    )


async def _error_body(response: httpx.Response) -> JsonObject:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body.extend(chunk[:32_768 - len(body)])
        if len(body) == 32_768:
            break
    try:
        data = load_json(body)
    except (UnicodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _request_id(response: httpx.Response) -> str | None:
    return (
        response.headers.get("x-request-id") or response.headers.get("request-id")
        or response.headers.get("x-goog-request-id")
    )


def _transient_connect_failure(error: BaseException) -> bool:
    # HTTPX and httpcore chain the original socket or TLS exception.
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, ssl.SSLError):
            return False
        if isinstance(cause, socket.gaierror):
            return cause.errno == socket.EAI_AGAIN
        cause = cause.__cause__
    return True


@asynccontextmanager
async def _open_response(
    client: httpx.AsyncClient, method: str, url: str, headers: dict[str, str],
    payload: JsonObject | None, params: JsonObject | None, *, accept: str, timing: StreamTiming | None = None,
) -> AsyncIterator[httpx.Response]:
    response = None
    try:
        request = client.build_request(method, url, headers={"Accept": accept, **headers}, json=payload, params=params)
        if timing is not None:
            timing.sent_ns = monotonic_ns()
        response = await client.send(request, stream=True, follow_redirects=False)
        try:
            if not response.is_success:
                try:
                    body = await _error_body(response)
                except (httpx.TransportError, httpx.DecodingError):
                    body = {}
                status = response.status_code
                raise api_error(
                    body, status=status, request_id=_request_id(response),
                    retry_after=_retry_after(response.headers.get("Retry-After")) if status == 503 else None,
                )
            yield response
        finally:
            await response.aclose()
    except (httpx.TransportError, httpx.DecodingError) as error:
        before_send = response is None and isinstance(
            error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout),
        )
        raise ModelAPIError(
            f"model transport interrupted ({type(error).__name__})", kind="transport",
            code="read_timeout" if isinstance(error, httpx.ReadTimeout) else None,
            request_id=_request_id(response) if response is not None else None,
            outcome_unknown=not before_send,
            retryable_before_send=before_send and _transient_connect_failure(error),
        ) from error


async def request_json(
    client: httpx.AsyncClient, method: str, url: str, headers: dict[str, str],
    payload: JsonObject | None, params: JsonObject | None,
) -> NativeResponse:
    async with _open_response(client, method, url, headers, payload, params, accept="application/json") as response:
        try:
            data = load_json(await response.aread())
            if not isinstance(data, dict):
                raise ValueError("expected JSON object")
        except (UnicodeError, ValueError) as error:
            raise ModelAPIError("invalid JSON in model response", request_id=_request_id(response)) from error
        return NativeResponse(response.status_code, _request_id(response), data)


_LINE_BREAK = re.compile(rb"[\r\n]")


async def _sse_lines(response: httpx.Response, timing: StreamTiming | None) -> AsyncGenerator[bytes, None]:
    tail = bytearray()
    skip_lf = False
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        if timing is not None:
            timing.received_ns = monotonic_ns()
        start = int(skip_lf and chunk.startswith(b"\n"))
        skip_lf = False
        for match in _LINE_BREAK.finditer(chunk, start):
            index = match.start()
            if index < start:
                continue
            line = chunk[start:index]
            if tail:
                tail.extend(line)
                line = bytes(tail)
                tail.clear()
            start = index + 1
            if chunk[index] == 13:
                if start == len(chunk):
                    skip_lf = True
                elif chunk[start] == 10:
                    start += 1
            yield line
        tail.extend(chunk[start:])
    if tail and not tail.startswith(b":"):
        raise ModelAPIError("model stream ended inside an SSE line", kind="incomplete", request_id=_request_id(response))


async def stream_events(
    client: httpx.AsyncClient, method: str, url: str, headers: dict[str, str],
    payload: JsonObject | None = None, params: JsonObject | None = None, *, require_framed_eof: bool = False,
    timing: StreamTiming | None = None,
) -> AsyncGenerator[NativeEvent, None]:
    async with _open_response(client, method, url, headers, payload, params, accept="text/event-stream", timing=timing) as response:
        request_id = _request_id(response)
        try:
            mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if mime != "text/event-stream":
                raise ModelAPIError("model endpoint did not return an SSE stream", request_id=request_id)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _SSE_PROGRESS_TIMEOUT
            data_lines: list[str] = []
            name = ""
            event_id = None
            first_line = True
            async with aclosing(_sse_lines(response, timing)) as lines:
                while True:
                    if loop.time() >= deadline:
                        raise TimeoutError
                    async with asyncio.timeout_at(deadline):
                        async for raw in lines:
                            line = raw.decode("utf-8-sig" if first_line else "utf-8")
                            first_line = False
                            if not line:
                                event_name, name = name or "message", ""
                                if not data_lines:
                                    continue
                                data = "\n".join(data_lines)
                                data_lines.clear()
                                event = None if data == "[DONE]" else load_json(data)
                                if not isinstance(event, dict) and data != "[DONE]":
                                    raise ValueError("expected JSON object")
                                frame = NativeEvent(event_name, event_id, request_id, event)
                                break
                            field_name, _, value = line.partition(":")
                            value = value.removeprefix(" ")
                            if field_name == "data":
                                data_lines.append(value)
                            elif field_name == "event":
                                name = value
                            elif field_name == "id" and "\x00" not in value:
                                event_id = value
                        else:
                            break
                    yield frame
                    if not frame.is_heartbeat:
                        deadline = loop.time() + _SSE_PROGRESS_TIMEOUT
            if data_lines:
                raise ModelAPIError("model stream ended inside an SSE event", kind="incomplete", request_id=request_id)
            if require_framed_eof and response.http_version.startswith("HTTP/1.") and not (
                response.headers.get("content-length") is not None
                or response.headers.get("transfer-encoding", "").lower().strip() == "chunked"
            ):
                raise ModelAPIError("model stream ended without a verifiable HTTP boundary", kind="incomplete", request_id=request_id)
        except TimeoutError as error:
            raise ModelAPIError(
                "model stream timed out waiting for a model event", code="sse_progress_timeout",
                kind="transport", request_id=request_id, outcome_unknown=True,
            ) from error
        except (UnicodeError, ValueError) as error:
            raise ModelAPIError("invalid JSON or UTF-8 in model stream", request_id=request_id) from error


async def stream_sse(
    client: httpx.AsyncClient, url: str, headers: dict[str, str], payload: JsonObject,
    *, params: JsonObject | None = None, require_framed_eof: bool = False,
    timing: StreamTiming | None = None,
) -> AsyncGenerator[JsonObject | None, None]:
    async with aclosing(stream_events(
        client, "POST", url, headers, payload, params, require_framed_eof=require_framed_eof, timing=timing,
    )) as events:
        async for frame in events:
            if frame.is_heartbeat:
                continue
            event = frame.data
            if event is not None and frame.event != "message" and "type" not in event:
                event["type"] = frame.event
            yield event
