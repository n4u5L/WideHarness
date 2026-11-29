"""Select and construct core tool handlers for a model request."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from . import collaboration_tools as collaboration
from . import utility_tools as utility
from .environment_selection import TurnEnvironmentSnapshot
from .features import Feature, Features
from .model_info import ConfigShellToolType, InputModality, ModelInfo, ToolMessage
from .tool_policy import ToolPolicy
from .tool_registry import NativeReview, ToolExposure, ToolHandler, ToolRegistry
from .unified_exec import ExecCommandHandler, ExecCommandHandlerOptions, WriteStdinHandler


class ToolPlanningProtocol(Protocol):
    """Constructors that read or build model-visible tool specs in Codex."""

    def new_wait_for_environment_handler(
        self, config: utility.WaitForEnvironmentToolConfig, /
    ) -> ToolHandler: ...

    def new_context_window_handler(self, message: ToolMessage | None, /) -> ToolHandler: ...

    def new_get_context_remaining_handler(self, message: ToolMessage | None, /) -> ToolHandler: ...

    def multi_agent_v2_handler(
        self,
        handler: ToolHandler,
        namespace: str | None,
        description_override: str | None,
        parameters_override: str | None,
        /,
    ) -> ToolHandler: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class CoreToolPlanContext:
    tool_policy: ToolPolicy
    model_info: ModelInfo
    environments: TurnEnvironmentSnapshot
    features: Features = Features()
    utility_config: utility.UtilityToolConfig = utility.UtilityToolConfig()
    collaboration_config: collaboration.CollaborationToolConfig = (
        collaboration.CollaborationToolConfig()
    )
    root_capabilities_restricted: bool = False
    parent_thread_id: str | None = None
    wait_for_environment_tool_config: utility.WaitForEnvironmentToolConfig | None = None
    tool_suggest_candidates: utility.ToolSuggestCandidates | None = None
    default_agent_type_description: str = ""
    protocol_supports_unified_image_budget: bool = False
    protocol_tools: ToolPlanningProtocol | None = None


class ShellToolRegistry(Protocol):
    def add(self, handler: ExecCommandHandler | WriteStdinHandler, /) -> None: ...


class ToolEnvironmentMode(Enum):
    NONE = "none"
    SINGLE = "single"
    MULTIPLE = "multiple"

    @classmethod
    def from_count(cls, count: int) -> "ToolEnvironmentMode":
        match count:
            case 0:
                return cls.NONE
            case 1:
                return cls.SINGLE
            case _:
                return cls.MULTIPLE


def tool_environment_mode(environments: TurnEnvironmentSnapshot) -> ToolEnvironmentMode:
    # Count selected environments so the option stays stable across readiness changes.
    return ToolEnvironmentMode.from_count(len(environments.environments))


def add_shell_tools(context: CoreToolPlanContext, registry: ShellToolRegistry) -> None:
    features = context.features
    environment_mode = tool_environment_mode(context.environments)
    # The only shell runtime currently implemented is unmanaged local execution.
    if context.tool_policy.require_managed_sandbox:
        return
    if (
        not features.enabled(Feature.SHELL_TOOL)
        or context.model_info.shell_type is ConfigShellToolType.DISABLED
    ):
        return

    if context.tool_policy.require_unified_exec and not features.enabled(Feature.UNIFIED_EXEC):
        return

    exec_permission_approvals_enabled = (
        features.enabled(Feature.EXEC_PERMISSION_APPROVALS)
        and context.tool_policy.expose_additional_permissions
    )
    include_environment_id = environment_mode is ToolEnvironmentMode.MULTIPLE
    interactive = features.enabled(Feature.UNIFIED_EXEC)
    primary = context.environments.primary()
    options = ExecCommandHandlerOptions(
        allow_tty=interactive and features.enabled(Feature.UNIFIED_EXEC_TTY),
        exec_permission_approvals_enabled=exec_permission_approvals_enabled,
        include_environment_id=include_environment_id,
        allow_shell_batch=(
            environment_mode is ToolEnvironmentMode.SINGLE and not context.tool_policy.require_unified_exec
            and primary is not None and not primary.environment.is_remote()
            and getattr(primary.environment, "supports_split_output", False)
        ),
    )
    exec_handler = (
        ExecCommandHandler.new(options) if interactive else ExecCommandHandler.one_shot(options)
    )
    if context.tool_policy.allows(exec_handler.tool_name()):
        registry.add(exec_handler)
    if interactive:
        stdin_handler = WriteStdinHandler()
        if context.tool_policy.allows(stdin_handler.tool_name()):
            registry.add(stdin_handler)


@dataclass(frozen=True, slots=True)
class ResolvedModelMessages:
    """Read captured catalog text and pass schema overrides through unchanged."""

    tool_messages: tuple[ToolMessage, ...]

    @classmethod
    def from_model(cls, model_info: ModelInfo) -> ResolvedModelMessages:
        return cls(model_info.tool_messages)

    def tool(self, name: str) -> ToolMessage | None:
        return next((message for message in self.tool_messages if message.name == name), None)

    def request_user_input_async_description(self) -> str:
        message = self._request_user_input_async_message()
        if message is not None and message.description is not None:
            return message.description
        return (
            "Ask the user one or more questions during ongoing work. Use this tool only to "
            "request missing information, preferences, constraints, clarification, or approval. "
            "The tool returns immediately without ending the turn or waiting for a reply; any "
            "reply arrives asynchronously as a new user message. Keep questions concise, "
            "self-contained, and easy to understand, using a level of detail appropriate to the "
            "user and task. The UI always allows a free-text answer, including when suggested "
            "options are provided. A preselected option is not submitted automatically."
        )

    def request_user_input_async_parameters_override(self) -> str | None:
        message = self._request_user_input_async_message()
        return message.parameters if message is not None else None

    def _request_user_input_async_message(self) -> ToolMessage | None:
        return self.tool("send_user_message_async") or self.tool("request_user_input_async")


def _protocol_tools(context: CoreToolPlanContext, operation: str) -> ToolPlanningProtocol:
    if context.protocol_tools is None:
        raise NotImplementedError(f"{operation} requires a protocol tool planner")
    return context.protocol_tools


def tool_suggest_enabled(features: Features) -> bool:
    return (
        features.enabled(Feature.TOOL_SUGGEST)
        and features.enabled(Feature.APPS)
        and features.enabled(Feature.PLUGINS)
    )


def can_request_original_image_detail(model_info: ModelInfo) -> bool:
    return model_info.supports_image_detail_original is True


def unified_image_budget_enabled(
    features: Features, model_info: ModelInfo, protocol_supports_unified_image_budget: bool
) -> bool:
    return features.enabled(Feature.UNIFIED_IMAGE_BUDGET) and (
        protocol_supports_unified_image_budget or can_request_original_image_detail(model_info)
    )


def _sleep_tool_enabled(
    config: utility.UtilityToolConfig,
    current_time_reminder_enabled: bool,
    model_has_clock: bool,
) -> bool:
    if config.sleep_tool_mode is utility.SleepToolMode.ALWAYS_ON:
        return True
    if current_time_reminder_enabled:
        return config.current_time_reminder_sleep_tool
    return model_has_clock


def add_core_utility_tools(context: CoreToolPlanContext, registry: ToolRegistry) -> None:
    config = context.utility_config
    features = context.features
    model_info = context.model_info
    environment_mode = tool_environment_mode(context.environments)

    if config.update_plan_enabled:
        registry.add(utility.PlanHandler())

    if features.enabled(Feature.DEFERRED_EXECUTOR):
        wait_config = context.wait_for_environment_tool_config
        if wait_config is None:
            registry.add(utility.WaitForEnvironmentHandler.default())
        else:
            protocol = _protocol_tools(context, "WaitForEnvironmentHandler.new()")
            registry.add(protocol.new_wait_for_environment_handler(wait_config))

    if config.experimental_request_user_input_enabled:
        registry.add_with_exposure(
            utility.RequestUserInputHandler(
                available_modes=utility.request_user_input_available_modes(features),
            ),
            ToolExposure.DIRECT_MODEL_ONLY,
        )

    experimental_tools = model_info.experimental_supported_tools
    if (
        config.experimental_request_user_input_enabled
        and not context.root_capabilities_restricted
        and experimental_tools.intersection({"request_user_input_async", "send_user_message_async"})
    ):
        model_messages = ResolvedModelMessages.from_model(model_info)
        registry.add_with_exposure(
            utility.RequestUserInputAsyncHandler(
                description=model_messages.request_user_input_async_description(),
                parameters=model_messages.request_user_input_async_parameters_override(),
            ),
            ToolExposure.DIRECT_MODEL_ONLY,
        )

    root_messages = not context.root_capabilities_restricted and (
        features.enabled(Feature.SEND_MESSAGE_TO_USER_ASYNC)
        or "send_message_to_user_async" in experimental_tools
    )
    subagent_messages = (
        features.subagent_async_messages_enabled and context.parent_thread_id is not None
    )
    if root_messages or subagent_messages:
        exposure = (
            ToolExposure.DIRECT
            if features.async_messages_in_code_mode
            else ToolExposure.DIRECT_MODEL_ONLY
        )
        registry.add_with_exposure(utility.SendMessageToUserAsyncHandler(), exposure)

    if features.enabled(Feature.REQUEST_PERMISSIONS_TOOL):
        registry.add(utility.RequestPermissionsHandler())

    if features.enabled(Feature.TOKEN_BUDGET):
        model_messages = ResolvedModelMessages.from_model(model_info)
        protocol = _protocol_tools(context, "context window handler constructors")
        registry.add_with_exposure(
            protocol.new_context_window_handler(model_messages.tool("new_context")),
            ToolExposure.DIRECT_MODEL_ONLY,
        )
        registry.add(
            protocol.new_get_context_remaining_handler(
                model_messages.tool("get_context_remaining")
            )
        )

    current_time_reminder_enabled = features.enabled(Feature.CURRENT_TIME_REMINDER)
    model_has_clock = "clock" in experimental_tools
    if current_time_reminder_enabled or model_has_clock:
        registry.add(utility.CurrentTimeHandler())

    if features.enabled(Feature.SLEEP_TOOL) and _sleep_tool_enabled(
        config, current_time_reminder_enabled, model_has_clock
    ):
        registry.add(utility.SleepHandler())

    candidates = context.tool_suggest_candidates
    if tool_suggest_enabled(features) and candidates is not None and candidates.tools:
        if candidates.presentation is utility.ToolSuggestPresentation.LIST_TOOL:
            registry.add(
                utility.ListAvailablePluginsToInstallHandler.new(
                    utility.collect_request_plugin_install_entries(candidates.tools)
                )
            )
        registry.add(
            utility.RequestPluginInstallHandler.new(candidates.tools, candidates.presentation)
        )

    if "test_sync_tool" in experimental_tools:
        registry.add(utility.TestSyncHandler())

    add_file_tools(context, registry)


def add_file_tools(context: CoreToolPlanContext, registry: ToolRegistry) -> None:
    if context.tool_policy.require_managed_sandbox or not any(
        not environment.environment.is_remote() for environment in context.environments.turn_environments()
    ):
        return
    model_info = context.model_info
    include_environment_id = tool_environment_mode(context.environments) is ToolEnvironmentMode.MULTIPLE
    patch = utility.ApplyPatchHandler.new(include_environment_id)
    if model_info.supports_apply_patch is True and context.tool_policy.allows(patch.tool_name()):
        registry.add(patch)

    image = utility.ViewImageHandler.new(utility.ViewImageToolOptions(
        can_request_original_image_detail=can_request_original_image_detail(model_info),
        unified_image_budget=unified_image_budget_enabled(
            context.features, model_info, context.protocol_supports_unified_image_budget,
        ),
        include_environment_id=include_environment_id,
    ))
    if (
        context.features.enabled(Feature.VIEW_IMAGE)
        and InputModality.IMAGE in (model_info.input_modalities or ())
        and context.tool_policy.allows(image.tool_name())
    ):
        registry.add(image)


def add_collaboration_tools(context: CoreToolPlanContext, registry: ToolRegistry) -> None:
    config = context.collaboration_config
    if not collaboration.collab_tools_enabled(config, context.model_info):
        return

    v2_config = config.multi_agent_v2
    use_v2 = collaboration.multi_agent_v2_enabled(config)
    spawn_options = collaboration.SpawnAgentToolOptions(
        available_models=config.available_models,
        agent_type_description=collaboration.agent_type_description(
            config, context.default_agent_type_description
        ),
        expose_agent_type=config.expose_agent_type,
        hide_agent_type_model_reasoning=use_v2 and v2_config.hide_spawn_agent_metadata,
        expose_spawn_agent_model_overrides=not use_v2 or v2_config.expose_spawn_agent_model_overrides,
        expose_service_tier=v2_config.expose_spawn_agent_service_tier,
        multi_agent_version=config.multi_agent_version,
        model_catalog_in_context=context.features.enabled(Feature.MODEL_CATALOG_IN_CONTEXT),
        usage_hint_text=v2_config.usage_hint_text,
    )
    wait_timeouts = collaboration.wait_agent_timeout_options(config)
    if use_v2:
        _add_collaboration_tools_v2(context, registry, spawn_options, wait_timeouts)
        return

    exposure = (
        ToolExposure.DEFERRED if context.model_info.supports_search_tool else ToolExposure.DIRECT
    )
    registry.add_with_exposure(collaboration.SpawnAgentHandler.new(spawn_options), exposure)
    registry.add_with_exposure(collaboration.SendInputHandler(), exposure)
    registry.add_with_exposure(collaboration.ResumeAgentHandler(), exposure)
    registry.add_with_exposure(collaboration.WaitAgentHandler.new(wait_timeouts), exposure)
    registry.add_with_exposure(collaboration.CloseAgentHandler(), exposure)


def _add_collaboration_tools_v2(
    context: CoreToolPlanContext,
    registry: ToolRegistry,
    spawn_options: collaboration.SpawnAgentToolOptions,
    wait_timeouts: collaboration.WaitAgentTimeoutOptions,
) -> None:
    config = context.collaboration_config.multi_agent_v2
    model_info = context.model_info
    model_messages = ResolvedModelMessages.from_model(model_info)
    tools_in_code_mode = model_info.multi_agent_tools_in_code_mode
    if tools_in_code_mode is None:
        tools_in_code_mode = not config.non_code_mode_only
    exposure = ToolExposure.DIRECT if tools_in_code_mode else ToolExposure.DIRECT_MODEL_ONLY
    native_review = (
        NativeReview.REQUIRED
        if config.guardian_native_multi_agent_history_enabled
        else NativeReview.DISABLED
    )

    def wrap(handler: ToolHandler, *, include_description: bool = True) -> ToolHandler:
        message = model_messages.tool(handler.tool_name().name)
        return _protocol_tools(context, "multi_agent_v2_handler()").multi_agent_v2_handler(
            handler,
            config.tool_namespace,
            message.description if message is not None and include_description else None,
            message.parameters if message is not None else None,
        )

    spawn_message = model_messages.tool("spawn_agent")
    spawn_agent = collaboration.SpawnAgentHandlerV2.new(
        spawn_options, spawn_message.description if spawn_message is not None else None
    )
    registry.register_trusted_with_native_review(
        wrap(spawn_agent, include_description=False), exposure, native_review
    )
    if not config.disable_direct_message:
        registry.register_trusted_with_native_review(
            wrap(collaboration.SendMessageHandlerV2()), exposure, native_review
        )
        registry.register_trusted_with_native_review(
            wrap(collaboration.FollowupTaskHandlerV2()), exposure, native_review
        )
    if config.wait_agent_enabled:
        registry.register_trusted_with_exposure(
            wrap(collaboration.WaitAgentHandlerV2.new(wait_timeouts)), exposure
        )
    registry.register_trusted_with_native_review(
        wrap(collaboration.InterruptAgentHandler()), exposure, native_review
    )
    registry.register_trusted_with_exposure(wrap(collaboration.ListAgentsHandlerV2()), exposure)
