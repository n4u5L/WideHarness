"""Native HTTP clients and sampling adapters for model protocols."""

from enum import Enum

import httpx

from ._common import DefaultModelHttpClient, ModelAdapter
from ._sse import ModelAPIError, NativeEvent, NativeResponse
from .anthropic import AnthropicMessagesAdapter
from .chat_completions import ChatCompletionsAdapter
from .gemini import GeminiAdapter
from .responses import ResponsesAdapter

__all__ = [
    "AnthropicMessagesAdapter", "ChatCompletionsAdapter", "GeminiAdapter", "ModelAPIError",
    "ModelProtocol", "NativeEvent", "NativeResponse", "ResponsesAdapter", "create_model_client",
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
    default_http_client: DefaultModelHttpClient | None = None,
    anthropic_version: str | None = None,
    replay_secret: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> ModelAdapter:
    """Construct a client for a model connection.

    Supply a versioned API root (such as https://example.com/v1) for a
    compatible endpoint. The protocol determines the route and auth header.
    """
    protocol = ModelProtocol(protocol)
    configuration = dict(
        connection_id=connection_id, api_key=api_key, base_url=base_url,
        instructions=instructions, max_output_tokens=max_output_tokens, http_client=http_client,
        default_http_client=default_http_client, replay_secret=replay_secret, headers=headers,
    )
    if anthropic_version is not None:
        if protocol is not ModelProtocol.ANTHROPIC_MESSAGES:
            raise ValueError("anthropic_version applies only to Anthropic Messages")
        return AnthropicMessagesAdapter(api_version=anthropic_version, **configuration)
    return _ADAPTERS[protocol](**configuration)
