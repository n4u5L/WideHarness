"""Own an active conversation turn and drive its sequence of sampling steps."""

import asyncio

from .features import Features
from .model_client import TurnInterrupted, UserMessage
from .sampling import (
    DEFAULT_STREAM_MAX_RETRIES, ClientForStep, ResponseSettlement, capture_step, run_sampling_request,
)
from .session import Session
from .turn_context import TurnContext


class NoTurnResult(RuntimeError):
    """The model ended the turn without a deliverable result."""


class UnfinishedToolActions(RuntimeError):
    """The model attempted to finish before its external actions had settled."""


async def run_turn(
    session: Session,
    turn: TurnContext,
    user_input: UserMessage,
    client_for_step: ClientForStep,
    *,
    features: Features = Features(),
    cancellation_token: asyncio.Event | None = None,
    max_stream_retries: int = DEFAULT_STREAM_MAX_RETRIES,
    settle_response: ResponseSettlement | None = None,
) -> str:
    """Admit one turn on the thread and propagate cancellation to all its work."""
    if (turn.thread_id, turn.session_id) != (session.thread_id, session.session_id):
        raise ValueError("turn context belongs to another thread")
    if type(max_stream_retries) is not int or max_stream_retries < 0:
        raise ValueError("max_stream_retries must be a non-negative integer")
    token = cancellation_token if cancellation_token is not None else asyncio.Event()
    if token.is_set():
        raise asyncio.CancelledError
    work = asyncio.create_task(_run_turn(
        session, turn, user_input, client_for_step, features, token,
        max_stream_retries, settle_response,
    ))
    cancellation = asyncio.create_task(token.wait())
    try:
        done, _ = await asyncio.wait((work, cancellation), return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return work.result()
        raise asyncio.CancelledError
    except asyncio.CancelledError:
        token.set()
        session.action_gate.stop_actions(token)
        raise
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
    client_for_step: ClientForStep,
    features: Features,
    cancellation_token: asyncio.Event,
    max_stream_retries: int,
    settle_response: ResponseSettlement | None,
) -> str:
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
                step = await capture_step(active_turn, client_for_step, features)
                result = await run_sampling_request(
                    session, step, cancellation_token,
                    features=features, pending_input=active_turn.input_ready,
                    max_stream_retries=max_stream_retries, settle_response=settle_response,
                    defer_for_pending_input=can_deliver_pending,
                )
                # This check and leaving turn_scope do not yield. Admission either sees
                # this turn with pending work or sees that it has closed.
                if not result.needs_follow_up and not active_turn.input_ready.is_set():
                    if cancellation_token.is_set():
                        raise asyncio.CancelledError
                    # Resumable commands have returned a recorded session ID by this point.
                    if session.unified_exec_manager.has_unfinished_actions(cancellation_token):
                        raise UnfinishedToolActions("the model finished before a command returned its tool result")
                    answer = result.last_agent_message
                    if answer is None or not answer.strip():
                        raise NoTurnResult("the model finished without a final answer")
                    return answer
                can_deliver_pending = True
                await asyncio.sleep(0)
            raise asyncio.CancelledError
        except asyncio.CancelledError:
            session.record_conversation_items((TurnInterrupted(),))
            raise
