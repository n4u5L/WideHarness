"""Bind one sampling step, then stream, settle and retry within that binding."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import asdict, dataclass, field

from .compaction import ContextBudgetError, measure_request, prepare_request
from .environment_selection import TurnEnvironmentSnapshot
from .features import Feature, Features
from .model_adapters import ModelAPIError
from .model_adapters._sse import sampling_retry_delay
from .model_client import (
    AssistantMessage, AssistantPhase, AssistantTextDelta, AssistantTextReset, Completed,
    ModelClientSession, ModelContinuation, ModelResponseEnd, OutputItemDone, ResponseStatus,
    RetryableSamplingError, SamplingRequest,
)
from .model_info import ModelInfo
from .project_instructions import load_project_instructions
from .session import ActiveTurn, ModelSelection, Session
from .tool_execution import ToolScheduler, ToolWork, cancel_tool_work, drain_in_flight
from .tool_name import ToolName
from .tool_policy import ToolPolicy
from .tool_types import ToolBinding, ToolCall, ToolSpecification
from .tools import tools_for_step
from .turn_context import TurnContext


class SamplingProtocolError(RuntimeError):
    """The model adapter did not provide a valid completed response."""


class ResponseSettlementError(RuntimeError):
    """A post-response hook or usage check rejected the response."""


ResponseSettlement = Callable[[SamplingRequest, Completed], Awaitable[None]]
ClientForStep = Callable[[str], ModelClientSession]
DEFAULT_STREAM_MAX_RETRIES = 5


@dataclass(frozen=True, slots=True, kw_only=True)
class SamplingStep:
    """The same client, settings and tool bindings drive all attempts in this step."""

    turn: TurnContext
    client: ModelClientSession
    model_selection: ModelSelection
    model_info: ModelInfo
    tool_policy: ToolPolicy
    environments: TurnEnvironmentSnapshot
    tools: Mapping[ToolName, ToolBinding]
    project_instructions: str = field(repr=False)

    @property
    def model_tools(self) -> tuple[ToolSpecification, ...]:
        return tuple(binding.specification for binding in self.tools.values())


async def capture_step(active_turn: ActiveTurn, client_for_step: ClientForStep, features: Features) -> SamplingStep:
    selection = active_turn.model_selection
    client = client_for_step(selection.connection_id)
    model = active_turn.model_info
    policy = active_turn.tool_policy
    environments = await active_turn.environments.snapshot(
        wait_for_startup=not features.enabled(Feature.DEFERRED_EXECUTOR),
    )
    tools = tools_for_step(model, policy, environments, features)
    instructions = "" if policy.require_managed_sandbox else await asyncio.to_thread(
        load_project_instructions, environments,
    )
    return SamplingStep(
        turn=active_turn.context, client=client, model_selection=selection, model_info=model,
        tool_policy=policy, environments=environments, tools=tools, project_instructions=instructions,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class SamplingRequestResult:
    needs_follow_up: bool
    last_agent_message: str | None


async def run_sampling_request(
    session: Session,
    step: SamplingStep,
    cancellation_token: asyncio.Event,
    *,
    features: Features,
    pending_input: asyncio.Event,
    max_stream_retries: int,
    settle_response: ResponseSettlement | None,
    defer_for_pending_input: bool = False,
) -> SamplingRequestResult:
    client_session = step.client
    session.record_sampling_step(step.turn.sub_id, {
        "model_selection": asdict(step.model_selection),
        "environments": [
            {"id": entry.selection.environment_id, "cwd": str(entry.selection.cwd),
             "workspace_roots": [str(path) for path in entry.selection.workspace_roots],
             "state": type(entry).__name__}
            for entry in step.environments.environments
        ],
        "tools": [asdict(tool) for tool in step.model_tools],
    })
    request_template = SamplingRequest(
        turn=step.turn,
        model_selection=step.model_selection,
        model_info=step.model_info,
        environments=step.environments,
        history=(),
        tools=step.model_tools,
    )
    scheduler = ToolScheduler(session, step, cancellation_token)
    interrupt = pending_input if features.enabled(Feature.INSTANT_INTERRUPT) else None
    rejected_limit = None
    attempt = 0
    while True:
        if cancellation_token.is_set():
            raise asyncio.CancelledError
        if defer_for_pending_input and pending_input.is_set():
            return SamplingRequestResult(needs_follow_up=True, last_agent_message=None)
        request = await prepare_request(
            session, client_session, request_template, instructions=step.project_instructions,
            cancellation_token=cancellation_token, max_retries=max_stream_retries, rejected_limit=rejected_limit,
        )
        history_position = session.history_position()
        try:
            return await try_run_sampling_request(
                session, client_session, request, scheduler, cancellation_token,
                interrupt=interrupt, pending_input=pending_input,
                buffer_text=features.enabled(Feature.AFTER_COMPLETE_RESPONSE),
                settle_response=settle_response,
                defer_for_pending_input=defer_for_pending_input,
            )
        except (ModelAPIError, RetryableSamplingError) as error:
            if isinstance(error, ModelAPIError) and error.context_window_exceeded:
                if (
                    step.model_info.auto_compact_token_limit is None
                    or rejected_limit is not None or session.history_position() != history_position
                ):
                    raise ContextBudgetError("the model rejected the available context as too large") from error
                estimated_tokens = measure_request(request, client_session)
                rejected_limit = max(1, estimated_tokens - max(64, estimated_tokens // 10))
                continue
            delay = sampling_retry_delay(error, attempt)
            if delay is None or attempt == max_stream_retries:
                raise
            # Reuse the step's router and rebuild only the transcript after draining.
            if interrupt is None:
                await asyncio.sleep(delay)
            else:
                try:
                    await asyncio.wait_for(interrupt.wait(), delay)
                except TimeoutError:
                    pass
                else:
                    return SamplingRequestResult(needs_follow_up=True, last_agent_message=None)
            attempt += 1


async def try_run_sampling_request(
    session: Session,
    client_session: ModelClientSession,
    request: SamplingRequest,
    scheduler: ToolScheduler,
    cancellation_token: asyncio.Event,
    *,
    interrupt: asyncio.Event | None,
    pending_input: asyncio.Event,
    buffer_text: bool,
    settle_response: ResponseSettlement | None,
    defer_for_pending_input: bool = False,
) -> SamplingRequestResult:
    """Preserve confirmed text on disconnect and dispatch tools after completion."""
    in_flight: list[ToolWork] = []
    buffered: list[OutputItemDone] = []
    final_answer = None
    message_parts: dict[tuple[str, AssistantPhase], list[str]] = {}
    drafts: set[str] = set()
    has_items = False
    has_text = False
    completed: Completed | None = None
    status = ResponseStatus.FAILED
    failed_usage = None
    aborting = False
    accepted_calls: dict[tuple[bool, str], ToolCall] = {}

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
        nonlocal has_items, has_text, final_answer
        has_items = True
        item = event.item
        session.record_conversation_items((item,))
        if isinstance(item, ToolCall):
            in_flight.append(scheduler.start(item, dispatch=not pending_input.is_set()))
        elif isinstance(item, AssistantMessage) and (item.message_id is not None or item.text.strip()):
            message = item
            has_text |= bool(message.text.strip())
            if message.message_id is not None:
                drafts.discard(message.message_id)
                message_parts.setdefault((message.message_id, message.phase), []).append(message.text)
            if message.is_final_answer:
                final_answer = message

    async def receive() -> None:
        nonlocal completed
        if defer_for_pending_input and pending_input.is_set():
            return
        async with aclosing(client_session.stream(request)) as stream:
            async for event in stream:
                if cancellation_token.is_set():
                    raise asyncio.CancelledError
                if isinstance(event, Completed):
                    completed = event
                    return
                if isinstance(event, AssistantTextDelta):
                    if not buffer_text and event.text:
                        drafts.add(event.message_id)
                        session.publish_assistant_text(event)
                    continue
                if not isinstance(event, OutputItemDone) or not isinstance(
                    event.item, (AssistantMessage, ToolCall, ModelContinuation)
                ):
                    raise SamplingProtocolError("unexpected sampling event")
                if accept(event):
                    buffered.append(event)
        raise ModelAPIError("model stream closed before completion", kind="incomplete")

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
        except ModelAPIError as error:
            failed_usage = error.usage
            if not cancellation_token.is_set() and (error.stream_interrupted or error.kind == "output_limit"):
                if error.stream_interrupted:
                    status = ResponseStatus.DISCONNECTED
                for event in buffered:
                    if isinstance(event.item, AssistantMessage):
                        commit(event)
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
        cancel_tool_work(in_flight)
        raise
    finally:
        if not aborting:
            for message_id in sorted(drafts):
                session.publish_assistant_text(AssistantTextReset(message_id))
        try:
            if has_items or status is ResponseStatus.COMPLETED or failed_usage is not None:
                session.record_conversation_items((ModelResponseEnd(
                    model_selection=request.model_selection,
                    continuation_state=completed.continuation_state if completed is not None else None,
                    status=status,
                    end_turn=completed.end_turn if completed is not None else None,
                    usage=completed.usage if completed is not None else failed_usage,
                    first_text_ns=completed.first_text_ns if status is ResponseStatus.COMPLETED else None,
                    output_window_ns=completed.output_window_ns if status is ResponseStatus.COMPLETED else None,
                    timed_output_tokens=completed.timed_output_tokens if status is ResponseStatus.COMPLETED else None,
                    has_text=has_text,
                ),))
        except Exception:
            aborting = True
            cancel_tool_work(in_flight)
            raise
        finally:
            await drain_in_flight(session, in_flight, cancellation_token, aborting=aborting)

    if cancellation_token.is_set():
        raise asyncio.CancelledError
    answer = final_answer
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
