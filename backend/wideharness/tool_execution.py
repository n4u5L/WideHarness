"""Schedule tools within a sampling step and persist their results in call order."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .exec_process import UnifiedExecError
from .model_client import ToolCallFailure, ToolFailureKind, ToolOutput, tool_output
from .process_manager import ExecCommandToolOutput
from .session import Session
from .tool_types import RespondToModel, ToolBinding, ToolCall, ToolInvocation
from .unified_exec import EXEC_COMMAND

if TYPE_CHECKING:
    from .sampling import SamplingStep


class ToolDispatchError(RuntimeError):
    """An unexpected tool failure stopped the sampling step."""


@dataclass(frozen=True, slots=True)
class ToolWork:
    call: ToolCall
    task: asyncio.Future[ToolOutput]
    started: asyncio.Event


class ToolScheduler:
    """Parallel-capable calls overlap; an exclusive call blocks later admissions."""

    def __init__(self, session: Session, step: SamplingStep, cancellation_token: asyncio.Event) -> None:
        self._session = session
        self._step = step
        self._token = cancellation_token
        self._admission = asyncio.Lock()
        self._parallel_idle = asyncio.Event()
        self._parallel_idle.set()
        self._active_parallel = 0

    def start(self, call: ToolCall, *, dispatch: bool = True) -> ToolWork:
        started = asyncio.Event()
        if dispatch and not self._token.is_set():
            binding = self._step.tools.get(call.tool_name)
            task = asyncio.create_task(self._run(call, binding, started))
        else:
            task = asyncio.get_running_loop().create_future()
            task.set_result(_failure(call, "aborted before dispatch", ToolFailureKind.NOT_STARTED))
        return ToolWork(call, task, started)

    async def _run(self, call: ToolCall, binding: ToolBinding | None, started: asyncio.Event) -> ToolOutput:
        try:
            async with self._admission:
                if binding is None or not binding.parallel:
                    await self._parallel_idle.wait()
                    return await self._execute(call, binding, started)
                self._active_parallel += 1
                self._parallel_idle.clear()
            try:
                return await self._execute(call, binding, started)
            finally:
                self._active_parallel -= 1
                if not self._active_parallel:
                    self._parallel_idle.set()
        except RespondToModel as error:
            return _failure(call, str(error), ToolFailureKind.REJECTED)

    async def _execute(self, call: ToolCall, binding: ToolBinding | None, started: asyncio.Event) -> ToolOutput:
        if self._token.is_set():
            raise asyncio.CancelledError
        started.set()
        name = call.tool_name
        if not self._step.tool_policy.allows(name):
            raise RespondToModel(f"{name.name} is disabled by the thread policy")
        if binding is None:
            raise RespondToModel(f"unknown tool: {name.name}")
        if binding.requires_native_review:
            raise RespondToModel(f"{name.name} requires native review, which is unavailable")
        result = await binding.execute(ToolInvocation(
            session=self._session, step=self._step, cancellation_token=self._token, call=call,
        ))
        return tool_output(call, result)


def _failure(call: ToolCall, message: str, kind: ToolFailureKind) -> ToolOutput:
    return tool_output(call, ToolCallFailure(message, kind))


def cancel_tool_work(in_flight: list[ToolWork]) -> None:
    for work in in_flight:
        task = work.task
        if isinstance(task, asyncio.Task) and not task.done() and not task.cancelling():
            task.cancel()


async def drain_in_flight(
    session: Session, in_flight: list[ToolWork], *, aborting: bool = False,
) -> None:
    """Commit results as their position in call order becomes available."""
    cancelled = False
    fatal_error = None
    persistence_error = None
    publish_error = None
    for work in in_flight:
        while not work.task.done():
            try:
                await asyncio.wait((work.task,))
            except asyncio.CancelledError:
                cancelled = True
                cancel_tool_work(in_flight)
        try:
            result = work.task.result()
        except asyncio.CancelledError:
            if work.started.is_set():
                result = _failure(
                    work.call, "tool call interrupted", ToolFailureKind.INTERRUPTED,
                )
            else:
                result = _failure(
                    work.call, "tool call cancelled before dispatch", ToolFailureKind.NOT_STARTED,
                )
        except Exception as error:
            if fatal_error is None:
                fatal_error = error
            result = _failure(
                work.call, "tool dispatch failed", ToolFailureKind.FAILED,
            )
        if persistence_error is None:
            try:
                session.record_conversation_items((result,), publish=False)
            except Exception as error:
                persistence_error = error
                cancel_tool_work(in_flight)
            else:
                if publish_error is None:
                    try:
                        session.publish_conversation_items((result,))
                    except Exception as error:
                        publish_error = error
        if (
            persistence_error is not None and work.call.tool_name == EXEC_COMMAND
            and isinstance(result.result, ExecCommandToolOutput) and result.result.process_id is not None
        ):
            with suppress(UnifiedExecError):
                await session.unified_exec_manager.terminate_process(result.result.process_id)
    if persistence_error is not None:
        raise persistence_error
    if cancelled:
        raise asyncio.CancelledError
    if publish_error is not None:
        raise publish_error
    if fatal_error is not None and not aborting:
        raise ToolDispatchError("tool dispatch failed") from fatal_error
