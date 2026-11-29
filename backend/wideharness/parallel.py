"""Dispatch a step's tool calls through a shared/exclusive execution gate."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .model_client import ToolCallFailure, ToolFailureKind, ToolOutput
from .session import Session
from .tool_context import RespondToModel
from .tool_router import ToolCall

if TYPE_CHECKING:
    from .turn import SamplingStepContext


@dataclass(frozen=True, slots=True)
class ToolWork:
    call: ToolCall
    task: asyncio.Future[ToolOutput]
    started: asyncio.Event


class ToolCallRuntime:
    """Parallel-capable tools overlap; an exclusive call blocks later admissions."""

    def __init__(self, session: Session, step_context: SamplingStepContext, /) -> None:
        self._session = session
        self._step_context = step_context
        self._admission = asyncio.Lock()
        self._parallel_idle = asyncio.Event()
        self._parallel_idle.set()
        self._active_parallel = 0

    def start_tool_call(self, call: ToolCall, token: asyncio.Event, *, dispatch: bool = True) -> ToolWork:
        started = asyncio.Event()
        if dispatch and not token.is_set():
            task = asyncio.create_task(self.handle_tool_call(call, token, started=started))
        else:
            task = asyncio.get_running_loop().create_future()
            task.set_result(self.failure_response(call, "aborted before dispatch", ToolFailureKind.NOT_STARTED))
        return ToolWork(call, task, started)

    async def handle_tool_call(
        self, call: ToolCall, token: asyncio.Event, *, started: asyncio.Event | None = None,
    ) -> ToolOutput:
        try:
            async with self._admission:
                if not self._step_context.tool_router.tool_supports_parallel(call):
                    await self._parallel_idle.wait()
                    return await self._dispatch(call, token, started)
                self._active_parallel += 1
                self._parallel_idle.clear()
            try:
                return await self._dispatch(call, token, started)
            finally:
                self._active_parallel -= 1
                if self._active_parallel == 0:
                    self._parallel_idle.set()
        except RespondToModel as error:
            return self.failure_response(call, str(error))

    async def _dispatch(
        self, call: ToolCall, token: asyncio.Event, started: asyncio.Event | None,
    ) -> ToolOutput:
        if token.is_set():
            raise asyncio.CancelledError
        if started is not None:
            started.set()
        router = self._step_context.tool_router
        result = await router.dispatch_tool_call_with_code_mode_result(
            self._session, self._step_context, token, None, call, call.direct_source()
        )
        if result.call_id != call.call_id:
            raise RuntimeError("tool dispatch returned a mismatched call ID")
        return ToolOutput(
            call_id=call.call_id, tool_name=call.tool_name, result=result.result,
            delivery_id=call.delivery_id,
        )

    @staticmethod
    def failure_response(
        call: ToolCall, message: str, kind: ToolFailureKind = ToolFailureKind.REJECTED,
    ) -> ToolOutput:
        return ToolOutput(
            call_id=call.call_id, tool_name=call.tool_name, result=ToolCallFailure(message, kind),
            delivery_id=call.delivery_id,
        )
