"""The entry point for a regular user turn."""

from asyncio import Event

from .features import Features
from .model_client import ModelClientSession, UserMessage
from .session import Session
from .turn import DEFAULT_STREAM_MAX_RETRIES, ResponseSettlement, run_turn
from .turn_context import TurnContext


class RegularTask:
    async def run(
        self,
        session: Session,
        turn: TurnContext,
        user_input: UserMessage,
        client_session: ModelClientSession,
        *,
        features: Features = Features(),
        cancellation_token: Event | None = None,
        max_stream_retries: int = DEFAULT_STREAM_MAX_RETRIES,
        settle_response: ResponseSettlement | None = None,
    ) -> str | None:
        return await run_turn(
            session, turn, user_input, client_session, features=features,
            cancellation_token=cancellation_token, max_stream_retries=max_stream_retries,
            settle_response=settle_response,
        )
