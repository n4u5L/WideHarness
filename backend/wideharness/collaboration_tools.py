"""Configuration and constructors for multi-agent tool planning."""

from __future__ import annotations

from dataclasses import dataclass

from .model_info import ModelInfo, MultiAgentVersion
from .tool_name import ToolName
from .tool_registry import NamedToolHandler


MULTI_AGENT_V1_NAMESPACE = "multi_agent_v1"


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitAgentTimeoutOptions:
    default_timeout_ms: int = 30_000
    min_timeout_ms: int = 10_000
    max_timeout_ms: int = 3_600_000


@dataclass(frozen=True, slots=True, kw_only=True)
class MultiAgentV2Config:
    disable_native_tools: bool = False
    expose_spawn_agent_service_tier: bool = False
    non_code_mode_only: bool = True
    tool_namespace: str | None = "collaboration"
    guardian_native_multi_agent_history_enabled: bool = False
    hide_spawn_agent_metadata: bool = True
    expose_spawn_agent_model_overrides: bool = True
    usage_hint_text: str | None = None
    disable_direct_message: bool = False
    wait_agent_enabled: bool = True
    wait_agent_timeouts: WaitAgentTimeoutOptions = WaitAgentTimeoutOptions()


@dataclass(frozen=True, slots=True, kw_only=True)
class CollaborationToolConfig:
    multi_agent_version: MultiAgentVersion = MultiAgentVersion.DISABLED
    agent_depth: int = 0
    agent_max_depth: int = 1
    agent_path: str | None = None
    available_models: tuple[ModelInfo, ...] = ()
    # The role catalog supplies the formatted descriptions used for spawn.
    agent_type_description: str = ""
    expose_agent_type: bool = False
    multi_agent_v2: MultiAgentV2Config = MultiAgentV2Config()


def next_thread_spawn_depth(config: CollaborationToolConfig) -> int:
    return config.agent_depth + 1


def exceeds_thread_spawn_depth_limit(depth: int, max_depth: int) -> bool:
    return depth > max_depth


def collab_tools_enabled(config: CollaborationToolConfig, model_info: ModelInfo) -> bool:
    match config.multi_agent_version:
        case MultiAgentVersion.DISABLED:
            return False
        case MultiAgentVersion.V1:
            return not exceeds_thread_spawn_depth_limit(
                next_thread_spawn_depth(config), config.agent_max_depth
            )
        case MultiAgentVersion.V2:
            return not config.multi_agent_v2.disable_native_tools and (
                config.agent_path is None or model_info.multi_agent_version is MultiAgentVersion.V2
            )


def multi_agent_v2_enabled(config: CollaborationToolConfig) -> bool:
    return config.multi_agent_version is MultiAgentVersion.V2


def wait_agent_timeout_options(config: CollaborationToolConfig) -> WaitAgentTimeoutOptions:
    if multi_agent_v2_enabled(config):
        return config.multi_agent_v2.wait_agent_timeouts
    return WaitAgentTimeoutOptions()


def agent_type_description(
    config: CollaborationToolConfig, default_agent_type_description: str
) -> str:
    return config.agent_type_description or default_agent_type_description


@dataclass(frozen=True, slots=True, kw_only=True)
class SpawnAgentToolOptions:
    available_models: tuple[ModelInfo, ...]
    agent_type_description: str
    expose_agent_type: bool
    hide_agent_type_model_reasoning: bool
    expose_spawn_agent_model_overrides: bool
    expose_service_tier: bool
    multi_agent_version: MultiAgentVersion
    model_catalog_in_context: bool
    usage_hint_text: str | None


@dataclass(frozen=True, slots=True)
class SpawnAgentHandler(NamedToolHandler):
    name = ToolName(name="spawn_agent", namespace=MULTI_AGENT_V1_NAMESPACE)

    options: SpawnAgentToolOptions

    @classmethod
    def new(cls, options: SpawnAgentToolOptions) -> SpawnAgentHandler:
        return cls(options)


class SendInputHandler(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="send_input", namespace=MULTI_AGENT_V1_NAMESPACE)


class ResumeAgentHandler(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="resume_agent", namespace=MULTI_AGENT_V1_NAMESPACE)


@dataclass(frozen=True, slots=True)
class WaitAgentHandler(NamedToolHandler):
    name = ToolName(name="wait_agent", namespace=MULTI_AGENT_V1_NAMESPACE)

    options: WaitAgentTimeoutOptions

    @classmethod
    def new(cls, options: WaitAgentTimeoutOptions) -> WaitAgentHandler:
        return cls(options)


class CloseAgentHandler(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="close_agent", namespace=MULTI_AGENT_V1_NAMESPACE)


@dataclass(frozen=True, slots=True)
class SpawnAgentHandlerV2(NamedToolHandler):
    name = ToolName(name="spawn_agent")

    options: SpawnAgentToolOptions
    description_override: str | None

    @classmethod
    def new(
        cls, options: SpawnAgentToolOptions, description_override: str | None
    ) -> SpawnAgentHandlerV2:
        return cls(options, description_override)


class SendMessageHandlerV2(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="send_message")


class FollowupTaskHandlerV2(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="followup_task")


@dataclass(frozen=True, slots=True)
class WaitAgentHandlerV2(NamedToolHandler):
    name = ToolName(name="wait_agent")

    options: WaitAgentTimeoutOptions

    @classmethod
    def new(cls, options: WaitAgentTimeoutOptions) -> WaitAgentHandlerV2:
        return cls(options)


class InterruptAgentHandler(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="interrupt_agent")


class ListAgentsHandlerV2(NamedToolHandler):
    __slots__ = ()
    name = ToolName(name="list_agents")
