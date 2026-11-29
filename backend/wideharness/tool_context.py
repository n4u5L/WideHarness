"""Protocol-independent call data passed from routing to tool execution."""

from asyncio import Event
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from .environment_selection import TurnEnvironmentSnapshot
from .model_info import ModelInfo
from .session import ModelSelection, Session
from .tool_name import ToolName
from .turn_context import TurnContext


@dataclass(frozen=True, slots=True)
class FunctionToolPayload:
    arguments: str


@dataclass(frozen=True, slots=True)
class CustomToolPayload:
    input: str


@dataclass(frozen=True, slots=True)
class PatchOperationPayload:
    operation: object = field(repr=False)


@dataclass(frozen=True, slots=True)
class ShellBatchPayload:
    action: object = field(repr=False)


@dataclass(frozen=True, slots=True)
class ToolSearchPayload:
    query: str
    limit: int | None = None


ToolPayload = FunctionToolPayload | CustomToolPayload | PatchOperationPayload | ShellBatchPayload | ToolSearchPayload


class ToolCallSource(Enum):
    DIRECT = "direct"
    DIRECT_PLAINTEXT_MESSAGE = "direct_plaintext_message"


@dataclass(frozen=True, slots=True, kw_only=True)
class CodeModeToolCallSource:
    cell_id: str
    # This ID is scoped to the cell, not to the harness tool call.
    runtime_tool_call_id: str


InvocationSource = ToolCallSource | CodeModeToolCallSource


class StepContext(Protocol):
    @property
    def turn(self) -> TurnContext: ...

    @property
    def model_selection(self) -> ModelSelection: ...

    @property
    def model_info(self) -> ModelInfo: ...

    @property
    def environments(self) -> TurnEnvironmentSnapshot:
        """The selected environments and their readiness at step creation."""
        ...


class ToolEnvironments(Enum):
    # The registry resolves per-call targets from this turn-wide default.
    ALL = "all"


@dataclass(slots=True, kw_only=True)
class ToolInvocation:
    session: Session
    step_context: StepContext
    turn: TurnContext = field(init=False)
    cancellation_token: Event
    tracker: object
    call_id: str
    tool_name: ToolName
    source: InvocationSource
    payload: ToolPayload = field(repr=False)
    native_call: object | None = field(default=None, repr=False)
    environments: ToolEnvironments = ToolEnvironments.ALL

    def __post_init__(self) -> None:
        self.turn = self.step_context.turn


class FunctionCallError(Exception):
    """A tool-call failure before conversion to a model result."""


class RespondToModel(FunctionCallError):
    """The caller may return this failure as a tool result."""
