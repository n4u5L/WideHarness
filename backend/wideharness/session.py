"""Conversation state shared across turns in the Python backend."""

from __future__ import annotations

from asyncio import Event
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import PurePath
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .action_admission import ActionGate, ReviewAction
from .environment_selection import ThreadEnvironments, TurnEnvironmentRequest, TurnEnvironmentSnapshot
from .process_manager import UnifiedExecProcessManager
from .tool_policy import ToolPolicy

if TYPE_CHECKING:
    from .model_client import AssistantTextUpdate, ConversationItem, UserMessage
    from .model_info import ModelInfo
    from .thread_store import ThreadStore
    from .turn_context import TurnContext


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelSelection:
    """Identify a model within one configured connection."""

    connection_id: str
    model_id: str

    def __post_init__(self) -> None:
        for name, value in (
            ("connection_id", self.connection_id),
            ("model_id", self.model_id),
        ):
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")
            if not value.strip():
                raise ValueError(f"{name} must not be blank")


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentControl:
    """The identity and action gate shared by a root thread and its descendants."""

    session_id: str
    action_gate: ActionGate = field(default_factory=ActionGate, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.session_id, str):
            raise TypeError("session_id must be a string")
        if not self.session_id.strip():
            raise ValueError("session_id must not be blank")


class ActiveTurn:
    """Mutable settings and input for the next step of an admitted turn."""

    def __init__(self, turn: TurnContext, tool_policy: ToolPolicy) -> None:
        self.context = turn
        self.model_selection = turn.model_selection
        self.model_info = turn.model_info
        self.tool_policy = tool_policy
        self.environments = ThreadEnvironments(initial_active=turn.initial_environments)
        self.input_ready = Event()
        self.assistant_id = turn.sub_id
        self._pending_input: list[UserMessage] = []

    def queue_input(self, message: UserMessage) -> None:
        self._pending_input.append(message)
        self.input_ready.set()

    def pending_input(self) -> tuple[UserMessage, ...]:
        return tuple(self._pending_input)

    def clear_pending_input(self) -> None:
        self._pending_input.clear()
        self.input_ready.clear()


class Session:
    """One conversation thread owned by the backend event loop.

    Each thread has its own runtime state. The agent control supplies the
    identity and action gate for the root thread and its descendants.

    A turn can hold an ordinary reference to the selected model. Selecting
    another model replaces that reference for future turns. The working
    directory is the default for tool execution under Termux permissions.
    The tool policy is captured when the thread starts.
    """

    __slots__ = (
        "_thread_id",
        "_agent_control",
        "_working_directory",
        "_selected_model",
        "_environments",
        "_tool_policy",
        "_unified_exec_manager",
        "_store",
        "_history_cache",
        "_last_history_seq",
        "_active_turn",
        "_on_conversation_item",
        "_on_response_end",
        "_on_assistant_text",
        "review_action",
    )

    def __init__(
        self,
        *,
        thread_id: str,
        agent_control: AgentControl,
        working_directory: PurePath,
        store: ThreadStore,
        selected_model: ModelSelection | None = None,
        tool_policy: ToolPolicy | None = None,
        on_conversation_item: Callable[[ConversationItem, str], None] | None = None,
        on_response_end: Callable[[ConversationItem, str, int], None] | None = None,
        on_assistant_text: Callable[[AssistantTextUpdate, str], None] | None = None,
        review_action: ReviewAction | None = None,
    ) -> None:
        if not isinstance(thread_id, str):
            raise TypeError("thread_id must be a string")
        if not thread_id.strip():
            raise ValueError("thread_id must not be blank")
        if not isinstance(agent_control, AgentControl):
            raise TypeError("agent_control must be an AgentControl")
        if not isinstance(working_directory, PurePath):
            raise TypeError("working_directory must be a path")
        if not working_directory.is_absolute():
            raise ValueError("working_directory must be absolute")
        if tool_policy is not None and not isinstance(tool_policy, ToolPolicy):
            raise TypeError("tool_policy must be a ToolPolicy or None")

        self._thread_id = thread_id
        self._agent_control = agent_control
        self._working_directory = working_directory
        self._environments = ThreadEnvironments()
        self._tool_policy = tool_policy if tool_policy is not None else ToolPolicy()
        self._unified_exec_manager = UnifiedExecProcessManager(allocate_terminal_id=store.allocate_terminal_id)
        self._store = store
        self._history_cache: list[tuple[int, ConversationItem]] = []
        self._last_history_seq = 0
        self._active_turn: ActiveTurn | None = None
        self._on_conversation_item = on_conversation_item
        self._on_response_end = on_response_end
        self._on_assistant_text = on_assistant_text
        self.review_action = review_action
        self.select_model(selected_model)

    @property
    def thread_id(self) -> str:
        return self._thread_id

    @property
    def agent_control(self) -> AgentControl:
        return self._agent_control

    @property
    def action_gate(self) -> ActionGate:
        return self._agent_control.action_gate

    @property
    def session_id(self) -> str:
        return self._agent_control.session_id

    @property
    def working_directory(self) -> PurePath:
        return self._working_directory

    @property
    def tool_policy(self) -> ToolPolicy:
        return self._tool_policy

    @property
    def unified_exec_manager(self) -> UnifiedExecProcessManager:
        return self._unified_exec_manager

    @property
    def selected_model(self) -> ModelSelection | None:
        return self._selected_model

    def select_model(self, selection: ModelSelection | None) -> None:
        """Set the default model selection for future turns."""
        if selection is not None and not isinstance(selection, ModelSelection):
            raise TypeError("selection must be a ModelSelection or None")
        self._selected_model = selection

    @property
    def turn_environments(self) -> ThreadEnvironments:
        return self._environments

    def select_environments(self, environments: tuple[TurnEnvironmentRequest, ...]) -> None:
        """Set the execution environments for future turns."""
        self._environments.set_thread_defaults(environments)

    def capture_environments(self) -> TurnEnvironmentSnapshot:
        return self._environments.snapshot_now().retain_startup()

    def select_turn_environments(
        self, sub_id: str, environments: tuple[TurnEnvironmentRequest, ...],
    ) -> None:
        """Set the environment selections for subsequent steps of this turn."""
        self._require_active_turn(sub_id).environments.set_next_step_selections(environments)

    def select_turn_model(self, sub_id: str, selection: ModelSelection, model_info: ModelInfo) -> None:
        """Set this turn's next model as one update with its capability snapshot."""
        from .model_info import ModelInfo

        turn = self._require_active_turn(sub_id)
        if not isinstance(selection, ModelSelection) or not isinstance(model_info, ModelInfo):
            raise TypeError("expected a model selection and its model information")
        if model_info.model_id != selection.model_id:
            raise ValueError("model_info must describe the selected model ID")
        turn.model_selection = selection
        turn.model_info = model_info

    def select_turn_tool_policy(self, sub_id: str, policy: ToolPolicy) -> None:
        """Set the tool policy for subsequent sampling steps of this turn."""
        if not isinstance(policy, ToolPolicy):
            raise TypeError("expected a tool policy")
        self._require_active_turn(sub_id).tool_policy = policy

    def accepts_turn_input(self, sub_id: str) -> bool:
        turn = self._active_turn
        return turn is not None and turn.context.sub_id == sub_id

    def steer_turn(self, sub_id: str, message: UserMessage, *, follow_up: tuple[str, str] | None = None) -> bool:
        """Queue user input for the active turn even during tool execution."""
        from .model_client import UserMessage

        if not isinstance(message, UserMessage):
            raise TypeError("expected a user message")
        turn = self._active_turn
        if turn is None or turn.context.sub_id != sub_id:
            return False
        if message.message_id is None:
            message = replace(message, message_id=uuid4().hex)
        if message.message_id == turn.assistant_id:
            raise ValueError("message ID belongs to the active assistant message")
        if self._store.queue_input(self.thread_id, sub_id, message, follow_up=follow_up):
            turn.queue_input(message)
        return True

    def _require_active_turn(self, sub_id: str) -> ActiveTurn:
        turn = self._active_turn
        if turn is None or turn.context.sub_id != sub_id:
            raise ValueError("turn is not active on this thread")
        return turn

    @asynccontextmanager
    async def turn_scope(self, turn: TurnContext) -> AsyncIterator[ActiveTurn]:
        """Admit one turn to the thread transcript on the owner loop."""
        if self._active_turn is not None:
            raise ValueError("thread already has an active turn")
        active_turn = ActiveTurn(turn, self.tool_policy)
        self._active_turn = active_turn
        try:
            yield active_turn
        finally:
            try:
                if active_turn.pending_input():
                    discarded = self._store.discard_unapplied_follow_ups(self.thread_id, turn.sub_id)
                    self.deliver_pending_input(active_turn, discarded=discarded)
            finally:
                self._active_turn = None

    def clone_history(self) -> tuple[ConversationItem, ...]:
        self._refresh_history()
        return tuple(item for _, item in self._history_cache)

    def history_position(self) -> int:
        self._refresh_history()
        return self._last_history_seq

    def _refresh_history(self) -> None:
        for seq, item in self._store.history_since(self.thread_id, self._last_history_seq):
            self._history_cache.append((seq, item))
            self._last_history_seq = seq

    def sampling_history(self) -> tuple[int, tuple[tuple[int, ConversationItem], ...]]:
        from .model_client import UserMessage

        self._refresh_history()
        checkpoint = self._store.latest_compaction(self.thread_id)
        if checkpoint is None:
            return 0, tuple(self._history_cache)
        through_seq, retained_user_seq, summary = checkpoint
        retained = tuple(
            (seq, item) for seq, item in self._history_cache if seq > through_seq or seq == retained_user_seq
        )
        return through_seq, ((0, UserMessage(summary)), *retained)

    def install_compaction(self, through_seq: int, retained_user_seq: int | None, summary: str) -> None:
        if self._active_turn is None:
            raise RuntimeError("compaction requires an active turn")
        self._store.save_compaction(self.thread_id, through_seq, retained_user_seq, summary)

    def invalidate_history(self) -> None:
        self._history_cache.clear()
        self._last_history_seq = 0

    def record_sampling_step(self, sub_id: str, context: dict[str, Any]) -> None:
        self._store.record_sampling_step(self.thread_id, sub_id, context)

    def publish_assistant_text(self, update: AssistantTextUpdate) -> None:
        turn = self._active_turn
        if self._on_assistant_text is not None and turn is not None:
            self._on_assistant_text(update, turn.assistant_id)

    def deliver_pending_input(self, turn: ActiveTurn, *, discarded: set[str] | None = None) -> None:
        pending = turn.pending_input()
        if discarded:
            pending = tuple(message for message in pending if message.message_id not in discarded)
        if pending:
            self.record_conversation_items(pending)
            turn.assistant_id = uuid4().hex
        turn.clear_pending_input()

    def record_conversation_items(self, items: Iterable[ConversationItem], *, publish: bool = True) -> None:
        items = tuple(items)
        if not items:
            return
        turn = self._active_turn
        if turn is None:
            raise RuntimeError("conversation items require an active turn")
        from .model_client import ModelResponseEnd

        sequences = self._store.append(self.thread_id, turn.context.sub_id, items, assistant_id=turn.assistant_id)
        if publish:
            for item, seq in zip(items, sequences, strict=True):
                if isinstance(item, ModelResponseEnd) and self._on_response_end is not None and seq is not None:
                    self._on_response_end(item, turn.assistant_id, seq)
                else:
                    self.publish_conversation_items((item,))

    def publish_conversation_items(self, items: Iterable[ConversationItem]) -> None:
        turn = self._active_turn
        observer = self._on_conversation_item
        if observer is not None and turn is not None:
            for item in items:
                observer(item, turn.assistant_id)
