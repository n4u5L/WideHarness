"""Internal tool identity shared by the policy and tool registry."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolName:
    """A tool name with an optional namespace.

    The Codex default namespace has one internal representation. An omitted
    namespace, an empty namespace, and "functions" identify the same tool.
    """

    name: str
    namespace: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str):
            raise TypeError("name must be a string")
        if not self.name.strip():
            raise ValueError("name must not be blank")
        if self.namespace is not None and not isinstance(self.namespace, str):
            raise TypeError("namespace must be a string or None")
        if self.namespace in ("", "functions"):
            object.__setattr__(self, "namespace", None)
