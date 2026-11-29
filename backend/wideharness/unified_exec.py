"""Prepare and execute local shell tool calls."""

from __future__ import annotations

import asyncio
import json
import math
import posixpath
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from enum import Enum
from pathlib import PurePosixPath
from typing import Any, Never

from .environment_selection import EnvironmentUnavailableError, TurnEnvironment
from .exec_process import UnifiedExecError
from .process_manager import ExecCommandToolOutput, ShellBatchOutput, ShellCommandResult, WriteStdinRequest
from .shell import LocalShellEnvironment, ShellInvocation
from .tool_context import FunctionToolPayload, RespondToModel, ShellBatchPayload, ToolInvocation
from .tool_name import ToolName
from .tool_policy import ToolPolicy
from .tool_registry import ToolSpecification


DEFAULT_EXEC_YIELD_TIME_MS = 10_000
DEFAULT_EXEC_COMMAND_TIMEOUT_MS = 10_000
EXEC_COMMAND = ToolName(name="exec_command")

_COMMAND_OUTPUT_SCHEMA = json.dumps({
    "type": "object",
    "properties": {
        "output": {"type": "string", "description": "Captured terminal output, possibly truncated"},
        "chunk_id": {"type": "string"},
        "wall_time_seconds": {"type": "number"},
        "original_token_count": {"type": "integer"},
        "session_id": {"type": "integer", "description": "Live process ID to pass to write_stdin"},
        "exit_code": {"type": "integer", "description": "Exit status when the process has finished"},
        "timed_out": {"type": "boolean"},
        "commands": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "stdout": {"type": "string"}, "stderr": {"type": "string"},
                "exit_code": {"type": "integer"}, "timed_out": {"type": "boolean"},
            },
            "required": ["stdout", "stderr", "exit_code", "timed_out"], "additionalProperties": False,
        }},
        "error": {"type": "string"},
        "kind": {"type": "string", "description": "Tool failure classification"},
    },
    "additionalProperties": False,
})


def _function_parameters(
    properties: dict[str, dict[str, str | int]], required: tuple[str, ...],
) -> str:
    return json.dumps({"type": "object", "properties": properties, "required": required})


class ExecCommandLifetime(Enum):
    INTERACTIVE = "interactive"
    ONE_SHOT = "one_shot"


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecCommandHandlerOptions:
    allow_tty: bool
    exec_permission_approvals_enabled: bool
    include_environment_id: bool
    allow_shell_batch: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecCommandArgs:
    """Decoded tool arguments; the caller has already selected the environment."""

    cmd: str
    workdir: str | None = None
    shell: str | None = None
    login: bool | None = None
    tty: bool = False
    yield_time_ms: int = DEFAULT_EXEC_YIELD_TIME_MS
    timeout_ms: int | None = None
    max_output_tokens: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.cmd, str):
            raise TypeError("cmd must be a string")
        for name in ("workdir", "shell"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be a string or None")
        if self.login is not None and not isinstance(self.login, bool):
            raise TypeError("login must be a boolean or None")
        if not isinstance(self.tty, bool):
            raise TypeError("tty must be a boolean")
        for name in ("yield_time_ms", "timeout_ms", "max_output_tokens"):
            value = getattr(self, name)
            if value is None and name != "yield_time_ms":
                continue
            if type(value) is not int:
                raise TypeError(f"{name} must be an integer")
            if not 0 <= value < 2**64:
                raise ValueError(f"{name} must be an unsigned 64-bit integer")


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedCommand:
    command: tuple[str, str, str]
    shell: ShellInvocation


def get_command(
    args: ExecCommandArgs, environment: LocalShellEnvironment, allow_login_shell: bool
) -> ResolvedCommand:
    if args.login is True and not allow_login_shell:
        raise RespondToModel("login shell is disabled by config; omit `login` or set it to false.")
    use_login_shell = allow_login_shell if args.login is None else args.login

    if "\0" in args.cmd or (args.shell is not None and "\0" in args.shell):
        raise RespondToModel("cmd and shell must not contain null characters")
    try:
        shell = (
            environment.default_user_shell()
            if args.shell is None
            else environment.get_shell_by_model_provided_path(args.shell)
        )
    except OSError as error:
        raise RespondToModel(str(error)) from error

    return ResolvedCommand(
        command=shell.derive_exec_args(args.cmd, use_login_shell),
        shell=ShellInvocation(shell=shell, use_login_shell=use_login_shell),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedExecCommand:
    turn_environment: TurnEnvironment
    resolved: ResolvedCommand
    hook_command: str
    cwd: PurePosixPath
    tty: bool
    yield_time_ms: int
    max_output_tokens: int | None
    completion_timeout_ms: int | None
    split_stderr: bool = False

    @property
    def program(self) -> str:
        return self.resolved.command[0]

    @property
    def argv(self) -> tuple[str, str, str]:
        """The full argument vector, including argv[0]."""
        return self.resolved.command


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedExecCommand:
    turn_environment: TurnEnvironment
    args: ExecCommandArgs
    cwd: PurePosixPath

    @classmethod
    def parse(
        cls, args: ExecCommandArgs, turn_environment: TurnEnvironment, *, allow_tty: bool
    ) -> ParsedExecCommand:
        cwd = resolve_workdir(args.workdir, turn_environment)
        if args.tty and not allow_tty:
            raise RespondToModel("TTY execution is disabled by config; omit `tty` or set it to false.")
        return cls(turn_environment=turn_environment, args=args, cwd=cwd)

    def prepare(self, lifetime: ExecCommandLifetime) -> PreparedExecCommand:
        environment = self.turn_environment.environment
        if environment.is_remote() or not isinstance(environment, LocalShellEnvironment):
            raise RespondToModel("the selected environment does not support local shell execution")

        args = self.args
        resolved = get_command(args, environment, self.turn_environment.config.allow_login_shell)
        if lifetime is ExecCommandLifetime.ONE_SHOT:
            tty = False
            completion_timeout_ms = (
                DEFAULT_EXEC_COMMAND_TIMEOUT_MS if args.timeout_ms is None else args.timeout_ms
            )
        else:
            tty = args.tty
            completion_timeout_ms = None

        return PreparedExecCommand(
            turn_environment=self.turn_environment,
            resolved=resolved,
            hook_command=args.cmd,
            cwd=self.cwd,
            tty=tty,
            yield_time_ms=args.yield_time_ms,
            max_output_tokens=args.max_output_tokens,
            completion_timeout_ms=completion_timeout_ms,
        )


def resolve_workdir(workdir: str | None, turn_environment: TurnEnvironment) -> PurePosixPath:
    base = turn_environment.selection.cwd
    if "\0" in (workdir or "") or "\0" in str(base):
        raise RespondToModel("workdir must not contain null characters")
    if not workdir:
        return base
    # Match PathUri's lexical POSIX join without consulting the local filesystem.
    return PurePosixPath(posixpath.normpath("/" + str(base / workdir).lstrip("/")))


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecCommandHandler:
    options: ExecCommandHandlerOptions
    lifetime: ExecCommandLifetime

    @classmethod
    def new(cls, options: ExecCommandHandlerOptions) -> ExecCommandHandler:
        return cls(options=options, lifetime=ExecCommandLifetime.INTERACTIVE)

    @classmethod
    def one_shot(cls, options: ExecCommandHandlerOptions) -> ExecCommandHandler:
        return cls(options=options, lifetime=ExecCommandLifetime.ONE_SHOT)

    def tool_name(self) -> ToolName:
        return EXEC_COMMAND

    def model_specification(self) -> ToolSpecification:
        properties = {
            "cmd": {"type": "string", "description": "Shell command to run."},
            "workdir": {"type": "string", "description": "Working directory for the command."},
            "shell": {"type": "string", "description": "Shell executable to use."},
            "login": {"type": "boolean", "description": "Whether to use login-shell semantics."},
            "max_output_tokens": {"type": "integer", "minimum": 0},
        }
        if self.options.include_environment_id:
            properties["environment_id"] = {
                "type": "string", "description": "Execution environment ID. Defaults to the primary environment.",
            }
        if self.lifetime is ExecCommandLifetime.INTERACTIVE:
            description = "Run a shell command. A running command returns a session ID for write_stdin."
            properties["yield_time_ms"] = {
                "type": "integer", "minimum": 0, "description": "Time to wait before yielding output.",
            }
            if self.options.allow_tty:
                properties["tty"] = {"type": "boolean", "description": "Allocate an interactive terminal."}
        else:
            description = "Run a shell command to completion or timeout and return its output and exit code."
            properties["timeout_ms"] = {
                "type": "integer", "minimum": 0, "description": "Maximum time to wait for completion.",
            }
        return ToolSpecification(
            name=self.tool_name(), description=description, parameters=_function_parameters(properties, ("cmd",)),
            strict_parameters=True,
            output_schema=_COMMAND_OUTPUT_SCHEMA,
            accepts_shell_batch=self.options.allow_shell_batch,
        )

    def supports_parallel_tool_calls(self) -> bool:
        return True

    def parse_command(
        self, args: ExecCommandArgs, turn_environment: TurnEnvironment
    ) -> ParsedExecCommand:
        return ParsedExecCommand.parse(args, turn_environment, allow_tty=self.options.allow_tty)

    async def handle(self, invocation: ToolInvocation) -> ExecCommandToolOutput | ShellBatchOutput:
        policy = invocation.session.tool_policy
        _check_local_exec_policy(policy, self.tool_name())
        if isinstance(invocation.payload, ShellBatchPayload):
            return await self._run_shell_batch(invocation, invocation.payload.action)
        if policy.require_unified_exec and self.lifetime is ExecCommandLifetime.ONE_SHOT:
            raise RespondToModel("one-shot exec_command is disabled by the thread policy")
        values = _function_arguments(invocation)
        _reject_permission_overrides(values)

        environment_id = values.get("environment_id")
        if environment_id is not None and not isinstance(environment_id, str):
            raise RespondToModel("environment_id must be a string or null")
        turn_environment = _resolve_environment(invocation, environment_id)

        try:
            args = ExecCommandArgs(
                **{
                    field.name: values[field.name]
                    for field in fields(ExecCommandArgs)
                    if values.get(field.name) is not None
                }
            )
            # JSON escapes can leave lone surrogates in Python strings.
            for value in (args.cmd, args.workdir, args.shell):
                if value is not None:
                    value.encode()
        except (TypeError, ValueError) as error:
            raise RespondToModel(f"invalid exec_command arguments: {error}") from error

        prepared = self.parse_command(args, turn_environment).prepare(self.lifetime)
        manager = invocation.session.unified_exec_manager
        try:
            with _cancel_on_request(invocation.cancellation_token):
                if prepared.completion_timeout_ms is not None:
                    return await manager.exec_command_to_completion(
                        prepared, call_id=invocation.call_id
                    )
                return await manager.exec_command(prepared, call_id=invocation.call_id)
        except UnifiedExecError as error:
            raise RespondToModel(f"exec_command failed: {error}") from error

    async def _run_shell_batch(self, invocation: ToolInvocation, action: object) -> ShellBatchOutput:
        if not self.options.allow_shell_batch:
            raise RespondToModel("This execution environment does not support non-interactive shell batches")
        if not isinstance(action, dict):
            raise RespondToModel("Expected a shell action object")
        commands = action.get("commands")
        if not isinstance(commands, list) or not commands or any(
            not isinstance(command, str) or not command or "\0" in command for command in commands
        ):
            raise RespondToModel("Shell action requires nonempty command strings")
        for field in ("timeout_ms", "max_output_length"):
            value = action.get(field)
            if value is not None and (type(value) is not int or not 0 <= value < 2**64):
                raise RespondToModel(f"{field} must be a nonnegative integer")

        environment = _resolve_environment(invocation, None)
        loop = asyncio.get_running_loop()
        timeout_ms = action.get("timeout_ms")
        timeout_ms = DEFAULT_EXEC_COMMAND_TIMEOUT_MS if timeout_ms is None else timeout_ms
        deadline = loop.time() + timeout_ms / 1000
        results = []
        with _cancel_on_request(invocation.cancellation_token):
            for command in commands:
                remaining_ms = math.ceil((deadline - loop.time()) * 1000)
                if remaining_ms <= 0:
                    results.append(ShellCommandResult(stdout="", stderr="", exit_code=124, timed_out=True))
                    continue
                try:
                    command.encode()
                    args = ExecCommandArgs(cmd=command, timeout_ms=remaining_ms)
                    prepared = self.parse_command(args, environment).prepare(ExecCommandLifetime.ONE_SHOT)
                    result = await invocation.session.unified_exec_manager.exec_command_to_completion(
                        replace(prepared, split_stderr=True), call_id=invocation.call_id,
                    )
                except (UnicodeError, UnifiedExecError, RespondToModel) as error:
                    results.append(ShellCommandResult(stdout="", stderr=str(error), exit_code=1))
                else:
                    assert result.stderr is not None
                    results.append(ShellCommandResult(
                        stdout=result.raw_output.text, stderr=result.stderr.text,
                        exit_code=result.exit_code if result.exit_code is not None else 1,
                        timed_out=result.timed_out,
                    ))
        return ShellBatchOutput(tuple(results))


def _resolve_environment(invocation: ToolInvocation, environment_id: str | None) -> TurnEnvironment:
    try:
        return invocation.step_context.environments.resolve_tool_environment(environment_id)
    except KeyError as error:
        raise RespondToModel(error.args[0]) from error
    except EnvironmentUnavailableError as error:
        raise RespondToModel(str(error)) from error


class WriteStdinHandler:
    __slots__ = ()

    def tool_name(self) -> ToolName:
        return ToolName(name="write_stdin")

    def model_specification(self) -> ToolSpecification:
        return ToolSpecification(
            name=self.tool_name(),
            description="Write to an existing exec_command session and return its latest output.",
            parameters=_function_parameters({
                "session_id": {"type": "integer", "description": "Session ID returned by exec_command."},
                "chars": {"type": "string", "description": "Input to write. Use an empty string to poll."},
                "yield_time_ms": {"type": "integer", "minimum": 0},
                "max_output_tokens": {"type": "integer", "minimum": 0},
            }, ("session_id",)),
            strict_parameters=True,
            output_schema=_COMMAND_OUTPUT_SCHEMA,
        )

    def supports_parallel_tool_calls(self) -> bool:
        return True

    async def handle(self, invocation: ToolInvocation) -> ExecCommandToolOutput:
        _check_local_exec_policy(invocation.session.tool_policy, self.tool_name())
        values = _function_arguments(invocation)
        process_id = values.get("session_id")
        if type(process_id) is not int or not -(2**31) <= process_id < 2**31:
            raise RespondToModel("session_id must be a signed 32-bit integer")

        manager = invocation.session.unified_exec_manager
        try:
            # The live terminal stays bound to its original executor, not this step's selection.
            terminal = manager.resolve_terminal(process_id)
            try:
                request = WriteStdinRequest(
                    terminal=terminal,
                    input="" if values.get("chars") is None else values["chars"],
                    **{
                        name: values[name]
                        for name in ("yield_time_ms", "max_output_tokens")
                        if values.get(name) is not None
                    },
                )
                request.input.encode()
            except (TypeError, ValueError) as error:
                raise RespondToModel(f"invalid write_stdin arguments: {error}") from error
            with _cancel_on_request(invocation.cancellation_token):
                return await manager.write_stdin(request)
        except UnifiedExecError as error:
            raise RespondToModel(f"write_stdin failed: {error}") from error


def _check_local_exec_policy(policy: ToolPolicy, name: ToolName) -> None:
    if not policy.allows(name):
        raise RespondToModel(f"{name.name} is disabled by the thread policy")
    if policy.require_managed_sandbox:
        raise RespondToModel(
            f"{name.name} requires a managed sandbox, unavailable in local execution"
        )


def _reject_permission_overrides(values: dict[str, Any]) -> None:
    if values.get("sandbox_permissions") not in (None, "use_default") or any(
        values.get(name) is not None
        for name in ("additional_permissions", "justification", "prefix_rule")
    ):
        raise RespondToModel("local exec_command does not support permission overrides")


def _function_arguments(invocation: ToolInvocation) -> dict[str, Any]:
    payload = invocation.payload
    if not isinstance(payload, FunctionToolPayload):
        raise RespondToModel(f"{invocation.tool_name.name} handler received unsupported payload")
    try:
        values = json.loads(
            payload.arguments, object_pairs_hook=_unique_object, parse_constant=_reject_constant
        )
    except (TypeError, ValueError, RecursionError) as error:
        raise RespondToModel(f"failed to parse function arguments: {error}") from error
    if not isinstance(values, dict):
        raise RespondToModel("function arguments must be a JSON object")
    return values


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> Never:
    raise ValueError(f"invalid JSON constant {value}")


@contextmanager
def _cancel_on_request(token: asyncio.Event) -> Iterator[None]:
    if token.is_set():
        raise asyncio.CancelledError
    caller = asyncio.current_task()
    assert caller is not None
    initial_cancel_count = caller.cancelling()

    async def watch() -> None:
        await token.wait()
        # Let the manager's normal task-cancellation path clean up an unfinished launch.
        if caller.cancelling() == initial_cancel_count:
            caller.cancel()

    watcher = asyncio.create_task(watch())
    try:
        yield
    finally:
        watcher.cancel()
