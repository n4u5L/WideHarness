"""Async JSON-over-SSE transport shared by the model adapters."""

import json
from collections.abc import AsyncGenerator
from typing import Any, Never

import httpx

from ..model_client import RetryableSamplingError

JsonObject = dict[str, Any]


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
    ):
        super().__init__(message)
        self.code = code
        self.status = status
        self.param = param
        self.validation_issues = validation_issues

    @property
    def context_window_exceeded(self) -> bool:
        if self.code in ("context_length_exceeded", "context_window_exceeded", "max_input_tokens_exceeded"):
            return True
        if self.status not in (None, 400, 413):
            return False
        message = str(self).lower()
        return message.startswith(("prompt is too long:", "the input token count ")) and "token" in message


_TERMINAL_ERRORS = frozenset({
    "insufficient_quota", "billing_hard_limit_reached", "context_length_exceeded",
    "invalid_request_error", "authentication_error", "permission_error",
})
_RETRYABLE_ERRORS = frozenset({
    "server_error", "internal_server_error", "api_error", "overloaded_error",
    "rate_limit_error", "rate_limit_exceeded", "temporarily_unavailable",
    "internal", "unavailable", "deadline_exceeded", "resource_exhausted",
})


def api_error(
    event: JsonObject, *, status: int | None = None,
) -> ModelAPIError | RetryableSamplingError:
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
    http_retry = status in (408, 409, 429) or status is not None and 500 <= status <= 599
    stream_retry = status is None and not _RETRYABLE_ERRORS.isdisjoint(codes)
    if _TERMINAL_ERRORS.isdisjoint(codes) and (http_retry or stream_retry):
        return RetryableSamplingError(message)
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
        validation_issues=tuple(issues),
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


async def stream_sse(
    client: httpx.AsyncClient, url: str, headers: dict[str, str], payload: JsonObject,
) -> AsyncGenerator[JsonObject | None, None]:
    """Yield one JSON object per SSE event, with None for the [DONE] sentinel."""
    try:
        async with client.stream(
            "POST", url, headers={"Accept": "text/event-stream", **headers},
            json=payload, follow_redirects=False,
        ) as response:
            if response.is_error or response.is_redirect:
                try:
                    body = await _error_body(response)
                except httpx.TransportError:
                    body = {}
                raise api_error(body, status=response.status_code)
            mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if mime != "text/event-stream":
                raise ModelAPIError("model endpoint did not return an SSE stream")
            response.encoding = "utf-8"
            data_lines: list[str] = []
            name = ""
            first_line = True
            async for line in response.aiter_lines():
                if first_line:
                    line = line.removeprefix("\ufeff")
                    first_line = False
                if not line:
                    if data_lines:
                        data = "\n".join(data_lines)
                        if data.strip() == "[DONE]":
                            yield None
                        else:
                            try:
                                event = load_json(data)
                            except ValueError as error:
                                raise ModelAPIError("invalid JSON in model stream") from error
                            if not isinstance(event, dict):
                                raise ModelAPIError("model stream event must be a JSON object")
                            if name and "type" not in event:
                                event["type"] = name
                            yield event
                    data_lines.clear()
                    name = ""
                    continue
                field, _, value = line.partition(":")
                if field == "data":
                    data_lines.append(value.removeprefix(" "))
                elif field == "event":
                    name = value.removeprefix(" ")
    except (httpx.TransportError, httpx.DecodingError) as error:
        raise RetryableSamplingError(f"model transport interrupted ({type(error).__name__})") from error
