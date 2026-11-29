"""Route already-decoded tool calls against a finalized request plan."""

from asyncio import Event
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Protocol, Self, assert_never

from .session import Session
from .tool_context import (
    CodeModeToolCallSource,
    CustomToolPayload,
    FunctionToolPayload,
    InvocationSource,
    PatchOperationPayload,
    ShellBatchPayload,
    RespondToModel,
    StepContext,
    ToolCallSource,
    ToolInvocation,
    ToolPayload,
    ToolSearchPayload,
)
from .tool_name import ToolName
from .tool_registry import (
    AnyToolResult,
    RegisteredTool,
    ToolArgumentDiffConsumer,
    ToolDispatchRegistry,
    ToolExposure,
)


class ToolMode(Enum):
    DIRECT = "direct"
    CODE_MODE = "code_mode"
    CODE_MODE_ONLY = "code_mode_only"


_PLAINTEXT_MESSAGE_TOOLS = frozenset(
    ToolName(namespace="collaboration", name=name)
    for name in ("spawn_agent", "send_message", "followup_task")
)
_EXEC_COMMAND = ToolName(name="exec_command")
_WRITE_STDIN = ToolName(name="write_stdin")
_SEND_MESSAGE_TO_USER_ASYNC = ToolName(name="send_message_to_user_async")


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolCall:
    tool_name: ToolName
    call_id: str
    payload: ToolPayload = field(repr=False)
    # Set by the adapter only when it recognizes explicit plaintext arguments.
    plaintext_arguments: bool = field(default=False, repr=False)
    # Opaque evidence supplied only when the registered tool requires native review.
    native_call: object | None = field(default=None, repr=False)
    # Stable across redeliveries. The provider's call_id is used for tool results.
    delivery_id: str | None = None
    continuation_state: object | None = field(default=None, repr=False, compare=False)

    def direct_source(self) -> ToolCallSource:
        if self.plaintext_arguments and self.tool_name in _PLAINTEXT_MESSAGE_TOOLS:
            return ToolCallSource.DIRECT_PLAINTEXT_MESSAGE
        return ToolCallSource.DIRECT


def tool_log_payload(payload: ToolPayload, source: InvocationSource) -> str:
    if source is ToolCallSource.DIRECT_PLAINTEXT_MESSAGE:
        return "[plaintext arguments]"
    match payload:
        case FunctionToolPayload(arguments=arguments):
            return arguments
        case ToolSearchPayload(query=query):
            return query
        case CustomToolPayload(input=text):
            return text
        case PatchOperationPayload():
            return "[structured patch operation]"
        case ShellBatchPayload():
            return "[shell command batch]"
    assert_never(payload)


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolRouter:
    _registry: ToolDispatchRegistry
    _tool_mode: ToolMode
    _code_mode_tool_names: Mapping[str, ToolName]
    _exposed_tool_names: frozenset[ToolName]
    _can_manage_children: bool

    @classmethod
    def from_parts(
        cls,
        *,
        registry: ToolDispatchRegistry,
        model_reachable_tool_names: Iterable[ToolName],
        tool_mode: ToolMode,
        code_mode_tool_names: Mapping[str, ToolName],
        child_management_tools: Iterable[ToolName],
    ) -> Self:
        """Use the request presentation's direct and deferred internal names.

        Deferred names belong here only when the request has a discovery route
        for them. The separate code-mode mapping already contains only winners.
        """
        nested = MappingProxyType(dict(sorted(code_mode_tool_names.items())))
        exposed = frozenset(model_reachable_tool_names).union(nested.values())
        required = frozenset(child_management_tools)
        return cls(
            _registry=registry,
            _tool_mode=tool_mode,
            _code_mode_tool_names=nested,
            _exposed_tool_names=exposed,
            _can_manage_children=bool(required) and required <= exposed,
        )

    def tool_mode(self) -> ToolMode:
        return self._tool_mode

    def requires_code_mode_worker(self) -> bool:
        return self._tool_mode in (ToolMode.CODE_MODE, ToolMode.CODE_MODE_ONLY)

    def code_mode_tool_names(self) -> Mapping[str, ToolName]:
        return self._code_mode_tool_names

    def has_terminal_controls(self) -> bool:
        return self.exposes_tool(_EXEC_COMMAND) and self.exposes_tool(_WRITE_STDIN)

    def can_manage_children(self) -> bool:
        return self._can_manage_children

    def exposes_tool(self, name: ToolName) -> bool:
        return name in self._exposed_tool_names

    def create_diff_consumer(self, tool_name: ToolName) -> ToolArgumentDiffConsumer | None:
        return self._registry.create_diff_consumer(tool_name)

    def tool_supports_parallel(self, call: ToolCall) -> bool:
        return self._registry.supports_parallel_tool_calls(call.tool_name) is True

    def registered_tool(self, tool_name: ToolName) -> RegisteredTool | None:
        return self._registry.registered_tool(tool_name)

    async def dispatch_tool_call_with_code_mode_result(
        self,
        session: Session,
        step_context: StepContext,
        cancellation_token: Event,
        tracker: object,
        call: ToolCall,
        source: InvocationSource,
    ) -> AnyToolResult:
        return await self._dispatch_tool_call_with_code_mode_result_inner(
            session, step_context, cancellation_token, tracker, call, source, call_state=None
        )

    async def dispatch_tool_call_with_state(
        self,
        session: Session,
        step_context: StepContext,
        cancellation_token: Event,
        tracker: object,
        call: ToolCall,
        source: InvocationSource,
        call_state: object,
    ) -> AnyToolResult:
        return await self._dispatch_tool_call_with_code_mode_result_inner(
            session, step_context, cancellation_token, tracker, call, source, call_state
        )

    async def _dispatch_tool_call_with_code_mode_result_inner(
        self,
        session: Session,
        step_context: StepContext,
        cancellation_token: Event,
        tracker: object,
        call: ToolCall,
        source: InvocationSource,
        call_state: object | None,
    ) -> AnyToolResult:
        # Other tools' exposure is advertisement policy, not a dispatch gate.
        if call.tool_name == _SEND_MESSAGE_TO_USER_ASYNC and not isinstance(
            source, CodeModeToolCallSource
        ):
            tool = self._registry.registered_tool(call.tool_name)
            # The default-namespace async messenger is not a Code Mode wrapper.
            if (
                tool is not None
                and tool.is_trusted
                and self._tool_mode is ToolMode.CODE_MODE_ONLY
                and tool.exposure.is_available_in_code_mode()
            ):
                raise RespondToModel(f"{call.tool_name.name} requires code mode")

        invocation = ToolInvocation(
            session=session,
            step_context=step_context,
            cancellation_token=cancellation_token,
            tracker=tracker,
            call_id=call.call_id,
            tool_name=call.tool_name,
            source=source,
            payload=call.payload,
            native_call=call.native_call,
        )
        return await self._registry.dispatch_any_with_state(invocation, call_state)


_TOOL_REGISTRATIONS_METRIC = "codex.tools.registered"
_TOOL_REGISTRATIONS_METRIC_BUCKETS = (
    0.0, 1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 50.0, 75.0, 100.0, 150.0, 200.0,
    300.0, 500.0, 750.0, 1_000.0, 2_000.0, 5_000.0, 10_000.0, 20_000.0,
)


class ToolRegistrationTelemetry(Protocol):
    def histogram_with_boundaries(
        self,
        name: str,
        value: int,
        boundaries: tuple[float, ...],
        tags: tuple[tuple[str, str], ...],
        /,
    ) -> None: ...


def record_registration_metrics(
    router: ToolRouter, telemetry: ToolRegistrationTelemetry, incremental_tools: bool
) -> None:
    """Record registered runtimes once per sampling request, before transport retries."""
    counts = Counter(tool.exposure for tool in router._registry.entries())
    for exposure in ToolExposure:
        telemetry.histogram_with_boundaries(
            _TOOL_REGISTRATIONS_METRIC,
            counts[exposure],
            _TOOL_REGISTRATIONS_METRIC_BUCKETS,
            (
                ("exposure", exposure.value),
                ("tool_mode", router.tool_mode().value),
                ("incremental_tools", "true" if incremental_tools else "false"),
            ),
        )
