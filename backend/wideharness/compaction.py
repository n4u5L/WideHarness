"""Enforce sampling budgets without splitting persisted tool call/result groups."""

import asyncio
from bisect import bisect_right
from contextlib import aclosing
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .conversation_codec import encode_item
from .file_tools import ImageToolResult, load_image
from .history import history_for_sampling
from .model_adapters._common import ModelAdapter, estimated_input_tokens
from .model_adapters._sse import ModelAPIError, sampling_retry_delay
from .model_client import (
    AssistantMessage, Completed, ConversationItem, ModelClientSession, ModelResponseEnd,
    OutputItemDone, RetryableSamplingError, SamplingRequest, ToolOutput, TurnInterrupted, UserMessage,
)
from .model_info import InputModality
from .session import Session
from .tool_types import RespondToModel, ToolCall


SUMMARY_PREFIX = "Summary of the earlier conversation:\n\n"
_SUMMARY_REQUEST = UserMessage(
    "Summarize the preceding conversation for the model that will continue this task. "
    "Preserve the user's objectives and constraints, decisions, files changed, commands and "
    "their verified results, unresolved risks, and next steps. Distinguish confirmed tool "
    "results from outcomes that were not recorded. Do not perform actions, answer the "
    "original task, or reproduce project instruction files. Return only the summary."
)


class ContextBudgetError(RuntimeError):
    """No supported projection fits the active model's usable input budget."""


class ImageInputError(ValueError):
    """A saved chat image could not be prepared for the provider."""


async def _prepare_images(
    records: tuple[tuple[int, ConversationItem], ...], request: SamplingRequest,
) -> tuple[tuple[int, ConversationItem], ...]:
    if InputModality.IMAGE not in (request.model_info.input_modalities or ()):
        return records
    images: dict[str, ImageToolResult] = {}
    prepared: list[tuple[int, ConversationItem]] = []
    for seq, item in records:
        if isinstance(item, UserMessage) and item.image_paths:
            for name in item.image_paths:
                if name not in images:
                    path = Path(name)
                    try:
                        if path.is_symlink():
                            raise ImageInputError("聊天图片链接已失效")
                        images[name] = await asyncio.to_thread(load_image, path, original=False)
                    except (OSError, RespondToModel) as error:
                        raise ImageInputError("无法读取聊天图片，请重新导入图片") from error
            item = replace(item, images=tuple(images[name] for name in item.image_paths))
        prepared.append((seq, item))
    return tuple(prepared)


@dataclass(frozen=True, slots=True)
class _Budget:
    hard: int | None
    soft: int | None
    output: int | None


def _budget(request: SamplingRequest, client: ModelClientSession, rejected_limit: int | None) -> _Budget:
    model = request.model_info
    window = model.context_window_tokens
    output = client.output_limit(request) if isinstance(client, ModelAdapter) else model.max_output_tokens
    hard = model.max_input_tokens
    if window is not None:
        if output is None or output >= window:
            output = min(4096, max(1, window // 10))
        usable = window - output
        hard = min(hard, usable) if hard is not None else usable
    if rejected_limit is not None:
        hard = min(hard, rejected_limit) if hard is not None else rejected_limit
    if hard is not None and hard <= 0:
        raise ContextBudgetError("the model's context window leaves no input budget")
    soft = model.auto_compact_token_limit
    if hard is not None:
        trigger = max(1, hard * 9 // 10)
        soft = trigger if soft is None else min(soft, trigger)
    return _Budget(hard, soft, output)


def measure_request(request: SamplingRequest, client: ModelClientSession) -> int:
    if isinstance(client, ModelAdapter):
        return client.measure_input(request)
    return estimated_input_tokens({
        "input": [encode_item(item) for item in request.history],
        "tools": [asdict(tool) for tool in request.tools],
    })


def _project(records: tuple[tuple[int, ConversationItem], ...], instructions: str) -> tuple[ConversationItem, ...]:
    return history_for_sampling(tuple(item for _, item in records), project_instructions=instructions)


def _cuts(records: tuple[tuple[int, ConversationItem], ...], boundary: int) -> list[int]:
    return [
        index for index, (_, item) in enumerate(records) if index and records[index - 1][0] > boundary
        and not isinstance(item, ToolOutput)
        and (isinstance(item, (UserMessage, TurnInterrupted))
             or isinstance(records[index - 1][1], (ModelResponseEnd, ToolOutput)))
    ]


async def _summarize(request: SamplingRequest, client: ModelClientSession, max_retries: int) -> str:
    for attempt in range(max_retries + 1):
        text = []
        try:
            async with aclosing(client.stream(request)) as stream:
                async for event in stream:
                    if isinstance(event, Completed):
                        summary = "\n".join(text).strip()
                        if summary and event.end_turn is not False:
                            return SUMMARY_PREFIX + summary
                        raise ContextBudgetError("the model did not return a compaction summary")
                    if isinstance(event, OutputItemDone):
                        if isinstance(event.item, ToolCall):
                            raise ContextBudgetError("the compaction model attempted a tool call")
                        if isinstance(event.item, AssistantMessage) and event.item.is_final_answer:
                            text.append(event.item.text)
            raise ModelAPIError("compaction stream closed before completion", kind="incomplete")
        except (ModelAPIError, RetryableSamplingError) as error:
            delay = sampling_retry_delay(error, attempt)
            if delay is None or attempt == max_retries:
                raise
            await asyncio.sleep(delay)
    raise AssertionError("compaction retry loop exhausted")


async def prepare_request(
    session: Session, client: ModelClientSession, request: SamplingRequest, *, instructions: str,
    cancellation_token: asyncio.Event, max_retries: int, rejected_limit: int | None = None,
) -> SamplingRequest:
    budget = _budget(request, client, rejected_limit)
    request = replace(request, max_output_tokens=budget.output)
    while True:
        if cancellation_token.is_set():
            raise asyncio.CancelledError
        boundary, records = session.sampling_history()
        records = await _prepare_images(records, request)
        projected = replace(request, history=_project(records, instructions))
        if budget.soft is None:
            if budget.hard is not None and (tokens := measure_request(projected, client)) > budget.hard:
                raise ContextBudgetError(f"estimated model input of {tokens} tokens exceeds the {budget.hard}-token budget")
            return projected
        tokens = measure_request(projected, client)
        if tokens <= budget.soft:
            return projected

        hard = budget.hard
        over_hard = hard is not None and tokens > hard
        last_user_index = next(
            (index for index in range(len(records) - 1, -1, -1)
             if records[index][0] and isinstance(records[index][1], UserMessage)),
            None,
        )
        cuts = _cuts(records, boundary)
        if over_hard and records and records[-1][0] > boundary:
            if last_user_index != len(records) - 1:
                cuts.append(len(records))

        def summarization_request(cut: int) -> SamplingRequest:
            prefix = _project(records[:cut], instructions)
            limit = min(1024, max(1, (hard or budget.soft) // 8))
            if budget.output is not None:
                limit = min(limit, budget.output)
            return replace(
                request, history=(*prefix, _SUMMARY_REQUEST), tools=(), compaction=True,
                max_output_tokens=limit,
            )

        summary_input_limit = hard or budget.soft
        def measure_prefix(cut: int) -> int:
            return measure_request(summarization_request(cut), client)

        fitting = bisect_right(cuts, summary_input_limit, key=measure_prefix)
        if last_user_index is not None:
            before_user = bisect_right(cuts, last_user_index, hi=fitting)
            if before_user:
                fitting = before_user
        while fitting:
            cut = cuts[fitting - 1]
            if cut == len(records) and fitting > 1:
                fitting -= 1
                cut = cuts[fitting - 1]
            summary_request = summarization_request(cut)
            if measure_request(summary_request, client) > summary_input_limit:
                fitting -= 1
                continue
            try:
                summary = await _summarize(summary_request, client, max_retries)
            except ModelAPIError as error:
                if not error.context_window_exceeded:
                    raise
                fitting -= 1
                continue
            if cancellation_token.is_set():
                raise asyncio.CancelledError
            retained = records[last_user_index] if last_user_index is not None and last_user_index < cut else None
            suffix = (*((retained,) if retained is not None else ()), *records[cut:])
            candidate = replace(request, history=_project(((0, UserMessage(summary)), *suffix), instructions))
            if measure_request(candidate, client) < tokens:
                session.install_compaction(records[cut - 1][0], retained[0] if retained else None, summary)
                break
            fitting = 0
        if fitting:
            continue
        if over_hard:
            raise ContextBudgetError(f"unable to reduce estimated model input from {tokens} to {hard} tokens")
        return projected
