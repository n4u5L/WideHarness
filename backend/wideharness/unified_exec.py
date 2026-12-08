"""Prepare and execute local shell tool calls."""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass, fields, replace
from enum import Enum
from pathlib import Path, PurePath
from typing import Any

from .environment_selection import EnvironmentUnavailableError, TurnEnvironment
from .exec_process import LocalExecBackend, ProcessNotStarted, UnifiedExecError
from .process_manager import (
    ExecCommandCleanupError, ExecCommandToolOutput, ShellBatchOutput, ShellCommandResult, WriteStdinRequest,
)
from .shell import LocalShellEnvironment, ShellInvocation
from .tool_name import ToolName
from .tool_policy import ToolPolicy
from .tool_types import (
    RespondToModel, ShellBatchPayload, ToolBinding, ToolEffectUnknown,
    ToolFailureKind, ToolInvocation, ToolSpecification, function_arguments,
)


DEFAULT_EXEC_YIELD_TIME_MS = 10_000
DEFAULT_EXEC_COMMAND_TIMEOUT_MS = 10_000
EXEC_COMMAND = ToolName(name="exec_command")
WRITE_STDIN = ToolName(name="write_stdin")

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
                "exit_code": {"type": ["integer", "null"]}, "timed_out": {"type": "boolean"},
            },
            "required": ["stdout", "stderr", "exit_code", "timed_out"], "additionalProperties": False,
        }},
        "not_started": {"type": "integer", "minimum": 0},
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
        if not isinstance(self.cmd, str) or not self.cmd.strip():
            raise TypeError("cmd must be a nonempty string")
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
    command: tuple[str, ...]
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
    except (OSError, ValueError) as error:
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
    cwd: PurePath
    tty: bool
    yield_time_ms: int
    max_output_tokens: int | None
    completion_timeout_ms: int | None
    split_stderr: bool = False

    @property
    def program(self) -> str:
        return self.resolved.command[0]

    @property
    def argv(self) -> tuple[str, ...]:
        """The full argument vector, including argv[0]."""
        return self.resolved.command


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedExecCommand:
    turn_environment: TurnEnvironment
    args: ExecCommandArgs
    cwd: PurePath

    @classmethod
    def parse(
        cls, args: ExecCommandArgs, turn_environment: TurnEnvironment, *, allow_tty: bool
    ) -> ParsedExecCommand:
        cwd = resolve_workdir(args.workdir, turn_environment)
        if not Path(cwd).is_dir():
            raise RespondToModel("workdir must be an existing directory")
        if args.tty and (not allow_tty or not getattr(turn_environment.environment, "supports_tty", False)):
            raise RespondToModel("TTY execution is disabled by config; omit `tty` or set it to false.")
        return cls(turn_environment=turn_environment, args=args, cwd=cwd)

    def prepare(self, lifetime: ExecCommandLifetime) -> PreparedExecCommand:
        environment = self.turn_environment.environment
        if environment.is_remote() or not isinstance(environment, LocalShellEnvironment):
            raise RespondToModel(
                "the selected environment does not support local shell execution",
                ToolFailureKind.RESTRICTION_UNAVAILABLE,
            )
        if not isinstance(environment, LocalExecBackend):
            raise RespondToModel("local process execution is unavailable", ToolFailureKind.RESTRICTION_UNAVAILABLE)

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


def resolve_workdir(workdir: str | None, turn_environment: TurnEnvironment) -> PurePath:
    base = turn_environment.selection.cwd
    if "\0" in (workdir or "") or "\0" in str(base):
        raise RespondToModel("workdir must not contain null characters")
    if not workdir:
        return base
    environment = turn_environment.environment
    if not isinstance(environment, LocalShellEnvironment):
        raise RespondToModel("the selected environment does not support local shell execution")
    try:
        return environment.resolve_workdir(base, workdir)
    except ValueError as error:
        raise RespondToModel(str(error)) from error


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecCommandHandler:
    options: ExecCommandHandlerOptions
    lifetime: ExecCommandLifetime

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
            "type": "integer", "minimum": 0, "description": "Run to completion with this timeout. Requires tty=false.",
        }
        return ToolSpecification(
            name=EXEC_COMMAND, description=description, parameters=_function_parameters(properties, ("cmd",)),
            strict_parameters=True,
            output_schema=_COMMAND_OUTPUT_SCHEMA,
            accepts_shell_batch=self.options.allow_shell_batch,
        )

    def parse_command(
        self, args: ExecCommandArgs, turn_environment: TurnEnvironment
    ) -> ParsedExecCommand:
        return ParsedExecCommand.parse(args, turn_environment, allow_tty=self.options.allow_tty)

    async def handle(self, invocation: ToolInvocation) -> ExecCommandToolOutput | ShellBatchOutput:
        policy = invocation.step.tool_policy
        _check_local_exec_policy(policy, EXEC_COMMAND)
        if isinstance(invocation.call.payload, ShellBatchPayload):
            return await self._run_shell_batch(invocation, invocation.call.payload.action)
        if policy.require_unified_exec and self.lifetime is ExecCommandLifetime.ONE_SHOT:
            raise RespondToModel("one-shot exec_command is disabled by the thread policy", ToolFailureKind.POLICY_DENIED)
        values = function_arguments(invocation, (
            *(field.name for field in fields(ExecCommandArgs)),
            "environment_id", "sandbox_permissions", "additional_permissions", "justification", "prefix_rule",
        ))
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

        lifetime = self.lifetime
        if args.timeout_ms is not None:
            if args.tty:
                raise RespondToModel("timeout_ms cannot be combined with tty=true")
            if policy.require_unified_exec:
                raise RespondToModel("one-shot exec_command is disabled by the thread policy", ToolFailureKind.POLICY_DENIED)
            lifetime = ExecCommandLifetime.ONE_SHOT
        prepared = self.parse_command(args, turn_environment).prepare(lifetime)
        await invocation.admit(turn_environment.selection.environment_id, str(prepared.cwd), {
            "argv": list(prepared.argv), "tty": prepared.tty,
            "timeout_ms": prepared.completion_timeout_ms, "yield_time_ms": prepared.yield_time_ms,
        })
        manager = invocation.session.unified_exec_manager
        try:
            run = manager.exec_command if prepared.completion_timeout_ms is None else manager.exec_command_to_completion
            result = await run(
                prepared, call_id=invocation.call.call_id, turn_token=invocation.cancellation_token,
                check_admission=invocation.check_admission,
            )
        except ProcessNotStarted as error:
            raise RespondToModel(str(error), ToolFailureKind.NOT_STARTED) from error
        except UnifiedExecError as error:
            raise ToolEffectUnknown(
                f"exec_command could not verify its effects: {error}",
                result=error.output if isinstance(error, ExecCommandCleanupError) else None,
            ) from error
        # A one-shot result is available only after the executor closes the process.
        return result

    async def _run_shell_batch(self, invocation: ToolInvocation, action: object) -> ShellBatchOutput:
        if not self.options.allow_shell_batch:
            raise RespondToModel(
                "This execution environment does not support non-interactive shell batches",
                ToolFailureKind.RESTRICTION_UNAVAILABLE,
            )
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
        timeout_ms = action.get("timeout_ms")
        timeout_ms = DEFAULT_EXEC_COMMAND_TIMEOUT_MS if timeout_ms is None else timeout_ms
        try:
            prepared_commands = tuple(
                self.parse_command(ExecCommandArgs(cmd=command), environment).prepare(ExecCommandLifetime.ONE_SHOT)
                for command in commands
            )
            for command in commands:
                command.encode()
        except (TypeError, ValueError) as error:
            raise RespondToModel(f"invalid shell batch: {error}") from error
        await invocation.admit(environment.selection.environment_id, str(environment.selection.cwd), {
            "commands": [list(prepared.argv) for prepared in prepared_commands],
            "timeout_ms": timeout_ms, "max_output_length": action.get("max_output_length"),
        })
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000
        results = []
        for index, prepared in enumerate(prepared_commands):
            not_started = len(prepared_commands) - index - 1
            remaining_ms = math.ceil((deadline - loop.time()) * 1000)
            if remaining_ms <= 0:
                return ShellBatchOutput(tuple(results), not_started=not_started + 1)
            try:
                result = await invocation.session.unified_exec_manager.exec_command_to_completion(
                    replace(prepared, split_stderr=True, completion_timeout_ms=remaining_ms),
                    call_id=invocation.call.call_id, turn_token=invocation.cancellation_token,
                    check_admission=invocation.check_admission,
                )
            except ProcessNotStarted as error:
                return ShellBatchOutput(tuple(results), not_started=not_started + 1, error=str(error))
            except UnifiedExecError as error:
                if isinstance(error, ExecCommandCleanupError):
                    results.append(_shell_command_result(error.output))
                message = f"shell batch could not verify its effects: {error}"
                raise ToolEffectUnknown(
                    message, result=ShellBatchOutput(tuple(results), not_started=not_started, error=message),
                ) from error
            if result.exit_code is None and not result.timed_out:
                message = "a shell batch command finished without a known exit status"
                raise ToolEffectUnknown(
                    message, may_still_run=False,
                    result=ShellBatchOutput(tuple(results), not_started=not_started, error=message),
                )
            results.append(_shell_command_result(result))
            if result.timed_out:
                return ShellBatchOutput(tuple(results), not_started=not_started)
        return ShellBatchOutput(tuple(results))


def _shell_command_result(result: ExecCommandToolOutput) -> ShellCommandResult:
    assert result.stderr is not None
    return ShellCommandResult(
        stdout=result.raw_output.text, stderr=result.stderr.text,
        exit_code=result.exit_code, timed_out=result.timed_out,
    )


def _resolve_environment(invocation: ToolInvocation, environment_id: str | None) -> TurnEnvironment:
    try:
        return invocation.step.environments.resolve_tool_environment(environment_id)
    except KeyError as error:
        raise RespondToModel(error.args[0]) from error
    except EnvironmentUnavailableError as error:
        raise RespondToModel(str(error), ToolFailureKind.RESTRICTION_UNAVAILABLE) from error


def write_stdin_tool() -> ToolBinding:
    return ToolBinding(
        specification=ToolSpecification(
            name=WRITE_STDIN,
            description="Write to an existing exec_command session and return its latest output.",
            parameters=_function_parameters({
                "session_id": {"type": "integer", "description": "Session ID returned by exec_command."},
                "chars": {"type": "string", "description": "Input to write. Use an empty string to poll."},
                "yield_time_ms": {"type": "integer", "minimum": 0},
                "max_output_tokens": {"type": "integer", "minimum": 0},
            }, ("session_id",)),
            strict_parameters=True,
            output_schema=_COMMAND_OUTPUT_SCHEMA,
        ),
        execute=_write_stdin,
        validates_before_admission=True,
    )


async def _write_stdin(invocation: ToolInvocation) -> ExecCommandToolOutput:
    _check_local_exec_policy(invocation.step.tool_policy, WRITE_STDIN)
    values = function_arguments(invocation, ("session_id", "chars", "yield_time_ms", "max_output_tokens"))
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
        manager.validate_stdin(request)
    except UnifiedExecError as error:
        raise RespondToModel(f"write_stdin failed: {error}") from error
    await invocation.admit(terminal.environment_id, str(terminal.turn_environment.selection.cwd), {
        "session_id": process_id, "chars": request.input, "yield_time_ms": request.yield_time_ms,
    })
    try:
        return await manager.write_stdin(
            request, turn_token=invocation.cancellation_token, check_admission=invocation.check_admission,
        )
    except UnifiedExecError as error:
        if request.input:
            raise ToolEffectUnknown(f"write_stdin could not verify its effects: {error}") from error
        raise RespondToModel(f"write_stdin failed: {error}", ToolFailureKind.FAILED) from error


def _check_local_exec_policy(policy: ToolPolicy, name: ToolName) -> None:
    if not policy.allows(name):
        raise RespondToModel(f"{name.name} is disabled by the thread policy", ToolFailureKind.POLICY_DENIED)
    if policy.require_managed_sandbox:
        raise RespondToModel(
            f"{name.name} requires a managed sandbox, unavailable in local execution",
            ToolFailureKind.RESTRICTION_UNAVAILABLE,
        )


def _reject_permission_overrides(values: dict[str, Any]) -> None:
    if values.get("sandbox_permissions") not in (None, "use_default") or any(
        values.get(name) is not None
        for name in ("additional_permissions", "justification", "prefix_rule")
    ):
        raise RespondToModel(
            "local exec_command does not support permission overrides", ToolFailureKind.RESTRICTION_UNAVAILABLE,
        )
