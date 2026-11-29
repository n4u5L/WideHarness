"""Run model sampling and tool continuations for one conversation turn."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import asdict, dataclass, replace

from .environment_selection import TurnEnvironmentSnapshot
from .features import Feature, Features
from .model_client import (
    AssistantMessage,
    AssistantPhase,
    AssistantTextDelta,
    AssistantTextReset,
    Completed,
    ModelClientSession,
    ModelContinuation,
    ModelResponseEnd,
    OutputItemDone,
    ResponseStatus,
    RetryableSamplingError,
    SamplingRequest,
    ToolFailureKind,
    TurnInterrupted,
    UserMessage,
)
from .model_info import ModelInfo
from .parallel import ToolCallRuntime, ToolWork
from .session import ActiveTurn, ModelSelection, Session
from .spec_plan import CoreToolPlanContext, add_file_tools, add_shell_tools
from .stream_events_utils import handle_output_item_done, history_for_sampling
from .tool_registry import ToolExposure, ToolRegistryBuilder, ToolSpecification
from .tool_router import ToolCall, ToolMode, ToolRouter
from .turn_context import TurnContext


class SamplingProtocolError(RuntimeError):
    """The model adapter did not provide a valid completed response."""


class ResponseSettlementError(RuntimeError):
    """A post-response hook or usage check rejected the response."""


class ToolDispatchError(RuntimeError):
    """An unexpected tool failure stopped the sampling step."""


ResponseSettlement = Callable[[SamplingRequest, Completed], Awaitable[None]]
DEFAULT_STREAM_MAX_RETRIES = 5


@dataclass(frozen=True, slots=True, kw_only=True)
class SamplingStepContext:
    """Share one world view between the request and the tools it yields."""

    turn: TurnContext
    model_selection: ModelSelection
    model_info: ModelInfo
    environments: TurnEnvironmentSnapshot
    tool_router: ToolRouter
    model_tools: tuple[ToolSpecification, ...]

    @classmethod
    async def capture(
        cls, session: Session, active_turn: ActiveTurn, features: Features,
    ) -> "SamplingStepContext":
        model_selection = active_turn.model_selection
        model_info = active_turn.model_info
        environments = await active_turn.environments.snapshot(
            wait_for_startup=not features.enabled(Feature.DEFERRED_EXECUTOR),
        )
        builder = ToolRegistryBuilder()
        if model_info.supports_tool_calls is not False:
            tool_context = CoreToolPlanContext(
                tool_policy=session.tool_policy,
                model_info=model_info,
                environments=environments,
                features=features,
            )
            add_shell_tools(tool_context, builder)
            add_file_tools(tool_context, builder)
        registry = builder.build()
        model_tools = tuple(
            entry.model_specification() for entry in registry.entries()
            if entry.exposure in (ToolExposure.DIRECT, ToolExposure.DIRECT_MODEL_ONLY)
        )
        return cls(
            turn=active_turn.context,
            model_selection=model_selection,
            model_info=model_info,
            environments=environments,
            model_tools=model_tools,
            tool_router=ToolRouter.from_parts(
                registry=registry,
                model_reachable_tool_names=(spec.name for spec in model_tools),
                tool_mode=ToolMode.DIRECT,
                code_mode_tool_names={},
                child_management_tools=(),
            ),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SamplingRequestResult:
    needs_follow_up: bool
    last_agent_message: str | None


async def run_turn(
    session: Session,
    turn: TurnContext,
    user_input: UserMessage,
    client_session: ModelClientSession,
    *,
    features: Features = Features(),
    cancellation_token: asyncio.Event | None = None,
    max_stream_retries: int = DEFAULT_STREAM_MAX_RETRIES,
    settle_response: ResponseSettlement | None = None,
) -> str | None:
    """Admit one turn on the thread and propagate cancellation to all its work."""
    if (turn.thread_id, turn.session_id) != (session.thread_id, session.session_id):
        raise ValueError("turn context belongs to another thread")
    if type(max_stream_retries) is not int or max_stream_retries < 0:
        raise ValueError("max_stream_retries must be a non-negative integer")
    token = cancellation_token if cancellation_token is not None else asyncio.Event()
    if token.is_set():
        raise asyncio.CancelledError
    work = asyncio.create_task(_run_turn(
        session, turn, user_input, client_session, features, token,
        max_stream_retries, settle_response,
    ))
    cancellation = asyncio.create_task(token.wait())
    try:
        done, _ = await asyncio.wait((work, cancellation), return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return work.result()
        raise asyncio.CancelledError
    finally:
        cancellation.cancel()
        if not work.done() and not work.cancelling():
            work.cancel()
        cleanup = asyncio.gather(work, cancellation, return_exceptions=True)
        cancelled_while_waiting = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled_while_waiting = True
        if cancelled_while_waiting:
            raise asyncio.CancelledError


async def _run_turn(
    session: Session,
    turn: TurnContext,
    user_input: UserMessage,
    client_session: ModelClientSession,
    features: Features,
    cancellation_token: asyncio.Event,
    max_stream_retries: int,
    settle_response: ResponseSettlement | None,
) -> str | None:
    async with session.turn_scope(turn) as active_turn:
        if cancellation_token.is_set():
            raise asyncio.CancelledError
        session.record_conversation_items((user_input,))
        can_deliver_pending = False
        try:
            while not cancellation_token.is_set():
                # The initial input owns the first request. Subsequent steps record steers
                # before preparing their context, even if that preparation has to await.
                if can_deliver_pending:
                    session.deliver_pending_input(active_turn)
                step_context = await SamplingStepContext.capture(session, active_turn, features)
                result = await run_sampling_request(
                    session, step_context, client_session, cancellation_token,
                    features=features, pending_input=active_turn.input_ready,
                    max_stream_retries=max_stream_retries, settle_response=settle_response,
                )
                # This check and leaving turn_scope do not yield. Admission either sees
                # this turn with pending work or sees that it has closed.
                if not result.needs_follow_up and not active_turn.input_ready.is_set():
                    return result.last_agent_message
                can_deliver_pending = True
                await asyncio.sleep(0)
            raise asyncio.CancelledError
        except asyncio.CancelledError:
            session.record_conversation_items((TurnInterrupted(),))
            raise


async def run_sampling_request(
    session: Session,
    step_context: SamplingStepContext,
    client_session: ModelClientSession,
    cancellation_token: asyncio.Event,
    *,
    features: Features,
    pending_input: asyncio.Event,
    max_stream_retries: int,
    settle_response: ResponseSettlement | None,
) -> SamplingRequestResult:
    session.record_sampling_step(step_context.turn.sub_id, {
        "model_selection": asdict(step_context.model_selection),
        "environments": [
            {"id": entry.selection.environment_id, "cwd": str(entry.selection.cwd),
             "workspace_roots": [str(path) for path in entry.selection.workspace_roots],
             "state": type(entry).__name__}
            for entry in step_context.environments.environments
        ],
        "tools": [asdict(tool) for tool in step_context.model_tools],
    })
    request = SamplingRequest(
        turn=step_context.turn,
        model_selection=step_context.model_selection,
        model_info=step_context.model_info,
        environments=step_context.environments,
        history=history_for_sampling(session.clone_history()),
        tools=step_context.model_tools,
    )
    tool_runtime = ToolCallRuntime(session, step_context)
    seen_calls: dict[tuple[bool, str], ToolCall] = {}
    interrupt = pending_input if features.enabled(Feature.INSTANT_INTERRUPT) else None
    for attempt in range(max_stream_retries + 1):
        if cancellation_token.is_set():
            raise asyncio.CancelledError
        try:
            return await try_run_sampling_request(
                session, client_session, request, tool_runtime, cancellation_token,
                seen_calls=seen_calls, interrupt=interrupt,
                buffer_output=features.enabled(Feature.AFTER_COMPLETE_RESPONSE),
                settle_response=settle_response,
            )
        except RetryableSamplingError:
            if attempt == max_stream_retries:
                raise
            # Reuse the step's router and rebuild only the transcript after draining.
            delay = 0.2 * 2 ** min(attempt, 4)
            if interrupt is None:
                await asyncio.sleep(delay)
            else:
                try:
                    await asyncio.wait_for(interrupt.wait(), delay)
                except TimeoutError:
                    pass
                else:
                    return SamplingRequestResult(needs_follow_up=True, last_agent_message=None)
            request = replace(request, history=history_for_sampling(session.clone_history()))
    raise AssertionError("sampling loop exhausted without a result")


async def try_run_sampling_request(
    session: Session,
    client_session: ModelClientSession,
    request: SamplingRequest,
    tool_runtime: ToolCallRuntime,
    cancellation_token: asyncio.Event,
    *,
    seen_calls: dict[tuple[bool, str], ToolCall],
    interrupt: asyncio.Event | None,
    buffer_output: bool,
    settle_response: ResponseSettlement | None,
) -> SamplingRequestResult:
    """Commit complete items, then record all dispatched tool outputs in order."""
    in_flight: list[ToolWork] = []
    buffered: list[OutputItemDone] = []
    final_answer = last_message = None
    message_parts: dict[tuple[str, AssistantPhase], list[str]] = {}
    drafts: set[str] = set()
    has_items = False
    completed: Completed | None = None
    status = ResponseStatus.FAILED
    aborting = False
    accepted_calls = seen_calls.copy() if buffer_output else seen_calls

    def accept(event: OutputItemDone) -> bool:
        item = event.item
        if not isinstance(item, ToolCall):
            return True
        identity = item.delivery_id if item.delivery_id is not None else item.call_id
        if (
            not isinstance(identity, str) or not identity
            or not isinstance(item.call_id, str) or not item.call_id
        ):
            raise SamplingProtocolError("tool calls require a nonempty call and delivery identity")
        key = (item.delivery_id is not None, identity)
        previous = accepted_calls.get(key)
        if previous is None:
            accepted_calls[key] = item
            return True
        if (
            previous.call_id != item.call_id or previous.tool_name != item.tool_name
            or previous.payload != item.payload
            or previous.plaintext_arguments != item.plaintext_arguments
        ):
            raise SamplingProtocolError("tool delivery identity was reused for a different call")
        return False

    def commit(event: OutputItemDone) -> None:
        nonlocal has_items, final_answer, last_message
        has_items = True
        dispatch_tool = not (buffer_output and interrupt is not None and interrupt.is_set())
        output = handle_output_item_done(
            session, event.item, tool_runtime, cancellation_token, dispatch_tool=dispatch_tool,
        )
        if output.tool_work is not None:
            in_flight.append(output.tool_work)
        if (message := output.last_agent_message) is not None:
            if message.message_id is not None:
                drafts.discard(message.message_id)
                message_parts.setdefault((message.message_id, message.phase), []).append(message.text)
            last_message = message
            if message.is_final_answer:
                final_answer = message

    async def receive() -> None:
        nonlocal completed
        async with aclosing(client_session.stream(request)) as stream:
            async for event in stream:
                if cancellation_token.is_set():
                    raise asyncio.CancelledError
                if isinstance(event, Completed):
                    completed = event
                    return
                if isinstance(event, AssistantTextDelta):
                    if not buffer_output and event.text:
                        drafts.add(event.message_id)
                        session.publish_assistant_text(event)
                    continue
                if not isinstance(event, OutputItemDone) or not isinstance(
                    event.item, (AssistantMessage, ToolCall, ModelContinuation)
                ):
                    raise SamplingProtocolError("unexpected sampling event")
                if accept(event):
                    if buffer_output:
                        buffered.append(event)
                    else:
                        commit(event)
        raise RetryableSamplingError("model stream closed before completion")

    try:
        try:
            if interrupt is None:
                await receive()
            else:
                reader = asyncio.create_task(receive())
                steer = asyncio.create_task(interrupt.wait())
                try:
                    done, _ = await asyncio.wait((reader, steer), return_when=asyncio.FIRST_COMPLETED)
                    if reader in done or completed is not None:
                        await asyncio.shield(reader)
                    else:
                        status = ResponseStatus.INTERRUPTED
                finally:
                    steer.cancel()
                    if not reader.done():
                        reader.cancel()
                    await asyncio.gather(reader, steer, return_exceptions=True)
        except RetryableSamplingError as error:
            if completed is not None:
                raise SamplingProtocolError("model stream failed after reporting completion") from error
            status = ResponseStatus.DISCONNECTED
            raise

        if completed is not None:
            if settle_response is not None:
                try:
                    await settle_response(request, completed)
                except Exception as error:
                    raise ResponseSettlementError(str(error)) from error
            if cancellation_token.is_set():
                raise asyncio.CancelledError
            for event in buffered:
                # Keep completed items and usage after settlement. A buffered tool that
                # lost admission still needs a matching result for provider replay.
                commit(event)
            status = ResponseStatus.COMPLETED
    except asyncio.CancelledError:
        aborting = True
        status = ResponseStatus.INTERRUPTED
        _cancel_tool_work(in_flight)
        raise
    finally:
        if not aborting and status is not ResponseStatus.FAILED:
            for message_id in sorted(drafts):
                session.publish_assistant_text(AssistantTextReset(message_id))
        try:
            if has_items or status is ResponseStatus.COMPLETED:
                session.record_conversation_items((ModelResponseEnd(
                    model_selection=request.model_selection,
                    continuation_state=completed.continuation_state if completed is not None else None,
                    status=status,
                    end_turn=completed.end_turn if completed is not None else None,
                    usage=completed.usage if completed is not None else None,
                ),))
        except Exception:
            aborting = True
            _cancel_tool_work(in_flight)
            raise
        finally:
            await drain_in_flight(session, in_flight, aborting=aborting)

    if cancellation_token.is_set():
        raise asyncio.CancelledError
    answer = final_answer or last_message
    answer_text = None
    if answer is not None:
        answer_text = (
            answer.text if answer.message_id is None
            else "".join(message_parts[(answer.message_id, answer.phase)])
        )
    return SamplingRequestResult(
        needs_follow_up=bool(in_flight) or completed is None or completed.end_turn is False,
        last_agent_message=answer_text,
    )


def _cancel_tool_work(in_flight: list[ToolWork]) -> None:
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
    for work in in_flight:
        while not work.task.done():
            try:
                await asyncio.wait((work.task,))
            except asyncio.CancelledError:
                cancelled = True
                _cancel_tool_work(in_flight)
        try:
            result = work.task.result()
        except asyncio.CancelledError:
            if work.started.is_set():
                result = ToolCallRuntime.failure_response(
                    work.call, "tool call interrupted", ToolFailureKind.INTERRUPTED,
                )
            else:
                result = ToolCallRuntime.failure_response(
                    work.call, "tool call cancelled before dispatch", ToolFailureKind.NOT_STARTED,
                )
        except Exception as error:
            if fatal_error is None:
                fatal_error = error
            result = ToolCallRuntime.failure_response(
                work.call, "tool dispatch failed", ToolFailureKind.FAILED,
            )
        if persistence_error is None:
            try:
                session.record_conversation_items((result,))
            except Exception as error:
                persistence_error = error
                _cancel_tool_work(in_flight)
    if persistence_error is not None:
        raise persistence_error
    if cancelled:
        raise asyncio.CancelledError
    if fatal_error is not None and not aborting:
        raise ToolDispatchError("tool dispatch failed") from fatal_error
