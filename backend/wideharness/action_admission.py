"""Review and track external actions on the backend owner loop."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .tool_types import RespondToModel, ToolEffectUnknown, ToolFailureKind


@dataclass(frozen=True, slots=True, kw_only=True)
class ActionReview:
    thread_id: str
    turn_id: str
    call_id: str
    delivery_id: str | None
    name: str
    namespace: str | None
    environment_id: str | None
    cwd: str | None
    arguments: dict[str, Any]


ReviewAction = Callable[[ActionReview], Awaitable[bool]]


class ActionGate:
    """Fence tools sharing this backend's resources after an interrupted action."""

    MAX_PARALLEL_ACTIONS = 4

    def __init__(self) -> None:
        self._actions: dict[asyncio.Task, tuple[asyncio.Event, bool]] = {}
        self._changed = asyncio.Event()
        self._unsettled = False

    def check(self, cancellation: asyncio.Event) -> None:
        if cancellation.is_set():
            raise asyncio.CancelledError
        if self._unsettled or any(token.is_set() for token, _ in self._actions.values()):
            raise RespondToModel(
                "an earlier external action may still be running in this backend",
                ToolFailureKind.ACTION_CONFLICT,
            )

    async def admit(self, task: asyncio.Task, cancellation: asyncio.Event, *, parallel: bool) -> None:
        while True:
            self.check(cancellation)
            if not self._actions or (
                parallel and len(self._actions) < self.MAX_PARALLEL_ACTIONS
                and all(independent for _, independent in self._actions.values())
            ):
                self.track(task, cancellation, parallel=parallel)
                return
            await self._changed.wait()

    def notify_change(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def track(self, task: asyncio.Task, cancellation: asyncio.Event, *, parallel: bool = False) -> None:
        self._actions[task] = cancellation, parallel
        task.add_done_callback(self._finish)
        if cancellation.is_set():
            self.notify_change()

    def _finish(self, task: asyncio.Task) -> None:
        del self._actions[task]
        if task.cancelled():
            self._unsettled = True
        else:
            error = task.exception()
            if isinstance(error, ToolEffectUnknown):
                self._unsettled |= error.may_still_run
            elif error is not None:
                self._unsettled = True
        self.notify_change()
