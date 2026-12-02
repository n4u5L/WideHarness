"""Tool values shared by model adapters, storage and execution."""

from __future__ import annotations

from asyncio import Event
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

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


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolBinding:
    specification: ToolSpecification
    execute: Callable[[ToolInvocation], Awaitable[object]]
    parallel: bool = False
    requires_native_review: bool = False


class RespondToModel(Exception):
    """The caller may return this failure as a tool result."""
