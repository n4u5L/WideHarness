"""Compose the implemented tools for one captured sampling environment."""

from collections.abc import Iterator, Mapping
from types import MappingProxyType

from .environment_selection import TurnEnvironmentSnapshot
from .features import Feature, Features
from .exec_process import LocalExecBackend
from .file_tools import patch_tool, view_image_tool
from .model_info import ConfigShellToolType, InputModality, ModelInfo
from .tool_name import ToolName
from .tool_policy import ToolPolicy
from .tool_types import ToolBinding
from .unified_exec import (
    ExecCommandHandler, ExecCommandHandlerOptions, ExecCommandLifetime, write_stdin_tool,
)


def tools_for_step(
    model: ModelInfo, policy: ToolPolicy, environments: TurnEnvironmentSnapshot, features: Features,
) -> Mapping[ToolName, ToolBinding]:
    tools: dict[ToolName, ToolBinding] = {}
    if model.supports_tool_calls is not True or policy.require_managed_sandbox:
        return MappingProxyType(tools)

    for binding in _local_tools(model, policy, environments, features):
        name = binding.specification.name
        if not policy.allows(name):
            continue
        if name in tools:
            raise ValueError(f"duplicate tool registration: {name}")
        tools[name] = binding
    return MappingProxyType(tools)


def _local_tools(
    model: ModelInfo, policy: ToolPolicy, environments: TurnEnvironmentSnapshot, features: Features,
) -> Iterator[ToolBinding]:
    environment_count = len(environments.environments)
    multi_environment = environment_count > 1
    interactive = features.enabled(Feature.UNIFIED_EXEC)
    primary = environments.primary()
    executors = [entry.environment for entry in environments.turn_environments()
                 if isinstance(entry.environment, LocalExecBackend) and not entry.environment.is_remote()]
    if (
        executors and features.enabled(Feature.SHELL_TOOL)
        and model.shell_type is not ConfigShellToolType.DISABLED
        and (not policy.require_unified_exec or interactive)
    ):
        exec_handler = ExecCommandHandler(
            options=ExecCommandHandlerOptions(
                allow_tty=(interactive and features.enabled(Feature.UNIFIED_EXEC_TTY)
                           and any(getattr(executor, "supports_tty", False) for executor in executors)),
                exec_permission_approvals_enabled=(
                    features.enabled(Feature.EXEC_PERMISSION_APPROVALS) and policy.expose_additional_permissions
                ),
                include_environment_id=multi_environment,
                allow_shell_batch=(
                    environment_count == 1 and not policy.require_unified_exec
                    and primary is not None and not primary.environment.is_remote()
                    and getattr(primary.environment, "supports_split_output", False)
                ),
            ),
            lifetime=ExecCommandLifetime.INTERACTIVE if interactive else ExecCommandLifetime.ONE_SHOT,
        )
        yield ToolBinding(
            specification=exec_handler.model_specification(), execute=exec_handler.handle,
            validates_before_admission=True,
        )
        if interactive:
            yield write_stdin_tool()

    if not any(not entry.environment.is_remote() for entry in environments.turn_environments()):
        return
    if model.supports_apply_patch is True:
        yield patch_tool(multi_environment)
    if features.enabled(Feature.VIEW_IMAGE) and InputModality.IMAGE in (model.input_modalities or ()):
        original_detail = model.supports_image_detail_original is True
        yield view_image_tool(
            multi_environment=multi_environment,
            original_detail=original_detail,
            unified_image_budget=features.enabled(Feature.UNIFIED_IMAGE_BUDGET) and original_detail,
        )
