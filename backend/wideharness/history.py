"""Project durable history into model input without changing the stored transcript."""

from collections import defaultdict, deque

from .model_client import (
    ConversationItem, ModelResponseEnd, ToolCallFailure, ToolFailureKind, ToolOutput,
    TurnInterrupted, UserMessage, tool_output,
)
from .tool_name import ToolName
from .tool_types import ToolCall


def history_for_sampling(
    history: tuple[ConversationItem, ...], *, project_instructions: str = "",
) -> tuple[ConversationItem, ...]:
    """Pair each response's calls and results in order, including older incomplete history."""
    prompt: list[ConversationItem] = []
    calls: list[ToolCall] = []
    outputs: dict[tuple[str | None, str, ToolName], deque[ToolOutput]] = defaultdict(deque)
    response_ended = False

    def append_outputs() -> None:
        for call in calls:
            matches = outputs.get((call.delivery_id, call.call_id, call.tool_name))
            output = matches.popleft() if matches else tool_output(call, ToolCallFailure(
                "tool result was not recorded; execution and side effects are unknown", ToolFailureKind.MISSING,
            ))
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
    if project_instructions:
        before = next(
            (index for index in range(len(prompt) - 1, -1, -1) if isinstance(prompt[index], UserMessage)),
            len(prompt),
        )
        prompt.insert(before, UserMessage(project_instructions))
    return tuple(prompt)
