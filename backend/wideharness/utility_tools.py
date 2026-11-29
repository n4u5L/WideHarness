"""Protocol-independent inputs and constructors for utility tool planning."""

from __future__ import annotations

from asyncio import CancelledError, create_task, shield, to_thread
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from threading import Event

from . import apply_patch
from .features import Feature, Features
from .file_tools import ImageToolResult, file_parameters, function_arguments, load_image, local_environment
from .model_info import InputModality
from .tool_context import CustomToolPayload, PatchOperationPayload, RespondToModel, ToolInvocation
from .tool_name import ToolName
from .tool_registry import NamedToolHandler, ToolSpecification


class ModeKind(Enum):
    DEFAULT = "default"
    PLAN = "plan"

    def allows_request_user_input(self) -> bool:
        return self is ModeKind.PLAN


def request_user_input_available_modes(features: Features) -> tuple[ModeKind, ...]:
    return tuple(
        mode
        for mode in (ModeKind.DEFAULT, ModeKind.PLAN)
        if mode.allows_request_user_input()
        or (mode is ModeKind.DEFAULT and features.enabled(Feature.DEFAULT_MODE_REQUEST_USER_INPUT))
    )


class SleepToolMode(Enum):
    ALWAYS_ON = "always_on"
    MODEL_DRIVEN = "model_driven"


@dataclass(frozen=True, slots=True, kw_only=True)
class UtilityToolConfig:
    update_plan_enabled: bool = False
    experimental_request_user_input_enabled: bool = True
    sleep_tool_mode: SleepToolMode = SleepToolMode.MODEL_DRIVEN
    current_time_reminder_sleep_tool: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitForEnvironmentToolConfig:
    tool_description: str
    environment_id_description: str


class PlanHandler(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="update_plan")


@dataclass(frozen=True, slots=True)
class WaitForEnvironmentHandler(NamedToolHandler):
    name = ToolName(name="wait_for_environment")

    tool_description: str
    environment_id_description: str

    @classmethod
    def default(cls) -> WaitForEnvironmentHandler:
        return cls(
            "Wait for a selected execution environment marked as `starting` to become available. "
            "Use this when the current task needs that environment's files, commands, or installed "
            "capabilities. Do not wait if the task can be completed using tools already available, "
            "such as connectors. Waiting may take several minutes and blocks other tool calls. "
            "If startup fails, continue without that environment.",
            "The exact environment ID marked as `starting` in `<environment_context>`.",
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestUserInputHandler(NamedToolHandler):
    name = ToolName(name="request_user_input")

    available_modes: tuple[ModeKind, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestUserInputAsyncHandler(NamedToolHandler):
    name = ToolName(name="request_user_input_async")

    description: str
    parameters: str | None


class SendMessageToUserAsyncHandler(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="send_message_to_user_async")


class RequestPermissionsHandler(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="request_permissions")


class CurrentTimeHandler(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="curr_time")


class SleepHandler(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="sleep")


class ToolSuggestPresentation(Enum):
    LIST_TOOL = "list_tool"
    RECOMMENDATION_CONTEXT = "recommendation_context"


class DiscoverableToolType(Enum):
    CONNECTOR = "connector"
    PLUGIN = "plugin"


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestPluginInstallEntry:
    id: str
    name: str
    tool_type: DiscoverableToolType
    description: str | None = None
    has_skills: bool = False
    mcp_server_names: tuple[str, ...] = ()
    app_connector_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class DiscoverableTool:
    entry: RequestPluginInstallEntry
    install_url: str | None = None
    remote_plugin_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolSuggestCandidates:
    tools: tuple[DiscoverableTool, ...]
    presentation: ToolSuggestPresentation


def collect_request_plugin_install_entries(
    tools: tuple[DiscoverableTool, ...],
) -> tuple[RequestPluginInstallEntry, ...]:
    return tuple(tool.entry for tool in tools)


@dataclass(frozen=True, slots=True)
class ListAvailablePluginsToInstallHandler(NamedToolHandler):
    name = ToolName(name="list_available_plugins_to_install")

    tools: tuple[RequestPluginInstallEntry, ...]

    @classmethod
    def new(
        cls, tools: tuple[RequestPluginInstallEntry, ...]
    ) -> ListAvailablePluginsToInstallHandler:
        return cls(tuple(sorted(tools, key=lambda tool: (tool.name, tool.id))))


@dataclass(frozen=True, slots=True)
class RequestPluginInstallHandler(NamedToolHandler):
    name = ToolName(name="request_plugin_install")

    discoverable_tools: tuple[DiscoverableTool, ...]
    presentation: ToolSuggestPresentation

    @classmethod
    def new(
        cls, discoverable_tools: tuple[DiscoverableTool, ...], presentation: ToolSuggestPresentation
    ) -> RequestPluginInstallHandler:
        return cls(discoverable_tools, presentation)


@dataclass(frozen=True, slots=True)
class ApplyPatchHandler(NamedToolHandler):
    name = apply_patch.TOOL_NAME

    multi_environment: bool

    @classmethod
    def new(cls, multi_environment: bool) -> ApplyPatchHandler:
        return cls(multi_environment)

    def model_specification(self) -> ToolSpecification:
        parameters = file_parameters(
            "patch", "Patch starting with *** Begin Patch and ending with *** End Patch. Use *** Add File: path, "
            "*** Delete File: path, or *** Update File: path. For updates, use @@ context and lines prefixed "
            "with space, +, or -. Use *** Move to: path to rename and *** End of File to anchor at file end.",
            environment=self.multi_environment,
        )
        return ToolSpecification(
            name=self.name, description="Apply a verified Codex-style patch to local files.", parameters=parameters,
            freeform_grammar=apply_patch.patch_grammar(self.multi_environment),
            strict_parameters=True,
        )

    async def handle(self, invocation: ToolInvocation) -> dict:
        payload = invocation.payload
        try:
            if isinstance(payload, PatchOperationPayload):
                patch = apply_patch.parse_patch_operation(payload.operation)
                environment = local_environment(invocation, None)
                workspace_roots = tuple(map(Path, environment.config.workspace_roots or (environment.selection.cwd,)))
            else:
                values = {"patch": payload.input} if isinstance(payload, CustomToolPayload) else function_arguments(invocation)
                text = values.get("patch")
                if not isinstance(text, str) or not text:
                    raise RespondToModel("apply_patch requires a nonempty patch string")
                patch = apply_patch.parse_patch(text)
                environment_id = values.get("environment_id")
                if environment_id is not None and patch.environment_id not in (None, environment_id):
                    raise RespondToModel("Patch and function arguments disagree on the environment ID")
                environment = local_environment(invocation, environment_id if environment_id is not None else patch.environment_id)
                workspace_roots = None
            cancelled = Event()
            task = create_task(to_thread(
                apply_patch.apply_patch, patch, Path(environment.selection.cwd),
                cancelled=cancelled, workspace_roots=workspace_roots,
            ))
            # Once writes begin, wait for their result so the transcript accounts for committed changes.
            while True:
                try:
                    return await shield(task)
                except CancelledError:
                    cancelled.set()
                    if task.cancelled():
                        raise
        except (ValueError, OSError) as error:
            raise RespondToModel(str(error)) from error


class TestSyncHandler(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="test_sync_tool")


@dataclass(frozen=True, slots=True, kw_only=True)
class ViewImageToolOptions:
    can_request_original_image_detail: bool
    unified_image_budget: bool
    include_environment_id: bool


@dataclass(frozen=True, slots=True)
class ViewImageHandler(NamedToolHandler):
    name = ToolName(name="view_image")

    options: ViewImageToolOptions

    @classmethod
    def new(cls, options: ViewImageToolOptions) -> ViewImageHandler:
        return cls(options)

    def model_specification(self) -> ToolSpecification:
        parameters = file_parameters(
            "path", "Absolute path or a path relative to the selected execution environment's working directory",
            environment=self.options.include_environment_id,
            extra={"detail": {"type": "string", "enum": ["high", "original"]}}
            if self.options.can_request_original_image_detail or self.options.unified_image_budget else None,
        )
        return ToolSpecification(
            name=self.name, description="Read a local image and attach it to the model's context.",
            parameters=parameters, strict_parameters=True,
        )

    async def handle(self, invocation: ToolInvocation) -> ImageToolResult:
        if InputModality.IMAGE not in (invocation.step_context.model_info.input_modalities or ()):
            raise RespondToModel("The selected model does not support image inputs")
        values = function_arguments(invocation)
        detail = values.get("detail")
        if detail not in (None, "high", "original"):
            raise RespondToModel("view_image.detail must be high or original")
        path = values.get("path")
        if not isinstance(path, str) or not path.strip():
            raise RespondToModel("view_image requires a nonempty file path")
        environment = local_environment(invocation, values.get("environment_id"))
        original = self.options.unified_image_budget or (
            self.options.can_request_original_image_detail and detail == "original"
        )
        try:
            return await to_thread(load_image, Path(environment.selection.cwd) / path, original=original)
        except (OSError, ValueError) as error:
            raise RespondToModel(str(error)) from error
