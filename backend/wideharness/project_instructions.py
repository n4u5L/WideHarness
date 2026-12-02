"""Read project instructions from the environments selected for a sampling step."""

from pathlib import Path

from .environment_selection import TurnEnvironmentSnapshot

DEFAULT_PROJECT_DOC_MAX_BYTES = 32 * 1024
_DOCUMENT_SEPARATOR = "\n\n--- project-doc ---\n\n"


def load_project_instructions(
    environments: TurnEnvironmentSnapshot, *, max_bytes: int = DEFAULT_PROJECT_DOC_MAX_BYTES,
) -> str:
    remaining = max_bytes
    groups = []
    for entry in environments.turn_environments():
        if not remaining:
            break
        if entry.environment.is_remote():
            continue
        cwd = Path(entry.selection.cwd)
        ancestors = (cwd, *cwd.parents)
        root = next((ancestor for ancestor in ancestors if (ancestor / ".git").exists()), cwd)
        documents = []
        for directory in reversed(ancestors[:ancestors.index(root) + 1]):
            if not remaining:
                break
            for filename in ("AGENTS.override.md", "AGENTS.md"):
                path = directory / filename
                try:
                    if not path.is_file():
                        continue
                    with path.open("rb") as stream:
                        contents = stream.read(remaining)
                except OSError:
                    break
                text = contents.decode("utf-8", errors="replace")
                if text.strip():
                    documents.append(text)
                    remaining -= len(contents)
                break
        if documents:
            groups.append((entry.selection.environment_id, entry.selection.cwd, _DOCUMENT_SEPARATOR.join(documents)))
    if not groups:
        return ""
    if len(groups) == 1:
        _, cwd, text = groups[0]
        return f"# AGENTS.md instructions for {cwd}\n\n{text}"
    return "# AGENTS.md instructions\n\n" + _DOCUMENT_SEPARATOR.join(
        f"Environment `{environment_id}` at `{cwd}`\n\n{text}"
        for environment_id, cwd, text in groups
    )
