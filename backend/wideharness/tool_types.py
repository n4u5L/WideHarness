"""Tool values shared by model adapters, storage and execution."""

from __future__ import annotations

import json
from asyncio import Event
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from enum import Enum
from threading import Event as ThreadEvent
from typing import TYPE_CHECKING, Any, Never

from .tool_name import ToolName

if TYPE_CHECKING:
    from .sampling import SamplingStep
    from .session import Session


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolSpecification:
    """The model-facing function contract. Parameters is JSON Schema text."""

    name: ToolName
    description: str
    parameters: str
    freeform_grammar: str | None = None
    strict_parameters: bool = False
    output_schema: str | None = None
    accepts_shell_batch: bool = False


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


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolCall:
    tool_name: ToolName
    call_id: str
    payload: ToolPayload = field(repr=False)
    plaintext_arguments: bool = field(default=False, repr=False)
    native_call: object | None = field(default=None, repr=False)
    delivery_id: str | None = None
    continuation_state: object | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolInvocation:
    session: Session
    step: SamplingStep
    cancellation_token: Event
    call: ToolCall
    admit: Callable[[str | None, str | None, dict[str, Any]], Awaitable[None]]
    check_admission: Callable[[], None]
    stop_event: ThreadEvent | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolBinding:
    specification: ToolSpecification
    execute: Callable[[ToolInvocation], Awaitable[object]]
    parallel: bool = False
    requires_native_review: bool = False
    validates_before_admission: bool = False
    settles_on_stop: bool = False


class ToolFailureKind(Enum):
    REJECTED = "rejected"
    UNKNOWN_TOOL = "unknown_tool"
    INVALID_ARGUMENTS = "invalid_arguments"
    POLICY_DENIED = "policy_denied"
    RESTRICTION_UNAVAILABLE = "restriction_unavailable"
    APPROVAL_DENIED = "approval_denied"
    ACTION_CONFLICT = "action_conflict"
    NOT_STARTED = "not_started"
    INTERRUPTED = "interrupted"
    FAILED = "failed"
    EFFECT_UNKNOWN = "effect_unknown"
    MISSING = "missing"


class RespondToModel(Exception):
    """The caller may return this failure as a tool result."""

    def __init__(self, message: str, kind: ToolFailureKind = ToolFailureKind.INVALID_ARGUMENTS) -> None:
        super().__init__(message)
        self.kind = kind


class ToolEffectUnknown(RuntimeError):
    """Execution began, but the effect could not be verified."""

    def __init__(self, message: str, *, may_still_run: bool = True, result: object | None = None) -> None:
        super().__init__(message)
        self.may_still_run = may_still_run
        self.result = result


def function_arguments(invocation: ToolInvocation, allowed_fields: Collection[str]) -> dict[str, Any]:
    payload = invocation.call.payload
    if not isinstance(payload, FunctionToolPayload):
        raise RespondToModel("expected JSON function arguments")
    try:
        values = json.loads(payload.arguments, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (TypeError, ValueError, RecursionError) as error:
        raise RespondToModel(f"invalid JSON function arguments: {error}") from error
    if not isinstance(values, dict):
        raise RespondToModel("function arguments must be a JSON object")
    unknown = values.keys() - allowed_fields
    if unknown:
        raise RespondToModel(f"unknown function arguments: {', '.join(sorted(unknown))}")
    return values


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> Never:
    raise ValueError(f"invalid JSON constant {value}")
