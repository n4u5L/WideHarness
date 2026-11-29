"""ModelClientSession adapters for the four supported HTTP APIs."""

from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from enum import Enum

import httpx

from ..model_client import ModelClientSession, SamplingEvent, SamplingRequest
from ._common import ModelAdapter
from ._sse import ModelAPIError
from .anthropic import AnthropicMessagesAdapter
from .chat_completions import ChatCompletionsAdapter
from .gemini import GeminiAdapter
from .responses import ResponsesAdapter

__all__ = [
    "AnthropicMessagesAdapter", "ChatCompletionsAdapter", "GeminiAdapter", "ModelAPIError",
    "ModelClientRouter", "ModelProtocol", "ResponsesAdapter", "create_model_client",
]


class ModelProtocol(Enum):
    RESPONSES = "responses"
    GEMINI = "gemini"
    ANTHROPIC_MESSAGES = "anthropic_messages"
    CHAT_COMPLETIONS = "chat_completions"


_ADAPTERS = {
    ModelProtocol.RESPONSES: ResponsesAdapter,
    ModelProtocol.GEMINI: GeminiAdapter,
    ModelProtocol.ANTHROPIC_MESSAGES: AnthropicMessagesAdapter,
    ModelProtocol.CHAT_COMPLETIONS: ChatCompletionsAdapter,
}


def create_model_client(
    protocol: ModelProtocol | str,
    *,
    connection_id: str,
    api_key: str | None,
    base_url: str | None = None,
    instructions: str | None = None,
    max_output_tokens: int | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> ModelAdapter:
    """Construct a client for RegularTask.run using the selected connection ID.

    Supply a versioned API root (such as https://example.com/v1) for a
    compatible endpoint. The protocol determines the route and auth header.
    """
    return _ADAPTERS[ModelProtocol(protocol)](
        connection_id=connection_id, api_key=api_key, base_url=base_url,
        instructions=instructions, max_output_tokens=max_output_tokens, http_client=http_client,
    )


class ModelClientRouter:
    """Select the client for each step when a turn can change connections."""

    def __init__(self, clients: Mapping[str, ModelClientSession]) -> None:
        self._clients = dict(clients)

    async def stream(self, request: SamplingRequest, /) -> AsyncGenerator[SamplingEvent, None]:
        connection_id = request.model_selection.connection_id
        client = self._clients.get(connection_id)
        if client is None:
            raise ModelAPIError(f"no model client configured for connection {connection_id!r}")
        async with aclosing(client.stream(request)) as events:
            async for event in events:
                yield event
