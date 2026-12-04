"""Schedule tools within a sampling step and persist their results in call order."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from threading import Event
from typing import TYPE_CHECKING

from .action_admission import ActionReview
from .model_client import ToolCallFailure, ToolFailureKind, ToolOutput, tool_output
from .process_manager import ExecCommandToolOutput
from .session import Session
from .tool_types import RespondToModel, ToolBinding, ToolCall, ToolEffectUnknown, ToolInvocation

if TYPE_CHECKING:
    from .sampling import SamplingStep


class ToolDispatchError(RuntimeError):
    """An unexpected tool failure stopped the sampling step."""


@dataclass(slots=True)
class ToolWork:
    call: ToolCall
    task: asyncio.Future[ToolOutput] = field(init=False)
    started: bool = False
    finished_before_stop: bool = False
    stop_event: Event | None = None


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
        self._parallel_slots = asyncio.Semaphore(session.action_gate.MAX_PARALLEL_ACTIONS)

    def start(self, call: ToolCall, *, dispatch: bool = True) -> ToolWork:
        work = ToolWork(call)
        if dispatch and not self._token.is_set():
            binding = self._step.tools.get(call.tool_name)
            if binding is not None and binding.settles_on_stop:
                work.stop_event = Event()
            work.task = asyncio.create_task(self._run(work, binding))
            work.task.add_done_callback(_observe_task_error)
        else:
            work.task = asyncio.get_running_loop().create_future()
            work.task.set_result(_failure(call, "aborted before dispatch", ToolFailureKind.NOT_STARTED))
        return work

    async def _run(self, work: ToolWork, binding: ToolBinding | None) -> ToolOutput:
        try:
            async with self._admission:
                if binding is None or not binding.parallel:
                    await self._parallel_idle.wait()
                    return await self._execute(work, binding)
                await self._parallel_slots.acquire()
                self._active_parallel += 1
                self._parallel_idle.clear()
            try:
                return await self._execute(work, binding)
            finally:
                self._active_parallel -= 1
                self._parallel_slots.release()
                if not self._active_parallel:
                    self._parallel_idle.set()
        except RespondToModel as error:
            return _failure(work.call, str(error), error.kind)
        finally:
            work.finished_before_stop = not self._token.is_set()

    async def _execute(self, work: ToolWork, binding: ToolBinding | None) -> ToolOutput:
        if self._token.is_set():
            raise asyncio.CancelledError
        call = work.call
        name = call.tool_name
        policy = self._step.tool_policy
        if not policy.allows(name):
            raise RespondToModel(f"{name.name} is disabled by the thread policy", ToolFailureKind.POLICY_DENIED)
        if policy.require_managed_sandbox:
            raise RespondToModel(
                f"{name.name} requires an unavailable managed sandbox", ToolFailureKind.RESTRICTION_UNAVAILABLE,
            )
        if binding is None:
            raise RespondToModel(f"unknown or unavailable tool: {name.name}", ToolFailureKind.UNKNOWN_TOOL)

        def check_admission() -> None:
            if work.started and self._token.is_set():
                raise RespondToModel("turn stopped before the next action", ToolFailureKind.NOT_STARTED)
            self._session.action_gate.check(self._token)

        async def admit(environment_id: str | None, cwd: str | None, arguments: dict) -> None:
            check_admission()
            if work.started:
                raise RuntimeError("an action cannot reuse an earlier admission")
            if binding.requires_native_review or name in policy.approval_required_tools:
                review = self._session.review_action
                if review is None:
                    raise RespondToModel("tool approval is unavailable", ToolFailureKind.RESTRICTION_UNAVAILABLE)
                approved = await review(ActionReview(
                    thread_id=self._step.turn.thread_id, turn_id=self._step.turn.sub_id,
                    call_id=call.call_id, delivery_id=call.delivery_id, name=name.name, namespace=name.namespace,
                    environment_id=environment_id, cwd=cwd, arguments=arguments,
                ))
                if not approved:
                    raise RespondToModel("tool approval was denied", ToolFailureKind.APPROVAL_DENIED)
            task = asyncio.current_task()
            assert task is not None
            await self._session.action_gate.admit(
                task, self._token, parallel=binding.parallel,
                stop=work.stop_event.set if work.stop_event is not None else None,
            )
            work.started = True

        if not binding.validates_before_admission:
            environment = self._step.environments.primary()
            await admit(
                environment.selection.environment_id if environment is not None else None,
                str(environment.selection.cwd) if environment is not None else None,
                asdict(call.payload),
            )
        result = await binding.execute(ToolInvocation(
            session=self._session, step=self._step, cancellation_token=self._token, call=call,
            admit=admit, check_admission=check_admission, stop_event=work.stop_event,
        ))
        if self._token.is_set() and isinstance(result, ExecCommandToolOutput) and result.process_id is not None:
            await self._session.unified_exec_manager.terminate_process(result.process_id)
        return tool_output(call, result)


def _failure(call: ToolCall, message: str, kind: ToolFailureKind) -> ToolOutput:
    return tool_output(call, ToolCallFailure(message, kind))


def _observe_task_error(task: asyncio.Future[ToolOutput]) -> None:
    if not task.cancelled():
        task.exception()


def cancel_tool_work(in_flight: list[ToolWork]) -> None:
    for work in in_flight:
        task = work.task
        if work.started and work.stop_event is not None:
            work.stop_event.set()
        elif isinstance(task, asyncio.Task) and not work.started and not task.done() and not task.cancelling():
            task.cancel()


async def drain_in_flight(
    session: Session, in_flight: list[ToolWork], cancellation_token: asyncio.Event, *, aborting: bool = False,
) -> None:
    """Commit results as their position in call order becomes available."""
    cancelled = cancellation_token.is_set()
    fatal_error = None
    persistence_error = None
    publish_error = None
    for work in in_flight:
        if not (aborting or cancelled or work.task.done()):
            try:
                await asyncio.wait((work.task,))
            except asyncio.CancelledError:
                cancelled = True
                cancel_tool_work(in_flight)
        stopped = aborting or cancelled or cancellation_token.is_set()
        settles_on_stop = work.started and work.stop_event is not None
        if stopped and settles_on_stop:
            assert work.stop_event is not None
            work.stop_event.set()
            while not work.task.done():
                try:
                    await asyncio.wait((work.task,))
                except asyncio.CancelledError:
                    cancelled = True
                    cancel_tool_work(in_flight)
        if stopped and not (work.task.done() and (work.finished_before_stop or settles_on_stop)):
            if work.started:
                result = _failure(
                    work.call, "turn ended before the action's effects were verified", ToolFailureKind.INTERRUPTED,
                )
            else:
                result = _failure(
                    work.call, "tool call cancelled before dispatch", ToolFailureKind.NOT_STARTED,
                )
        else:
            try:
                result = work.task.result()
            except asyncio.CancelledError:
                fatal_error = fatal_error or ToolDispatchError("tool executor stopped without confirming its effects")
                result = _failure(work.call, str(fatal_error), ToolFailureKind.EFFECT_UNKNOWN)
            except ToolEffectUnknown as error:
                fatal_error = fatal_error or error
                result = (
                    tool_output(work.call, error.result) if error.result is not None
                    else _failure(work.call, str(error), ToolFailureKind.EFFECT_UNKNOWN)
                )
            except Exception as error:
                fatal_error = fatal_error or error
                result = _failure(
                    work.call, "tool dispatch failed",
                    ToolFailureKind.EFFECT_UNKNOWN if work.started else ToolFailureKind.FAILED,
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
    if persistence_error is not None:
        raise persistence_error
    if cancelled:
        raise asyncio.CancelledError
    if publish_error is not None:
        raise publish_error
    if isinstance(fatal_error, ToolEffectUnknown):
        raise fatal_error
    if fatal_error is not None and not aborting:
        raise ToolDispatchError("tool dispatch failed or its effects could not be verified") from fatal_error
