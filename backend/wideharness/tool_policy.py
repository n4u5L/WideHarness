"""Startup limits on which tools a thread can register and expose."""

from dataclasses import dataclass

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
