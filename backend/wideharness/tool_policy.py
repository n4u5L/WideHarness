"""Startup limits on which tools a thread can register and expose."""

from dataclasses import dataclass
from typing import Any

from .tool_name import ToolName


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolPolicy:
    """An immutable tool-selection policy captured when a thread starts.

    None leaves ordinary tool selection in place. An empty allowed_tools set
    permits no tools. Names are matched within their internal namespace.
    Filesystem permissions are enforced by the execution environment.
    """

    allowed_tools: frozenset[ToolName] | None = None
    approval_required_tools: frozenset[ToolName] = frozenset()
    # Omit core tools unless the thread and its ready environments use a managed sandbox.
    require_managed_sandbox: bool = False
    # Omit shell tools when unified exec is unavailable.
    require_unified_exec: bool = False
    # Allow the corresponding feature to advertise additional-permission arguments.
    expose_additional_permissions: bool = True

    def __post_init__(self) -> None:
        allowed_tools = self.allowed_tools
        if allowed_tools is not None and (
            not isinstance(allowed_tools, frozenset)
            or not all(isinstance(tool, ToolName) for tool in allowed_tools)
        ):
            raise TypeError("allowed_tools must be a frozenset of ToolName or None")
        if not isinstance(self.approval_required_tools, frozenset) or not all(
            isinstance(tool, ToolName) for tool in self.approval_required_tools
        ):
            raise TypeError("approval_required_tools must be a frozenset of ToolName")

        for name in (
            "require_managed_sandbox",
            "require_unified_exec",
            "expose_additional_permissions",
        ):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be a boolean")

    def allows(self, tool: ToolName) -> bool:
        """Check this policy's allowlist for an internal tool name."""
        if not isinstance(tool, ToolName):
            raise TypeError("tool must be a ToolName")
        return self.allowed_tools is None or tool in self.allowed_tools

    @classmethod
    def from_data(cls, data: dict[str, Any]) -> "ToolPolicy":
        if not isinstance(data, dict):
            raise TypeError("tool_policy must be an object")
        fields = dict(data)
        for name in ("allowed_tools", "approval_required_tools"):
            if name not in fields or fields[name] is None and name == "allowed_tools":
                continue
            values = fields[name]
            if not isinstance(values, list):
                raise TypeError(f"{name} must be a list of tool names")
            fields[name] = frozenset(ToolName(name=value) if isinstance(value, str) else ToolName(**value)
                                     for value in values)
        return cls(**fields)

    def as_data(self) -> dict[str, Any]:
        def names(tools: frozenset[ToolName]) -> list[dict[str, str | None]]:
            return [{"name": tool.name, "namespace": tool.namespace}
                    for tool in sorted(tools, key=lambda tool: (tool.namespace or "", tool.name))]

        return {
            "allowed_tools": None if self.allowed_tools is None else names(self.allowed_tools),
            "approval_required_tools": names(self.approval_required_tools),
            "require_managed_sandbox": self.require_managed_sandbox,
            "require_unified_exec": self.require_unified_exec,
            "expose_additional_permissions": self.expose_additional_permissions,
        }
