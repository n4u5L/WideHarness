"""Per-thread Unified Exec process store and resumable collection."""

from __future__ import annotations

import asyncio
import random
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from .exec_process import CapturedStream, LocalExecBackend, SplitOutputProcess, UnifiedExecError, UnifiedExecProcess

if TYPE_CHECKING:
    from .environment_selection import TurnEnvironment
    from .unified_exec import PreparedExecCommand


MIN_YIELD_TIME_MS = 250
MIN_EMPTY_YIELD_TIME_MS = 5_000
MAX_YIELD_TIME_MS = 30_000
DEFAULT_MAX_BACKGROUND_TERMINAL_TIMEOUT_MS = 300_000
MAX_UNIFIED_EXEC_PROCESSES = 64
_PROTECTED_RECENT_PROCESSES = 8
_INTERRUPT = "\x03"


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalSession:
    process_id: int
    call_id: str
    turn_environment: TurnEnvironment
    _process: UnifiedExecProcess = field(repr=False)

    @property
    def environment_id(self) -> str:
        return self.turn_environment.selection.environment_id


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteStdinRequest:
    terminal: TerminalSession
    input: str = field(default="", repr=False)
    yield_time_ms: int = 250
    max_output_tokens: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.input, str):
            raise TypeError("input must be a string")
        for name in ("yield_time_ms", "max_output_tokens"):
            value = getattr(self, name)
            if value is None and name == "max_output_tokens":
                continue
            if type(value) is not int:
                raise TypeError(f"{name} must be an integer")
            if not 0 <= value < 2**64:
                raise ValueError(f"{name} must be an unsigned 64-bit integer")


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecCommandToolOutput:
    event_call_id: str
    chunk_id: str
    wall_time_seconds: float
    raw_output: CapturedStream = field(repr=False)
    max_output_tokens: int | None
    process_id: int | None
    exit_code: int | None
    hook_command: str = field(repr=False)
    tool_cwd: PurePosixPath
    timed_out: bool = False
    stderr: CapturedStream | None = field(default=None, repr=False)

    @property
    def original_token_count(self) -> int:
        return (self.raw_output.total_bytes + 3) // 4


class ExecCommandCleanupError(UnifiedExecError):
    """The command timed out and its output is known, but cleanup failed."""

    def __init__(self, message: str, output: ExecCommandToolOutput) -> None:
        super().__init__(message)
        self.output = output


@dataclass(slots=True)
class _ProcessEntry:
    terminal: TerminalSession
    prepared: PreparedExecCommand
    last_used: float
    turn_token: asyncio.Event | None


@dataclass(frozen=True, slots=True, kw_only=True)
class ShellCommandResult:
    stdout: str = field(repr=False)
    stderr: str = field(repr=False)
    exit_code: int | None
    timed_out: bool = False


@dataclass(frozen=True, slots=True)
class ShellBatchOutput:
    commands: tuple[ShellCommandResult, ...]
    not_started: int = 0
    error: str | None = None


class UnifiedExecProcessManager:
    """Own the processes of one conversation thread on its backend event loop."""

    def __init__(
        self, max_write_stdin_yield_time_ms: int = DEFAULT_MAX_BACKGROUND_TERMINAL_TIMEOUT_MS,
        *, allocate_terminal_id: Callable[[], int] | None = None,
    ) -> None:
        self._processes: dict[int, _ProcessEntry] = {}
        self._starting: dict[int, tuple[asyncio.Task[ExecCommandToolOutput], asyncio.Event | None]] = {}
        self._executing: dict[int, tuple[UnifiedExecProcess, asyncio.Event | None]] = {}
        self._allocate_terminal_id = allocate_terminal_id
        self._max_write_stdin_yield_time_ms = max(
            MIN_EMPTY_YIELD_TIME_MS, max_write_stdin_yield_time_ms
        )

    async def exec_command(
        self, prepared: PreparedExecCommand, *, call_id: str,
        turn_token: asyncio.Event | None = None, check_admission: Callable[[], None] | None = None,
    ) -> ExecCommandToolOutput:
        if prepared.completion_timeout_ms is not None:
            raise ValueError("one-shot commands require exec_command_to_completion")
        return await self._run_command(prepared, call_id, turn_token, check_admission)

    async def exec_command_to_completion(
        self, prepared: PreparedExecCommand, *, call_id: str,
        turn_token: asyncio.Event | None = None, check_admission: Callable[[], None] | None = None,
    ) -> ExecCommandToolOutput:
        if prepared.completion_timeout_ms is None:
            raise ValueError("one-shot commands require a completion timeout")
        return await self._run_command(prepared, call_id, turn_token, check_admission)

    async def _run_command(
        self, prepared: PreparedExecCommand, call_id: str,
        turn_token: asyncio.Event | None, check_admission: Callable[[], None] | None,
    ) -> ExecCommandToolOutput:
        process_id = (
            self._allocate_terminal_id()
            if prepared.completion_timeout_ms is None and self._allocate_terminal_id is not None
            else self._allocate_process_id()
        )
        task = asyncio.create_task(self._exec_command_inner(
            prepared, process_id, call_id, turn_token, check_admission,
        ))
        self._starting[process_id] = task, turn_token
        try:
            return await task
        except asyncio.CancelledError:
            # The caller may be cancelled after publication but before receiving the ID.
            if (entry := self._processes.get(process_id)) is not None:
                await self._release_process(entry)
            raise
        finally:
            self._starting.pop(process_id)

    def _allocate_process_id(self) -> int:
        while True:
            process_id = random.randrange(1_000, 100_000)
            if process_id not in self._starting and process_id not in self._processes:
                return process_id

    async def _exec_command_inner(
        self, prepared: PreparedExecCommand, process_id: int, call_id: str,
        turn_token: asyncio.Event | None, check_admission: Callable[[], None] | None,
    ) -> ExecCommandToolOutput:
        loop = asyncio.get_running_loop()
        start = loop.time()
        if check_admission is not None:
            check_admission()
        process = await self.open_session_with_prepared_exec_env(prepared)
        self._executing[process_id] = process, turn_token
        retained = False
        timed_out = False
        cleanup_error = None
        try:
            if turn_token is not None and turn_token.is_set():
                await _close_process(process)
            completion_timeout = prepared.completion_timeout_ms
            if completion_timeout is None:
                await process.wait_for_early_exit()
                start = loop.time()
            _check_process_failure(process)
            if completion_timeout is None and not process.has_exited:
                if (pruned := self._prune_processes_if_needed()) is not None:
                    await _close_process(pruned.terminal._process)
            wait_ms = (
                _clamp_yield_time(prepared.yield_time_ms)
                if completion_timeout is None
                else completion_timeout
            )
            raw_output = await process.collect_output_until_deadline(start + wait_ms / 1000)
            stderr = process.take_stderr()
            _check_process_failure(process)

            terminal = TerminalSession(
                process_id=process_id,
                call_id=call_id,
                turn_environment=prepared.turn_environment,
                _process=process,
            )
            if completion_timeout is None and not process.has_exited:
                self._processes[process_id] = _ProcessEntry(terminal, prepared, start, turn_token)
                retained = True

            timed_out = completion_timeout is not None and not process.has_exited
            exit_code = None if timed_out else process.exit_code
        finally:
            try:
                if not retained:
                    await _close_process(process)
            except UnifiedExecError as error:
                if not timed_out:
                    raise
                cleanup_error = error
            finally:
                del self._executing[process_id]

        output = _output(
            terminal,
            prepared,
            raw_output,
            start,
            max_output_tokens=prepared.max_output_tokens,
            process_id=process_id if retained else None,
            exit_code=exit_code,
            timed_out=timed_out,
            stderr=stderr,
        )
        if cleanup_error is not None:
            raise ExecCommandCleanupError(str(cleanup_error), output) from cleanup_error
        return output

    async def open_session_with_prepared_exec_env(
        self, prepared: PreparedExecCommand
    ) -> UnifiedExecProcess:
        environment = prepared.turn_environment.environment
        if environment.is_remote() or not isinstance(environment, LocalExecBackend):
            raise UnifiedExecError("the selected environment has no local process backend")
        try:
            handle = await environment.start_process(prepared)
            if prepared.split_stderr and not isinstance(handle, SplitOutputProcess):
                await handle.terminate()
                raise UnifiedExecError("the selected environment cannot separate stdout and stderr")
            return UnifiedExecProcess(handle, split_stderr=prepared.split_stderr)
        except OSError as error:
            raise UnifiedExecError(f"Failed to create unified exec process: {error}") from error

    def resolve_terminal(self, process_id: int) -> TerminalSession:
        entry = self._processes.get(process_id)
        if entry is None:
            raise UnifiedExecError(f"Unknown process id {process_id}")
        return entry.terminal

    def validate_stdin(self, request: WriteStdinRequest) -> None:
        entry = self._processes.get(request.terminal.process_id)
        if entry is None or entry.terminal is not request.terminal:
            raise UnifiedExecError(f"Unknown process id {request.terminal.process_id}")
        if request.input and not entry.prepared.tty and request.input != _INTERRUPT:
            raise UnifiedExecError(
                "stdin is closed for this session; rerun exec_command with tty=true to keep stdin open"
            )

    async def write_stdin(
        self, request: WriteStdinRequest, *, turn_token: asyncio.Event | None = None,
        check_admission: Callable[[], None] | None = None,
    ) -> ExecCommandToolOutput:
        terminal = request.terminal
        process = terminal._process
        async with process.interaction_lock:
            # A queued request must still refer to the same retained process.
            entry = self._processes.get(terminal.process_id)
            if entry is None or entry.terminal is not terminal:
                raise UnifiedExecError(f"Unknown process id {terminal.process_id}")
            loop = asyncio.get_running_loop()
            entry.last_used = loop.time()

            if process.failure_message is not None:
                await self._release_process(entry)
                _check_process_failure(process)
            if request.input:
                if check_admission is not None:
                    check_admission()
                if turn_token is not None:
                    entry.turn_token = turn_token
                await self._send_input(request, entry)

            if request.input:
                yield_time_ms = _clamp_yield_time(request.yield_time_ms)
            else:
                yield_time_ms = min(
                    self._max_write_stdin_yield_time_ms,
                    max(MIN_EMPTY_YIELD_TIME_MS, request.yield_time_ms),
                )
            start = loop.time()
            raw_output = await process.collect_output_until_deadline(start + yield_time_ms / 1000)
            if (
                process.has_exited
                or process.failure_message is not None
                or self._processes.get(terminal.process_id) is not entry
            ):
                await self._release_process(entry)
                _check_process_failure(process)
                process_id = None
            else:
                process_id = terminal.process_id

            return _output(
                terminal,
                entry.prepared,
                raw_output,
                start,
                max_output_tokens=request.max_output_tokens,
                process_id=process_id,
                exit_code=process.exit_code,
            )

    async def _send_input(self, request: WriteStdinRequest, entry: _ProcessEntry) -> None:
        process = entry.terminal._process
        if not entry.prepared.tty and request.input != _INTERRUPT:
            raise UnifiedExecError(
                "stdin is closed for this session; rerun exec_command with tty=true to keep stdin open"
            )
        try:
            if entry.prepared.tty:
                await process.handle.write(request.input.encode())
                await asyncio.sleep(0.1)
            else:
                await process.handle.interrupt()
        except OSError as error:
            if not entry.prepared.tty or not process.has_exited:
                raise UnifiedExecError(f"failed to write to stdin: {error}") from error

    async def _release_process(self, entry: _ProcessEntry) -> None:
        process_id = entry.terminal.process_id
        if self._processes.get(process_id) is entry:
            del self._processes[process_id]
        await _close_process(entry.terminal._process)

    def _prune_processes_if_needed(self) -> _ProcessEntry | None:
        if len(self._processes) < MAX_UNIFIED_EXEC_PROCESSES:
            return None
        lru = sorted(self._processes.values(), key=lambda entry: entry.last_used)
        locked_exited = False
        while len(lru) > _PROTECTED_RECENT_PROCESSES:
            unprotected = lru[:-_PROTECTED_RECENT_PROCESSES]
            entry = next(
                (item for item in unprotected if item.terminal._process.has_exited),
                unprotected[0],
            )
            process = entry.terminal._process
            if locked_exited and not process.has_exited:
                return None
            if not process.interaction_lock.locked():
                return self._processes.pop(entry.terminal.process_id)
            locked_exited |= process.has_exited
            lru.remove(entry)
        return None

    async def terminate_process(self, process_id: int) -> bool:
        entry = self._processes.get(process_id)
        if entry is None:
            return False
        await self._release_process(entry)
        return True

    def has_unfinished_actions(self, turn_token: asyncio.Event) -> bool:
        """Check command calls that have yet to return a tool result."""
        return any(token is turn_token for _, token in self._starting.values())

    def has_live_actions(self, turn_token: asyncio.Event) -> bool:
        return self.has_unfinished_actions(turn_token) or any(
            entry.turn_token is turn_token for entry in self._processes.values()
        )

    async def terminate_turn_processes(self, turn_token: asyncio.Event) -> None:
        entries = tuple(entry for entry in self._processes.values() if entry.turn_token is turn_token)
        retained = {entry.terminal._process for entry in entries}
        executing = tuple(
            process for process, token in self._executing.values()
            if token is turn_token and process not in retained
        )
        results = await asyncio.gather(
            *(self._release_process(entry) for entry in entries),
            *(_close_process(process) for process in executing),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def terminate_all_processes(self) -> None:
        starting = tuple(task for task, _ in self._starting.values())
        entries = tuple(self._processes.values())
        self._processes.clear()
        for task in starting:
            if not task.done():
                task.cancel()
        results = await asyncio.gather(
            *(self._release_process(entry) for entry in entries),
            asyncio.gather(*starting, return_exceptions=True),
            return_exceptions=True,
        )
        for result in results[:-1]:
            if isinstance(result, BaseException):
                raise result


def _clamp_yield_time(yield_time_ms: int) -> int:
    return min(MAX_YIELD_TIME_MS, max(MIN_YIELD_TIME_MS, yield_time_ms))


def _check_process_failure(process: UnifiedExecProcess) -> None:
    if process.failure_message is not None:
        raise UnifiedExecError(f"Unified exec process failed: {process.failure_message}")


async def _close_process(process: UnifiedExecProcess) -> None:
    try:
        await process.aclose()
    except OSError as error:
        raise UnifiedExecError(f"Failed to close unified exec process: {error}") from error


def _output(
    terminal: TerminalSession,
    prepared: PreparedExecCommand,
    raw_output: CapturedStream,
    start: float,
    *,
    max_output_tokens: int | None,
    process_id: int | None,
    exit_code: int | None,
    timed_out: bool = False,
    stderr: CapturedStream | None = None,
) -> ExecCommandToolOutput:
    return ExecCommandToolOutput(
        event_call_id=terminal.call_id,
        chunk_id=secrets.token_hex(3),
        wall_time_seconds=asyncio.get_running_loop().time() - start,
        raw_output=raw_output,
        max_output_tokens=max_output_tokens,
        process_id=process_id,
        exit_code=exit_code,
        hook_command=prepared.hook_command,
        tool_cwd=prepared.cwd,
        timed_out=timed_out,
        stderr=stderr,
    )
