"""Tool registration and dispatch contracts."""

from asyncio import CancelledError
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import ClassVar, Protocol

from .tool_context import RespondToModel, ToolInvocation, ToolPayload
from .tool_name import ToolName
from .turn_context import TurnContext


class ToolExposure(Enum):
    DIRECT = "direct"
    DIRECT_MODEL_ONLY = "direct_model_only"
    DEFERRED = "deferred"
    DEFERRED_MODEL_ONLY = "deferred_model_only"
    CODE_MODE_ONLY = "code_mode_only"
    HIDDEN = "hidden"

    def is_available_in_code_mode(self) -> bool:
        return self in (ToolExposure.DIRECT, ToolExposure.DEFERRED, ToolExposure.CODE_MODE_ONLY)


class NativeReview(Enum):
    DISABLED = "disabled"
    REQUIRED = "required"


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


class ToolHandler(Protocol):
    def tool_name(self) -> ToolName: ...


class NamedToolHandler:
    __slots__ = ()

    name: ClassVar[ToolName]

    def tool_name(self) -> ToolName:
        return self.name


class ToolRegistry(Protocol):
    def add(self, handler: ToolHandler, /) -> None: ...

    def add_with_exposure(self, handler: ToolHandler, exposure: ToolExposure, /) -> None: ...

    def register_trusted_with_exposure(
        self, handler: ToolHandler, exposure: ToolExposure, /
    ) -> None: ...

    def register_trusted_with_native_review(
        self, handler: ToolHandler, exposure: ToolExposure, native_review: NativeReview, /
    ) -> None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class RegisteredTool:
    runtime: ToolHandler
    exposure: ToolExposure
    native_review: NativeReview = NativeReview.DISABLED
    is_trusted: bool = False

    def model_specification(self) -> ToolSpecification:
        build = getattr(self.runtime, "model_specification", None)
        if not callable(build):
            raise ValueError(f"missing model specification for {self.runtime.tool_name()}")
        specification = build()
        if not isinstance(specification, ToolSpecification) or specification.name != self.runtime.tool_name():
            raise ValueError(f"invalid model specification for {self.runtime.tool_name()}")
        return specification


class ToolArgumentDiffConsumer(Protocol):
    def consume_diff(self, turn: TurnContext, call_id: str, diff: str, /) -> object | None: ...

    def finish(self) -> object | None:
        return None


@dataclass(frozen=True, slots=True, kw_only=True)
class AnyToolResult:
    call_id: str
    payload: ToolPayload = field(repr=False)
    result: object = field(repr=False)
    post_tool_use_payload: object | None = field(default=None, repr=False)


class ToolDispatchRegistry(Protocol):
    """The finalized step registry as seen by the router."""

    def entries(self) -> Iterable[RegisteredTool]: ...

    def registered_tool(self, tool_name: ToolName, /) -> RegisteredTool | None: ...

    def supports_parallel_tool_calls(self, tool_name: ToolName, /) -> bool | None:
        """Return None for a missing tool, False for a hidden tool."""
        ...

    def create_diff_consumer(self, tool_name: ToolName, /) -> ToolArgumentDiffConsumer | None: ...

    async def dispatch_any_with_state(
        self, invocation: ToolInvocation, call_state: object | None, /
    ) -> AnyToolResult: ...


class ToolRegistryBuilder:
    """Collect planned registrations before sealing a sampling step's registry."""

    def __init__(self) -> None:
        self._tools: dict[ToolName, RegisteredTool] = {}

    def add(self, handler: ToolHandler, /) -> None:
        self.add_with_exposure(handler, ToolExposure.DIRECT)

    def add_with_exposure(self, handler: ToolHandler, exposure: ToolExposure, /) -> None:
        self._register(RegisteredTool(runtime=handler, exposure=exposure))

    def register_trusted_with_exposure(
        self, handler: ToolHandler, exposure: ToolExposure, /
    ) -> None:
        self.register_trusted_with_native_review(handler, exposure, NativeReview.DISABLED)

    def register_trusted_with_native_review(
        self, handler: ToolHandler, exposure: ToolExposure, native_review: NativeReview, /
    ) -> None:
        self._register(RegisteredTool(
            runtime=handler, exposure=exposure, native_review=native_review, is_trusted=True
        ))

    def _register(self, entry: RegisteredTool) -> None:
        name = entry.runtime.tool_name()
        if name in self._tools:
            raise ValueError(f"duplicate tool registration: {name}")
        self._tools[name] = entry

    def build(self) -> ToolDispatchRegistry:
        return _RuntimeToolRegistry(self._tools)


class _RuntimeToolRegistry:
    def __init__(self, tools: dict[ToolName, RegisteredTool]) -> None:
        self._tools = dict(tools)

    def entries(self) -> Iterable[RegisteredTool]:
        return self._tools.values()

    def registered_tool(self, tool_name: ToolName, /) -> RegisteredTool | None:
        return self._tools.get(tool_name)

    def supports_parallel_tool_calls(self, tool_name: ToolName, /) -> bool | None:
        entry = self.registered_tool(tool_name)
        if entry is None:
            return None
        supports_parallel = getattr(entry.runtime, "supports_parallel_tool_calls", None)
        return (
            entry.exposure is not ToolExposure.HIDDEN
            and callable(supports_parallel)
            and supports_parallel() is True
        )

    def create_diff_consumer(self, tool_name: ToolName, /) -> ToolArgumentDiffConsumer | None:
        entry = self.registered_tool(tool_name)
        factory = getattr(entry.runtime, "create_diff_consumer", None) if entry else None
        return factory() if callable(factory) else None

    async def dispatch_any_with_state(
        self, invocation: ToolInvocation, call_state: object | None, /
    ) -> AnyToolResult:
        name = invocation.tool_name
        if invocation.cancellation_token.is_set():
            raise CancelledError
        if not invocation.session.tool_policy.allows(name):
            raise RespondToModel(f"{name.name} is disabled by the thread policy")
        entry = self.registered_tool(name)
        if entry is None:
            raise RespondToModel(f"unknown tool: {name.name}")
        if entry.native_review is NativeReview.REQUIRED:
            raise RespondToModel(f"{name.name} requires native review, which is unavailable")
        handle = getattr(entry.runtime, "handle", None)
        if not callable(handle):
            raise RespondToModel(f"tool is not implemented: {name.name}")
        result = await handle(invocation)
        return AnyToolResult(call_id=invocation.call_id, payload=invocation.payload, result=result)
