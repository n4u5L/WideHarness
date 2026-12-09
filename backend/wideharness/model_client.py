"""The sampling boundary shared by model protocol adapters."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Protocol

from .environment_selection import TurnEnvironmentSnapshot
from .model_info import ModelInfo
from .session import ModelSelection
from .tool_name import ToolName
from .tool_types import ToolCall, ToolFailureKind, ToolSpecification
from .turn_context import TurnContext

if TYPE_CHECKING:
    from .file_tools import ImageToolResult


@dataclass(frozen=True, slots=True)
class UserMessage:
    text: str = field(repr=False)
    message_id: str | None = field(default=None, compare=False)
    display: dict | None = field(default=None, compare=False, repr=False)
    image_paths: tuple[str, ...] = field(default=(), repr=False)
    images: tuple[ImageToolResult, ...] = field(default=(), compare=False, repr=False)


class AssistantPhase(Enum):
    COMMENTARY = "commentary"
    PARTIAL_ANSWER = "partial_answer"
    FINAL_ANSWER = "final_answer"


@dataclass(frozen=True, slots=True, init=False)
class AssistantMessage:
    text: str = field(repr=False)
    phase: AssistantPhase
    message_id: str | None = None
    continuation_state: object | None = field(default=None, repr=False, compare=False)

    def __init__(
        self, text: str, is_final_answer: bool | None = None, *,
        phase: AssistantPhase | None = None,
        message_id: str | None = None,
        continuation_state: object | None = None,
    ) -> None:
        if phase is None:
            phase = (
                AssistantPhase.COMMENTARY if is_final_answer is False else AssistantPhase.FINAL_ANSWER
            )
        elif is_final_answer is not None and is_final_answer != (phase is AssistantPhase.FINAL_ANSWER):
            raise ValueError("assistant phase and final-answer flag disagree")
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "phase", phase)
        object.__setattr__(self, "message_id", message_id)
        object.__setattr__(self, "continuation_state", continuation_state)

    @property
    def is_final_answer(self) -> bool:
        return self.phase is AssistantPhase.FINAL_ANSWER


@dataclass(frozen=True, slots=True)
class ToolCallFailure:
    message: str
    kind: ToolFailureKind = ToolFailureKind.REJECTED


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolOutput:
    """An internal handler result; adapters must project it before sending it."""

    call_id: str
    tool_name: ToolName
    result: object = field(repr=False)
    delivery_id: str | None = None


def tool_output(call: ToolCall, result: object) -> ToolOutput:
    return ToolOutput(
        call_id=call.call_id, tool_name=call.tool_name, result=result, delivery_id=call.delivery_id,
    )


@dataclass(frozen=True, slots=True)
class ModelContinuation:
    """An opaque item or checkpoint emitted at its position in the model response.

    The adapter can publish native blocks and resumable state before the response
    ends. The response boundary identifies the connection that owns this data.
    """

    state: object = field(repr=False)


ModelOutputItem = AssistantMessage | ToolCall | ModelContinuation


class ResponseStatus(Enum):
    UNKNOWN = "unknown"
    COMPLETED = "completed"
    DISCONNECTED = "disconnected"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelResponseEnd:
    """Group assistant items from one stream, even when the stream ended early."""

    model_selection: ModelSelection
    continuation_state: object | None = field(default=None, repr=False)
    status: ResponseStatus = ResponseStatus.UNKNOWN
    end_turn: bool | None = None
    usage: SamplingUsage | None = None
    first_text_ns: int | None = None
    output_window_ns: int | None = None
    timed_output_tokens: int | None = None
    has_text: bool | None = None


@dataclass(frozen=True, slots=True)
class TurnInterrupted:
    """A model-visible interruption after the turn's last recorded tool result."""

    message: str = "The previous turn was interrupted."


ConversationItem = UserMessage | ModelOutputItem | ModelResponseEnd | ToolOutput | TurnInterrupted


@dataclass(frozen=True, slots=True, kw_only=True)
class SamplingRequest:
    """The resolved model, environments and tool contract for this step."""

    turn: TurnContext
    model_selection: ModelSelection
    model_info: ModelInfo
    environments: TurnEnvironmentSnapshot
    history: tuple[ConversationItem, ...] = field(repr=False)
    tools: tuple[ToolSpecification, ...]
    max_output_tokens: int | None = None
    compaction: bool = False


@dataclass(frozen=True, slots=True)
class OutputItemDone:
    item: ModelOutputItem


@dataclass(frozen=True, slots=True)
class AssistantTextDelta:
    """Append visible text to the draft for this message ID."""

    message_id: str
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AssistantTextReset:
    """Discard text that was displayed before the last completed item."""

    message_id: str


AssistantTextUpdate = AssistantTextDelta | AssistantTextReset


@dataclass(frozen=True, slots=True, kw_only=True)
class Completed:
    """The adapter's terminal event; False requests another sampling step."""

    end_turn: bool | None = None
    continuation_state: object | None = field(default=None, repr=False)
    usage: SamplingUsage | None = None
    first_text_ns: int | None = None
    output_window_ns: int | None = None
    timed_output_tokens: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SamplingUsage:
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None = None
    cached_tokens: int | None = None


SamplingEvent = AssistantTextDelta | OutputItemDone | Completed


class RetryableSamplingError(RuntimeError):
    """A model stream failure that can continue from the recorded history."""


class ModelClientSession(Protocol):
    """A turn's adapter owns wire encoding and classifies stream failures."""

    def stream(self, request: SamplingRequest, /) -> AsyncGenerator[SamplingEvent, None]:
        """Yield text deltas, complete items and one terminal Completed event.

        A complete assistant item with the same message ID replaces its draft.
        Only complete items are recorded for model replay.
        Publish native state before the tool call that needs it for replay.
        Raise RetryableSamplingError only when a new request is safe. The next request
        includes the items already committed and their tool results. An adapter
        that can redeliver a call must preserve its delivery identity. Only the
        originating connection may reuse opaque continuation state.
        """
        ...
