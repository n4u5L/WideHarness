"""Local process transport and bounded Unified Exec output collection."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .unified_exec import PreparedExecCommand


UNIFIED_EXEC_OUTPUT_MAX_BYTES = 1024 * 1024
_POST_EXIT_CLOSE_WAIT = 0.05
_EARLY_EXIT_GRACE_PERIOD = 0.15


class LocalExecProcess(Protocol):
    def read_output(self) -> AsyncIterator[bytes]:
        """Yield combined stdout and stderr until both close. One consumer."""
        ...

    async def wait(self) -> int | None:
        """Wait for exit independently of output closure."""
        ...

    async def write(self, data: bytes, /) -> None: ...

    async def interrupt(self) -> None: ...

    async def terminate(self) -> None:
        """Stop and reap the process, resolve wait(), and close I/O; safe after exit."""
        ...


@runtime_checkable
class LocalExecBackend(Protocol):
    async def start_process(self, prepared: PreparedExecCommand, /) -> LocalExecProcess:
        """Start in the selected environment; clean up if cancelled before handoff."""
        ...


@runtime_checkable
class SplitOutputProcess(Protocol):
    def read_stderr(self) -> AsyncIterator[bytes]: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class CapturedStream:
    text: str
    omitted_bytes: int
    total_bytes: int


class HeadTailBuffer:
    """Keep a stable prefix and the newest suffix under a byte budget."""

    def __init__(self, max_bytes: int = UNIFIED_EXEC_OUTPUT_MAX_BYTES) -> None:
        if max_bytes < 0:
            raise ValueError("max_bytes must not be negative")
        self._head_budget = max_bytes // 2
        self._tail_budget = max_bytes - self._head_budget
        self._head = bytearray()
        self._tail = bytearray()
        self._total_bytes = 0

    def push_chunk(self, chunk: bytes) -> None:
        view = memoryview(chunk)
        self._total_bytes += len(view)
        head_bytes = min(len(view), self._head_budget - len(self._head))
        self._head.extend(view[:head_bytes])
        tail = view[head_bytes:]
        if len(tail) >= self._tail_budget:
            self._tail[:] = tail[len(tail) - self._tail_budget:]
        elif tail:
            excess = len(self._tail) + len(tail) - self._tail_budget
            if excess > 0:
                del self._tail[:excess]
            self._tail.extend(tail)

    def capture(self) -> CapturedStream:
        omitted_bytes = self._total_bytes - len(self._head) - len(self._tail)
        marker = f"\n... {omitted_bytes} bytes omitted ...\n".encode() if omitted_bytes else b""
        return CapturedStream(
            text=b"".join((self._head, marker, self._tail)).decode(errors="replace"),
            omitted_bytes=omitted_bytes,
            total_bytes=self._total_bytes,
        )


class UnifiedExecProcess:
    """One local transport; all state transitions run on the owning event loop."""

    def __init__(self, handle: LocalExecProcess, *, split_stderr: bool = False) -> None:
        self.handle = handle
        self.interaction_lock = asyncio.Lock()
        self._pending = HeadTailBuffer()
        self._stderr = HeadTailBuffer() if split_stderr else None
        self._changed = asyncio.Event()
        self._exited = asyncio.Event()
        self._open_streams = 2 if split_stderr else 1
        self._close_task: asyncio.Task[None] | None = None
        self.exit_code: int | None = None
        self.failure_message: str | None = None
        self._output_tasks = [asyncio.create_task(self._read_output(handle.read_output()))]
        if split_stderr:
            assert isinstance(handle, SplitOutputProcess)
            self._output_tasks.append(asyncio.create_task(self._read_output(handle.read_stderr(), stderr=True)))
        self._exit_task = asyncio.create_task(self._wait_for_exit())

    @property
    def has_exited(self) -> bool:
        return self._exited.is_set()

    async def _read_output(self, stream: AsyncIterator[bytes], *, stderr: bool = False) -> None:
        try:
            async for chunk in stream:
                buffer = self._stderr if stderr else self._pending
                assert buffer is not None
                buffer.push_chunk(chunk)
                self._changed.set()
        except Exception as error:
            self._fail(error)
        finally:
            self._open_streams -= 1
            self._changed.set()

    async def _wait_for_exit(self) -> None:
        try:
            self.exit_code = await self.handle.wait()
        except Exception as error:
            self._fail(error)
        finally:
            self._exited.set()
            self._changed.set()

    def _fail(self, error: Exception) -> None:
        if self.failure_message is None:
            self.failure_message = str(error) or type(error).__name__
        self._changed.set()

    async def wait_for_early_exit(self) -> None:
        try:
            async with asyncio.timeout(_EARLY_EXIT_GRACE_PERIOD):
                await self._exited.wait()
        except TimeoutError:
            pass

    async def collect_output_until_deadline(self, deadline: float) -> CapturedStream:
        """Drain pending output once, with bounded waiting after local exit."""
        loop = asyncio.get_running_loop()
        while self.failure_message is None:
            if self.has_exited:
                if self._open_streams == 0:
                    break
                deadline = min(deadline, loop.time() + _POST_EXIT_CLOSE_WAIT)
            if loop.time() >= deadline:
                break
            # No producer can run between checking the state and clearing this event.
            self._changed.clear()
            try:
                async with asyncio.timeout_at(deadline):
                    await self._changed.wait()
            except TimeoutError:
                break

        captured = self._pending.capture()
        self._pending = HeadTailBuffer()
        return captured

    def take_stderr(self) -> CapturedStream | None:
        if self._stderr is None:
            return None
        captured = self._stderr.capture()
        self._stderr = HeadTailBuffer()
        return captured

    async def aclose(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        try:
            await self.handle.terminate()
            await self._exit_task
        finally:
            for task in self._output_tasks:
                task.cancel()
            self._exit_task.cancel()
            await asyncio.gather(*self._output_tasks, self._exit_task, return_exceptions=True)


class UnifiedExecError(RuntimeError):
    """A process lifecycle failure before tool-result conversion."""


class ProcessNotStarted(UnifiedExecError):
    """The executor confirmed that the target process never started."""
