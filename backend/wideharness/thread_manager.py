"""Create and index conversation threads on the backend event loop."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from .action_admission import ActionGate, ReviewAction
from .session import AgentControl, ModelSelection, Session
from .tool_policy import ToolPolicy

if TYPE_CHECKING:
    from .model_client import AssistantTextUpdate, ConversationItem
    from .thread_store import ThreadStore


class ThreadManager:
    """Own live threads and share an agent control within each session."""

    def __init__(self, store: ThreadStore, review_action: ReviewAction | None = None) -> None:
        self._store = store
        self._action_gate = ActionGate()
        self._review_action = review_action
        self._threads: dict[str, Session] = {}

    def __iter__(self) -> Iterator[Session]:
        return iter(self._threads.values())

    def start_thread(
        self,
        *,
        thread_id: str,
        working_directory: PurePosixPath,
        selected_model: ModelSelection | None = None,
        parent_thread_id: str | None = None,
        tool_policy: ToolPolicy | None = None,
        on_conversation_item: Callable[[ConversationItem, str], None] | None = None,
        on_response_end: Callable[[ConversationItem, str, int], None] | None = None,
        on_assistant_text: Callable[[AssistantTextUpdate, str], None] | None = None,
    ) -> Session:
        """Start a root thread or a child with its own startup policy."""
        if parent_thread_id is None:
            agent_control = AgentControl(session_id=thread_id)
        else:
            agent_control = self.get_thread(parent_thread_id).agent_control

        thread = Session(
            thread_id=thread_id,
            agent_control=agent_control,
            working_directory=working_directory,
            store=self._store,
            selected_model=selected_model,
            tool_policy=tool_policy,
            on_conversation_item=on_conversation_item,
            on_response_end=on_response_end,
            on_assistant_text=on_assistant_text,
            action_gate=self._action_gate,
            review_action=self._review_action,
        )
        if thread.thread_id in self._threads:
            raise ValueError(f"thread {thread.thread_id!r} is already registered")

        self._threads[thread.thread_id] = thread
        return thread

    def get_thread(self, thread_id: str) -> Session:
        return self._threads[thread_id]

    def remove_thread(self, thread_id: str) -> Session | None:
        return self._threads.pop(thread_id, None)
