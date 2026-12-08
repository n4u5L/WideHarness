"""Shared JSON framing and operation dispatch for local backend hosts."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import struct
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .backend import Backend


MAX_FRAME = 16 * 1024 * 1024
MAX_QUEUED_BYTES = 32 * 1024 * 1024
MAX_QUEUED_FRAMES = 256
HISTORY_BATCH_BYTES = 256 * 1024
HISTORY_TIMEOUT = 30
_LOG = logging.getLogger(__name__)


def frame(message: dict[str, Any]) -> bytes:
    return frame_payload(encode(message))


def encode(message: dict[str, Any]) -> bytes:
    return json.dumps(message, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def frame_payload(payload: bytes) -> bytes:
    if not 0 < len(payload) <= MAX_FRAME:
        raise ValueError("backend response exceeds the pipe frame limit")
    return struct.pack(">I", len(payload)) + payload


def frame_size(header: bytes) -> int:
    if len(header) != 4:
        raise EOFError("incomplete frame header")
    (size,) = struct.unpack(">I", header)
    if not 0 < size <= MAX_FRAME:
        raise ValueError("invalid frame length")
    return size


def decode(payload: bytes) -> dict[str, Any]:
    message = json.loads(payload)
    if not isinstance(message, dict):
        raise ValueError("frame must be an object")
    return message


async def read_stream(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    try:
        first = await reader.read(1)
        if not first:
            return None
        async with asyncio.timeout(30):
            size = frame_size(first + await reader.readexactly(3))
            return decode(await reader.readexactly(size))
    except asyncio.IncompleteReadError as error:
        raise EOFError("incomplete frame") from error


async def write_stream(writer: asyncio.StreamWriter, data: bytes) -> None:
    async with asyncio.timeout(30):
        writer.write(data)
        await writer.drain()


class Output:
    """Bound queued control/events and allow one history frame at a time."""

    def __init__(self, write: Callable[[bytes], Awaitable[None]], abort: Callable[[], None]) -> None:
        self._write = write
        self._abort = abort
        self._pending: deque[bytes] = deque()
        self._pending_bytes = 0
        self._history: tuple[bytes, asyncio.Future[None]] | None = None
        self._changed = asyncio.Event()
        self._closing = False
        self._task = asyncio.create_task(self._run())

    def send(self, data: bytes) -> None:
        if self._closing:
            return
        if len(self._pending) >= MAX_QUEUED_FRAMES or self._pending_bytes + len(data) > MAX_QUEUED_BYTES:
            self.abort()
            return
        self._pending.append(data)
        self._pending_bytes += len(data)
        self._changed.set()

    async def send_history(self, data: bytes) -> None:
        if self._closing:
            raise EOFError("output is closed")
        assert self._history is None
        delivered = asyncio.get_running_loop().create_future()
        self._history = data, delivered
        self._changed.set()
        try:
            await delivered
        finally:
            if self._history is not None and self._history[1] is delivered:
                self._history = None

    def abort(self) -> None:
        if self._closing:
            return
        self._pending.clear()
        self._pending_bytes = 0
        self._closing = True
        self._abort()
        self._task.cancel()

    async def close(self, *, drain: bool = False) -> None:
        self._closing = True
        self._changed.set()
        if not drain:
            self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self) -> None:
        try:
            while True:
                if self._pending:
                    data = self._pending.popleft()
                    self._pending_bytes -= len(data)
                    await self._write(data)
                elif self._history is not None:
                    data, delivered = self._history
                    self._history = None
                    try:
                        await self._write(data)
                    finally:
                        if not delivered.done():
                            delivered.set_result(None)
                elif self._closing:
                    return
                else:
                    self._changed.clear()
                    await self._changed.wait()
        except (EOFError, OSError, TimeoutError):
            self._closing = True
            self._abort()
        finally:
            if self._history is not None:
                self._history[1].cancel()


_ROW_OPERATIONS = {"list_conversations", "list_workspaces", "read_conversation", "find_messages",
                   "list_pending_approvals"}
_DESKTOP_OPERATIONS = {"configure_connection", "start_thread", "start_turn", "select_model",
                      "list_pending_approvals"}
_OPERATIONS = _ROW_OPERATIONS | _DESKTOP_OPERATIONS | {
    "submit_turn", "turn_status", "cancel_turn", "resolve_tool_approval", "queue_turn_input",
    "save_workspace", "delete_workspace", "move_conversation", "save_message", "update_conversation",
    "set_favorite", "delete_message", "delete_conversation", "fork_conversation",
}


def _dispatch(backend: Backend, operation: str, params: dict[str, Any]):
    if operation == "configure_connection" and "http_client" in params:
        raise ValueError("http_client is available through the in-process API")
    if operation in {"submit_turn", "start_turn", "queue_turn_input", "save_message"} and "message" in params:
        if "display" in params:
            raise ValueError("provide one message display")
        params["display"] = params.pop("message")
    if operation == "start_thread" and "tool_policy" in params:
        from .tool_policy import ToolPolicy

        params["tool_policy"] = ToolPolicy.from_data(params["tool_policy"])
    if operation == "move_conversation":
        params.setdefault("workspace_id", None)
    if operation == "update_conversation":
        params.setdefault("reasoning_level", None)
    if operation == "find_messages":
        params.setdefault("query", None)
    return getattr(backend, operation)(**params)


class WorkerConnection:
    def __init__(self, backend: Backend, output: Output, *, desktop: bool = False) -> None:
        self._backend = backend
        self._output = output
        self._desktop = desktop
        self._history: asyncio.Task[None] | None = None
        self._row_requests: deque[tuple[str, str, dict[str, Any]]] = deque()
        self._commands: set[asyncio.Task[None]] = set()
        self._ids: set[str] = set()

    async def run(self, read: Callable[[], Awaitable[dict[str, Any] | None]]) -> None:
        try:
            while (command := await read()) is not None:
                request_id = command.pop("id", None)
                operation = command.pop("operation", None)
                if not isinstance(request_id, str) or not 0 < len(request_id) <= 256 or request_id in self._ids:
                    raise ValueError("expected a distinct request ID")
                if not isinstance(operation, str) or operation not in _OPERATIONS or (
                    not self._desktop and operation in _DESKTOP_OPERATIONS
                ):
                    self._output.send(frame({"reply_to": request_id, "error": "unknown backend operation"}))
                    continue
                if operation in _ROW_OPERATIONS:
                    if len(self._row_requests) >= 8:
                        self._output.send(frame({"reply_to": request_id, "error": "too many pending row operations",
                                                 "code": "row_request_busy"}))
                        continue
                    self._ids.add(request_id)
                    self._row_requests.append((request_id, operation, command))
                    if self._history is None or self._history.done():
                        self._history = asyncio.create_task(self._stream_rows())
                elif operation in {"queue_turn_input", "delete_conversation"}:
                    if len(self._commands) >= 8:
                        self._output.send(frame({"reply_to": request_id, "error": "too many pending operations"}))
                        continue
                    self._ids.add(request_id)
                    task = asyncio.create_task(self._command(request_id, operation, command))
                    self._commands.add(task)
                    task.add_done_callback(self._commands.discard)
                else:
                    await self._command(request_id, operation, command)
        finally:
            pending = [*self._commands]
            if self._history is not None:
                pending.append(self._history)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _stream_rows(self) -> None:
        while self._row_requests:
            await self._stream(*self._row_requests.popleft())

    def _error(self, request_id: str, error: Exception) -> None:
        detail = f"对话数据库错误：{error}" if isinstance(error, sqlite3.Error) else str(error)
        reply = {"reply_to": request_id, "error": detail}
        if (code := getattr(error, "code", None)) is not None:
            reply["code"] = code
        self._output.send(frame(reply))

    async def _command(self, request_id: str, operation: str, params: dict[str, Any]) -> None:
        try:
            result = _dispatch(self._backend, operation, params)
            if operation in {"queue_turn_input", "delete_conversation"}:
                result = await result
            if operation == "queue_turn_input":
                result = {"queued": result}
            if operation in {"submit_turn", "start_turn"}:
                await asyncio.sleep(0)
            if result is not None and operation != "cancel_turn":
                self._output.send(frame({"reply_to": request_id, "rows": [result]}))
            self._output.send(frame({"reply_to": request_id}))
        except (TypeError, ValueError, KeyError, OSError, sqlite3.Error) as error:
            self._error(request_id, error)
        finally:
            self._ids.discard(request_id)

    async def _stream(self, request_id: str, operation: str, params: dict[str, Any]) -> None:
        try:
            rows = _dispatch(self._backend, operation, params)
            with closing(rows):
                async with asyncio.timeout(HISTORY_TIMEOUT):
                    await self._send_rows(request_id, rows)
            self._output.send(frame({"reply_to": request_id}))
        except TimeoutError:
            self._output.abort()
        except (TypeError, ValueError, KeyError, sqlite3.Error) as error:
            self._error(request_id, error)
        except EOFError:
            return
        except OSError as error:
            self._error(request_id, error)
        except Exception:
            _LOG.exception("failed to stream backend rows")
            self._output.send(frame({"reply_to": request_id, "error": "could not stream rows", "code": "internal"}))
        finally:
            self._ids.discard(request_id)

    async def _send_rows(self, request_id: str, rows: Iterator[dict[str, Any]]) -> None:
        prefix = b'{"reply_to":' + json.dumps(request_id, ensure_ascii=True).encode("ascii") + b',"rows":['
        remaining = capacity = HISTORY_BATCH_BYTES - len(prefix) - 2
        batch: list[bytes] = []
        for row in rows:
            item = encode(row)
            if batch and (len(item) >= remaining or len(batch) == 64):
                await self._output.send_history(frame_payload(prefix + b",".join(batch) + b"]}"))
                batch.clear()
                remaining = capacity
            batch.append(item)
            remaining -= len(item) + 1
        if batch:
            await self._output.send_history(frame_payload(prefix + b",".join(batch) + b"]}"))
