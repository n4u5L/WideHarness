"""Feature switches captured by tool planning."""

from dataclasses import dataclass
from enum import Enum


class Feature(Enum):
    SHELL_TOOL = "shell_tool"
    UNIFIED_EXEC = "unified_exec"
    UNIFIED_EXEC_TTY = "unified_exec_tty"
    EXEC_PERMISSION_APPROVALS = "exec_permission_approvals"
    DEFERRED_EXECUTOR = "deferred_executor"
    INSTANT_INTERRUPT = "instant_interrupt"
    AFTER_COMPLETE_RESPONSE = "after_complete_response"
    DEFAULT_MODE_REQUEST_USER_INPUT = "default_mode_request_user_input"
    SEND_MESSAGE_TO_USER_ASYNC = "send_message_to_user_async"
    REQUEST_PERMISSIONS_TOOL = "request_permissions_tool"
    TOKEN_BUDGET = "token_budget"
    CURRENT_TIME_REMINDER = "current_time_reminder"
    SLEEP_TOOL = "sleep_tool"
    VIEW_IMAGE = "view_image"
    UNIFIED_IMAGE_BUDGET = "unified_image_budget"
    APPS = "apps"
    PLUGINS = "plugins"
    TOOL_SUGGEST = "tool_suggest"
    MODEL_CATALOG_IN_CONTEXT = "model_catalog_in_context"


@dataclass(frozen=True, slots=True, kw_only=True)
class Features:
    enabled_features: frozenset[Feature] = frozenset(
        {
            Feature.SHELL_TOOL,
            Feature.UNIFIED_EXEC,
            Feature.UNIFIED_EXEC_TTY,
            Feature.SLEEP_TOOL,
            Feature.VIEW_IMAGE,
            Feature.UNIFIED_IMAGE_BUDGET,
            Feature.APPS,
            Feature.PLUGINS,
            Feature.TOOL_SUGGEST,
        }
    )
    subagent_async_messages_enabled: bool = False
    async_messages_in_code_mode: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.enabled_features, frozenset) or not all(
            isinstance(feature, Feature) for feature in self.enabled_features
        ):
            raise TypeError("enabled_features must be a frozenset of Feature")
        for name in ("subagent_async_messages_enabled", "async_messages_in_code_mode"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be a boolean")

    def enabled(self, feature: Feature) -> bool:
        return feature in self.enabled_features
