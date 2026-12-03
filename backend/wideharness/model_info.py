"""Model metadata for a selected connection, independent of its wire format."""

from dataclasses import dataclass
from enum import Enum


class InputModality(Enum):
    """Input types recognized by the harness."""

    TEXT = "text"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    DOCUMENT = "document"


class ConfigShellToolType(Enum):
    """Shell tool selection for a model."""

    UNIFIED_EXEC = "unified_exec"
    DISABLED = "disabled"


class MultiAgentVersion(Enum):
    DISABLED = "disabled"
    V1 = "v1"
    V2 = "v2"


class ResponsesPatchMode(Enum):
    FUNCTION = "function"
    CUSTOM = "custom"
    NATIVE = "native"
    DISABLED = "disabled"


class ReasoningLevel(Enum):
    """RikkaHub's thinking levels, keyed by their effort value on the frontend pipe."""

    def __new__(cls, effort: str, budget_tokens: int) -> "ReasoningLevel":
        member = object.__new__(cls)
        member._value_ = effort
        member.budget_tokens = budget_tokens
        return member

    OFF = ("none", 0)
    AUTO = ("auto", -1)
    LOW = ("low", 1000)
    MEDIUM = ("medium", 2000)
    HIGH = ("high", 8000)
    XHIGH = ("xhigh", 16000)
    MAX = ("max", 32000)


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolMessage:
    """Optional catalog text and schema provided by a model."""

    name: str
    description: str | None = None
    parameters: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str):
            raise TypeError("name must be a string")
        if not self.name.strip():
            raise ValueError("name must not be blank")
        for name in ("description", "parameters"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be a string or None")


@dataclass(frozen=True, slots=True, kw_only=True)
class ReasoningEffortPreset:
    """One named effort setting, retaining the value used by the connection."""

    effort: str
    description: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.effort, str):
            raise TypeError("effort must be a string")
        if not self.effort.strip():
            raise ValueError("effort must not be blank")
        if self.description is not None and not isinstance(self.description, str):
            raise TypeError("description must be a string or None")


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelInfo:
    """A snapshot of what is known about a model on one connection.

    A running step keeps an ordinary reference to its snapshot. The catalog
    owner publishes updated metadata by replacing the entry with a new
    ModelInfo, for example via dataclasses.replace. Readers holding the old
    snapshot continue to use its original values.

    A capability set to None is unknown. An empty collection declares that no
    members are supported. The connection scopes the model ID and supplies the
    wire protocol. Token limits are independent because providers report them
    differently.
    """

    model_id: str
    display_name: str | None = None
    description: str | None = None

    input_modalities: frozenset[InputModality] | None = None
    context_window_tokens: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    auto_compact_token_limit: int | None = None

    supports_tool_calls: bool | None = None
    supports_parallel_tool_calls: bool | None = None
    supports_reasoning: bool | None = None
    supports_reasoning_summary: bool | None = None
    reasoning_efforts: tuple[ReasoningEffortPreset, ...] | None = None
    default_reasoning_effort: str | None = None
    shell_type: ConfigShellToolType = ConfigShellToolType.UNIFIED_EXEC
    supports_apply_patch: bool | None = None
    responses_patch_mode: ResponsesPatchMode = ResponsesPatchMode.FUNCTION
    supports_native_shell: bool | None = None
    supports_strict_tool_schemas: bool | None = None
    supports_tool_output_schema: bool | None = None
    supports_encrypted_reasoning: bool | None = None
    supports_image_detail_original: bool | None = None
    supports_search_tool: bool | None = None
    multi_agent_version: MultiAgentVersion | None = None
    multi_agent_tools_in_code_mode: bool | None = None
    experimental_supported_tools: frozenset[str] = frozenset()
    tool_messages: tuple[ToolMessage, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.model_id, str):
            raise TypeError("model_id must be a string")
        if not self.model_id.strip():
            raise ValueError("model_id must not be blank")
        if not isinstance(self.shell_type, ConfigShellToolType):
            raise TypeError("shell_type must be a ConfigShellToolType")
        if not isinstance(self.responses_patch_mode, ResponsesPatchMode):
            raise TypeError("responses_patch_mode must be a ResponsesPatchMode")
        if self.multi_agent_version is not None and not isinstance(
            self.multi_agent_version, MultiAgentVersion
        ):
            raise TypeError("multi_agent_version must be a MultiAgentVersion or None")
        if not isinstance(self.experimental_supported_tools, frozenset) or not all(
            isinstance(tool, str) for tool in self.experimental_supported_tools
        ):
            raise TypeError("experimental_supported_tools must be a frozenset of strings")
        if not isinstance(self.tool_messages, tuple) or not all(
            isinstance(message, ToolMessage) for message in self.tool_messages
        ):
            raise TypeError("tool_messages must be a tuple of ToolMessage")
        if len({message.name for message in self.tool_messages}) != len(self.tool_messages):
            raise ValueError("tool_messages must have unique tool names")

        for name in ("display_name", "description", "default_reasoning_effort"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be a string or None")

        for name in ("context_window_tokens", "max_input_tokens", "max_output_tokens", "auto_compact_token_limit"):
            value = getattr(self, name)
            if value is None:
                continue
            if type(value) is not int:
                raise TypeError(f"{name} must be an integer or None")
            if value <= 0:
                raise ValueError(f"{name} must be positive")

        for name in (
            "supports_tool_calls",
            "supports_parallel_tool_calls",
            "supports_reasoning",
            "supports_reasoning_summary",
            "supports_apply_patch",
            "supports_native_shell",
            "supports_strict_tool_schemas",
            "supports_tool_output_schema",
            "supports_encrypted_reasoning",
            "supports_image_detail_original",
            "supports_search_tool",
            "multi_agent_tools_in_code_mode",
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, bool):
                raise TypeError(f"{name} must be a boolean or None")

        if self.supports_tool_calls is False and self.supports_parallel_tool_calls is True:
            raise ValueError("parallel tool calls require tool calls")

        if self.input_modalities is not None:
            if not isinstance(self.input_modalities, frozenset) or not all(
                isinstance(modality, InputModality) for modality in self.input_modalities
            ):
                raise TypeError("input_modalities must be a frozenset of InputModality or None")

        default = self.default_reasoning_effort
        if default is not None and not default.strip():
            raise ValueError("default_reasoning_effort must not be blank")

        if self.reasoning_efforts is not None:
            if not isinstance(self.reasoning_efforts, tuple) or not all(
                isinstance(preset, ReasoningEffortPreset) for preset in self.reasoning_efforts
            ):
                raise TypeError("reasoning_efforts must be a tuple of ReasoningEffortPreset or None")
            efforts = {preset.effort for preset in self.reasoning_efforts}
            if len(efforts) != len(self.reasoning_efforts):
                raise ValueError("reasoning_efforts must contain unique effort values")
            if default is not None and default not in efforts:
                raise ValueError("default_reasoning_effort must be a declared effort")

    def resolve_reasoning(self, requested: ReasoningLevel | None) -> ReasoningLevel | None:
        if self.supports_reasoning is not True:
            return None
        allowed = None if self.reasoning_efforts is None else {preset.effort for preset in self.reasoning_efforts}
        if requested not in (None, ReasoningLevel.AUTO) and (allowed is None or requested.value in allowed):
            return requested
        if self.default_reasoning_effort is not None:
            return next((level for level in ReasoningLevel if level.value == self.default_reasoning_effort), None)
        if requested not in (None, ReasoningLevel.AUTO) and allowed:
            levels = tuple(ReasoningLevel)
            return next((level for level in reversed(levels[:levels.index(requested)])
                         if level is not ReasoningLevel.AUTO and level.value in allowed), None)
        return requested if allowed is None else None
