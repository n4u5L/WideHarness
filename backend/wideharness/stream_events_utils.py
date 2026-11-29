"""Turn completed model items into assistant text or pending tool work."""

import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass

from .model_client import (
    AssistantMessage, ConversationItem, ModelOutputItem, ModelResponseEnd,
    ToolFailureKind, ToolOutput, TurnInterrupted, UserMessage,
)
from .parallel import ToolCallRuntime, ToolWork
from .session import Session
from .tool_name import ToolName
from .tool_router import ToolCall


@dataclass(frozen=True, slots=True, kw_only=True)
class OutputItemResult:
    last_agent_message: AssistantMessage | None = None
    tool_work: ToolWork | None = None


def handle_output_item_done(
    session: Session,
    item: ModelOutputItem,
    tool_runtime: ToolCallRuntime,
    cancellation_token: asyncio.Event,
    *,
    dispatch_tool: bool = True,
) -> OutputItemResult:
    session.record_conversation_items((item,))
    if isinstance(item, ToolCall):
        return OutputItemResult(
            tool_work=tool_runtime.start_tool_call(item, cancellation_token, dispatch=dispatch_tool),
        )
    if isinstance(item, AssistantMessage) and (item.message_id is not None or item.text.strip()):
        return OutputItemResult(last_agent_message=item)
    return OutputItemResult()


def history_for_sampling(history: tuple[ConversationItem, ...]) -> tuple[ConversationItem, ...]:
    """Pair each response's calls and results in order, including older incomplete history."""
    prompt: list[ConversationItem] = []
    calls: list[ToolCall] = []
    outputs: dict[tuple[str | None, str, ToolName], deque[ToolOutput]] = defaultdict(deque)
    response_ended = False

    def append_outputs() -> None:
        for call in calls:
            matches = outputs.get((call.delivery_id, call.call_id, call.tool_name))
            output = matches.popleft() if matches else ToolCallRuntime.failure_response(
                call, "tool result was not recorded", ToolFailureKind.MISSING,
            )
            prompt.append(output)
        calls.clear()
        outputs.clear()

    for item in history:
        if isinstance(item, ToolOutput):
            if calls:
                outputs[(item.delivery_id, item.call_id, item.tool_name)].append(item)
            response_ended = True
            continue
        if response_ended or isinstance(item, (UserMessage, TurnInterrupted)):
            append_outputs()
        if isinstance(item, ToolCall):
            calls.append(item)
        prompt.append(item)
        response_ended = isinstance(item, ModelResponseEnd)
    append_outputs()
    return tuple(prompt)
