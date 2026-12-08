"""Parse and apply Codex-style patches in the local execution environment."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from typing import TypeVar

from .tool_name import ToolName


TOOL_NAME = ToolName(name="apply_patch")

_BEGIN = "*** Begin Patch"
_END = "*** End Patch"
_HEADER = re.compile(r"\*\*\* (Add|Delete|Update) File: (.+)")
_ENVIRONMENT = "*** Environment ID:"
_MOVE = "*** Move to: "
_EOF = "*** End of File"
_LINE_ENDING = re.compile(r"\r\n|\r|\n")
_V4A_LINE_ENDING = re.compile(r"(\r?\n)")
_Line = TypeVar("_Line")
_PUNCTUATION = str.maketrans({
    **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
    **dict.fromkeys("\u2018\u2019\u201a\u201b", "'"),
    **dict.fromkeys("\u201c\u201d\u201e\u201f", '"'),
    **dict.fromkeys("\u00a0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000", " "),
})
_OPERATIONS = {"create_file": "Add", "delete_file": "Delete", "update_file": "Update"}

_GRAMMAR = r"""
start: begin_patch hunk+ end_patch
begin_patch: "*** Begin Patch" LF
end_patch: "*** End Patch" LF?
hunk: add_hunk | delete_hunk | update_hunk
add_hunk: "*** Add File: " LINE LF add_line+
delete_hunk: "*** Delete File: " LINE LF
update_hunk: "*** Update File: " LINE LF move? change
move: "*** Move to: " LINE LF
add_line: "+" LINE? LF
change: (context | change_line)+ eof?
context: ("@@" | "@@ " LINE) LF
change_line: ("+" | "-" | " ") LINE? LF
eof: "*** End of File" LF
LINE: /[^\r\n]+/
LF: "\n"
""".strip()


def patch_grammar(multi_environment: bool) -> str:
    if multi_environment:
        return _GRAMMAR.replace(
            "start: begin_patch hunk+ end_patch",
            'start: begin_patch environment? hunk+ end_patch\nenvironment: "*** Environment ID: " LINE LF',
        )
    return _GRAMMAR


class PatchError(ValueError):
    """A patch cannot be parsed or verified against its input files."""


@dataclass(slots=True)
class _Chunk:
    anchors: list[str] = field(default_factory=list)
    header_count: int = 0
    old: list[str] = field(default_factory=list)
    new: list[str] = field(default_factory=list)
    context: list[tuple[int, int]] = field(default_factory=list)
    eof: bool = False

    def add_line(self, line: str) -> None:
        prefix, content = (line[:1], line[1:]) if line else (" ", "")
        if prefix == " ":
            self.context.append((len(self.old), len(self.new)))
        if prefix in (" ", "-"):
            self.old.append(content)
        if prefix in (" ", "+"):
            self.new.append(content)


@dataclass(slots=True)
class _Hunk:
    operation: str
    path: str
    contents: list[str] = field(default_factory=list)
    move_to: str | None = None
    chunks: list[_Chunk] = field(default_factory=list)
    v4a: bool = False
    newline: str = "\n"


@dataclass(frozen=True, slots=True)
class Patch:
    environment_id: str | None
    hunks: tuple[_Hunk, ...]


def parse_patch(text: str) -> Patch:
    # The wire grammar uses LF or CRLF. Preserve content whitespace after line markers.
    lines = text.strip().replace("\r\n", "\n").split("\n")
    if len(lines) >= 4 and lines[0] in ("<<EOF", "<<'EOF'", '<<"EOF"') and lines[-1].endswith("EOF"):
        lines = lines[1:-1]
    if lines[0].strip() != _BEGIN or lines[-1].strip() != _END:
        raise PatchError(f"The patch must start with '{_BEGIN}' and end with '{_END}'")

    hunks: list[_Hunk] = []
    environment_id = None
    hunk = None
    for number, line in enumerate(lines[1:-1], 2):
        marker = line.rstrip() if hunk is not None and hunk.operation == "Update" else line.strip()
        if hunk is None and marker.startswith(_ENVIRONMENT):
            value = marker[len(_ENVIRONMENT):].strip()
            if environment_id is not None or not value:
                raise PatchError(f"Line {number}: provide one nonempty environment ID")
            environment_id = value
        elif (header := _HEADER.fullmatch(marker)) is not None:
            if hunk is not None:
                _validate_hunk(hunk)
            hunk = _Hunk(*header.groups())
            hunks.append(hunk)
        elif hunk is None or hunk.operation == "Delete":
            raise PatchError(f"Line {number}: expected Add File, Delete File, or Update File")
        elif hunk.operation == "Add":
            if not line.startswith("+"):
                raise PatchError(f"Line {number}: added lines must start with '+'")
            hunk.contents.append(line[1:])
        else:
            _parse_update_line(hunk, line, number)
    if hunk is None:
        raise PatchError("No files were modified")
    _validate_hunk(hunk)
    return Patch(environment_id, tuple(hunks))


def _operation_fields(value: object) -> tuple[str, str, str]:
    if not isinstance(value, dict):
        raise PatchError("Expected a patch operation object")
    kind, path, diff = value.get("type"), value.get("path"), value.get("diff")
    if not isinstance(kind, str) or kind not in _OPERATIONS:
        raise PatchError("Expected a create_file, update_file or delete_file operation")
    if not isinstance(path, str) or not path.strip() or any(char in path for char in "\r\n\0"):
        raise PatchError("Expected a single nonempty file path")
    if kind == "delete_file":
        if diff is not None:
            raise PatchError("A delete_file operation does not take a diff")
        diff = ""
    if not isinstance(diff, str):
        raise PatchError(f"Expected a V4A diff for {kind}")
    return _OPERATIONS[kind], path, diff


def parse_patch_operation(value: object) -> Patch:
    """Parse the V4A body of a single-file operation from the Responses API."""
    action, path, diff = _operation_fields(value)
    hunk = _Hunk(action, path, v4a=True, newline="\r\n" if "\r\n" in diff else "\n")
    lines = diff.replace("\r\n", "\n").removesuffix("\n").split("\n") if diff else []
    for number, line in enumerate(lines, 1):
        line = line.rstrip("\r")
        if action == "Add":
            if not line.startswith("+"):
                raise PatchError(f"Line {number}: added lines must start with '+'")
            hunk.contents.append(line[1:])
        else:
            _parse_update_line(hunk, line, number)
    _validate_hunk(hunk)
    return Patch(None, (hunk,))


def operation_patch_text(value: object) -> str:
    """Project operation arguments for display and history on other protocols."""
    action, path, diff = _operation_fields(value)
    header = f"{_BEGIN}\n*** {action} File: {path}\n"
    if diff:
        header += diff if diff.endswith("\n") else diff + "\n"
    return header + _END


def _validate_hunk(hunk: _Hunk) -> None:
    if hunk.operation == "Update" and (not hunk.chunks or not (hunk.chunks[-1].old or hunk.chunks[-1].new)):
        raise PatchError(f"Update hunk for {hunk.path!r} does not contain any lines")


def _parse_update_line(hunk: _Hunk, line: str, number: int) -> None:
    marker = line.rstrip()
    chunk = hunk.chunks[-1] if hunk.chunks else None
    if marker == "@@" or marker.startswith("@@ "):
        if chunk is None or chunk.old or chunk.new:
            chunk = _Chunk()
            hunk.chunks.append(chunk)
        elif not hunk.v4a:
            raise PatchError(f"Line {number}: the preceding context marker has no lines")
        chunk.header_count += 1
        if marker.startswith("@@ "):
            chunk.anchors.append(marker[3:])
        return
    if chunk is not None and chunk.eof:
        if not marker:
            return
        raise PatchError(f"Line {number}: expected a context marker after '{_EOF}'")
    if chunk is None and not hunk.v4a and hunk.move_to is None and marker.startswith(_MOVE):
        hunk.move_to = marker[len(_MOVE):]
    elif marker == _EOF:
        if chunk is not None and not (chunk.old or chunk.new):
            raise PatchError(f"Line {number}: update hunk does not contain any lines")
        if chunk is not None:
            chunk.eof = True
    elif not line or line[0] in " +-":
        if chunk is None:
            chunk = _Chunk()
            hunk.chunks.append(chunk)
        chunk.add_line(line)
    else:
        raise PatchError(f"Line {number}: update lines must start with a space, '+' or '-'")


def _seek(
    lines: list[str], pattern: list[str], start: int, eof: bool = False, *, normalize_punctuation: bool = True,
) -> int | None:
    if not pattern:
        return start
    last = len(lines) - len(pattern)
    start = max(start, last) if eof else start
    normalizers: tuple[Callable[[str], str] | None, ...] = (None, str.rstrip, str.strip)
    if normalize_punctuation:
        normalizers += (lambda line: line.strip().translate(_PUNCTUATION),)
    for normalize in normalizers:
        wanted = pattern if normalize is None else list(map(normalize, pattern))
        for index in range(start, last + 1):
            candidate = lines[index:index + len(pattern)]
            if normalize is not None:
                candidate = list(map(normalize, candidate))
            if candidate == wanted:
                return index
    return None


def _advance_to_anchor(lines: list[str], anchor: str, cursor: int, *, allow_previous: bool) -> int | None:
    for normalize in (None, str.strip):
        expected = normalize(anchor) if normalize else anchor
        start = 0 if allow_previous else cursor
        for index in range(start, len(lines)):
            line = normalize(lines[index]) if normalize else lines[index]
            if line == expected:
                return max(cursor, index + 1)
    return None


def _find_replacements(lines: list[str], hunk: _Hunk) -> list[tuple[int, int, list[str]]]:
    replacements: list[tuple[int, int, list[str]]] = []
    # V4A retains a synthetic empty line after a final newline for joining, but
    # excludes that line when choosing the actual end of the file.
    eof_lines = lines[:-1] if hunk.v4a and lines[-1:] == [""] else lines
    cursor = 0
    for chunk in hunk.chunks:
        for index, anchor in enumerate(chunk.anchors):
            if hunk.v4a:
                next_cursor = _advance_to_anchor(lines, anchor, cursor, allow_previous=index == 0)
                if next_cursor is None and chunk.header_count > 1:
                    raise PatchError(f"Failed to find context {anchor!r} in {hunk.path}")
                if next_cursor is not None:
                    cursor = next_cursor
            else:
                match = _seek(lines, [anchor], cursor)
                if match is None:
                    raise PatchError(f"Failed to find context {anchor!r} in {hunk.path}")
                cursor = match + 1
        old, new = chunk.old, chunk.new
        if not old:
            location = cursor if hunk.v4a and not chunk.eof else len(eof_lines)
            replacements.append((location, 0, new))
            if hunk.v4a:
                cursor = location
            continue
        if hunk.v4a:
            if chunk.eof:
                match = _seek(eof_lines, old, 0, eof=True, normalize_punctuation=False)
                if match is None:
                    match = _seek(eof_lines, old, min(cursor, len(eof_lines)), normalize_punctuation=False)
            else:
                match = _seek(lines, old, cursor, normalize_punctuation=False)
        else:
            match = _seek(lines, old, cursor, chunk.eof)
        if match is None and not hunk.v4a and old[-1] == "":
            old = old[:-1]
            if new and new[-1] == "":
                new = new[:-1]
            match = _seek(lines, old, cursor, chunk.eof)
        if match is None:
            expected = "\n".join(chunk.old)
            raise PatchError(f"Failed to find expected lines in {hunk.path}:\n{expected}")
        old_start = new_start = 0
        for old_context, new_context in chunk.context:
            if old_context >= len(old) or new_context >= len(new):
                break
            if old_start != old_context or new_start != new_context:
                replacements.append((match + old_start, old_context - old_start, new[new_start:new_context]))
            old_start, new_start = old_context + 1, new_context + 1
        if old_start != len(old) or new_start != len(new):
            replacements.append((match + old_start, len(old) - old_start, new[new_start:]))
        cursor = match + len(old)
    return replacements


def _merge_lines(
    original: list[_Line], replacements: list[tuple[int, int, list[_Line]]], path: str,
) -> list[_Line]:
    output = []
    cursor = 0
    for start, removed, inserted in replacements:
        if start < cursor:
            raise PatchError(f"Overlapping changes in {path}")
        output.extend(original[cursor:start])
        output.extend(inserted)
        cursor = start + removed
    output.extend(original[cursor:])
    return output


def _update(source: str, hunk: _Hunk) -> str:
    if hunk.v4a:
        newline = hunk.newline
        if "\n" in source:
            newline = "\r\n" if "\r\n" in source else "\n"
        parts = _V4A_LINE_ENDING.split(source)
        lines = parts[::2]
        original = list(zip(lines, [*parts[1::2], newline], strict=True))
        replacements = [
            (start, removed, [(line, newline) for line in inserted])
            for start, removed, inserted in _find_replacements(lines, hunk)
        ]
        updated = _merge_lines(original, replacements, hunk.path)
        if not updated:
            return ""
        # V4A's synthetic trailing line represents a final separator.
        final_line, _ = updated.pop()
        return "".join(line + ending for line, ending in updated) + final_line

    # Codex patches retain each original line terminator and add one to insertions.
    lines = []
    endings = []
    start = 0
    for match in _LINE_ENDING.finditer(source):
        lines.append(source[start:match.start()])
        endings.append(match[0])
        start = match.end()
    preferred = endings[0] if endings else hunk.newline
    if start < len(source):
        lines.append(source[start:])
        endings.append("")
    original = [line + ending for line, ending in zip(lines, endings)]
    replacements = [
        (start, removed, [line + preferred for line in inserted])
        for start, removed, inserted in _find_replacements(lines, hunk)
    ]
    replacements.sort(key=lambda replacement: replacement[0])
    if endings and not endings[-1] and replacements:
        location, removed, inserted = replacements[-1]
        if inserted and location + removed == len(lines):
            if location == len(lines):
                original[-1] += preferred
            inserted[-1] = inserted[-1].removesuffix(preferred)
    return "".join(_merge_lines(original, replacements, hunk.path))


@dataclass(frozen=True, slots=True)
class _FileChange:
    hunk: _Hunk
    path: Path
    target: Path
    contents: str | None
    original: str | None


def _read_text(path: Path) -> str:
    if not path.is_file():
        raise PatchError(f"Expected a regular file at {path}")
    return path.read_bytes().decode("utf-8")


def _verify(patch: Patch, cwd: Path, workspace_roots: tuple[Path, ...] | None) -> list[_FileChange]:
    changes = []
    overlay: dict[Path, str | None] = {}
    for hunk in patch.hunks:
        path = cwd / hunk.path
        if workspace_roots is not None and path.drive:
            relative = path.parts[1:]
            if path.is_reserved() or any(":" in part or (part not in (".", "..") and part.endswith((".", " ")))
                                         for part in relative):
                raise PatchError(f"Invalid Windows workspace file path: {hunk.path}")
        # An unlink removes the last path component, while a write follows it.
        if hunk.operation == "Delete":
            target = path.parent.resolve() / path.name
        else:
            target = (cwd / hunk.move_to).resolve() if hunk.move_to else path.resolve()
        if workspace_roots is not None:
            if target.name in ("", "..") or not any(target.is_relative_to(root) for root in workspace_roots):
                raise PatchError(f"Path is outside the selected workspace: {hunk.path}")
        original = None
        if hunk.operation == "Delete":
            if overlay.get(target, "") is None or (target not in overlay and not (path.is_file() or path.is_symlink())):
                raise PatchError(f"Expected a file to delete at {hunk.path}")
            contents = None
        elif hunk.operation == "Add":
            if target.exists() and not target.is_file():
                raise PatchError(f"Cannot add a file over a non-regular path at {hunk.path}")
            if hunk.v4a:
                contents = hunk.newline.join(hunk.contents)
            else:
                contents = "".join(line + hunk.newline for line in hunk.contents)
        else:
            source_path = path.resolve()
            source = overlay[source_path] if source_path in overlay else _read_text(source_path)
            if source is None or target.is_dir():
                raise PatchError(f"Invalid source or target for updating {hunk.path}")
            original = source
            contents = _update(source, hunk)
            if hunk.move_to:
                if target == source_path:
                    raise PatchError(f"Move destination resolves to the source file {hunk.path}")
                overlay[source_path] = None
        overlay[target] = contents
        changes.append(_FileChange(hunk, path, target, contents, original))
    return changes


def _write(path: Path, content: str, mode: int | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Replace from the same directory so a failed write does not truncate the target.
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        name = Path(temporary.name)
        try:
            temporary.write(content.encode("utf-8"))
            temporary.close()
            if mode is not None:
                name.chmod(mode)
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


def apply_patch(
    patch: Patch, cwd: Path, *, cancelled: Event | None = None,
    workspace_roots: tuple[Path, ...] | None = None,
) -> dict:
    if cancelled is not None and cancelled.is_set():
        return {"changes": [], "error": "Patch interrupted"}
    roots = None if workspace_roots is None else tuple(root.resolve() for root in workspace_roots)
    changes = _verify(patch, cwd, roots)
    applied = []
    for change in changes:
        if cancelled is not None and cancelled.is_set():
            return {"changes": applied, "error": "Patch interrupted"}
        hunk, source, target, contents = change.hunk, change.path, change.target, change.contents
        entry = {"operation": hunk.operation.lower(), "path": hunk.path}
        try:
            if contents is None:
                target.unlink()
            else:
                if change.original is not None and _read_text(source) != change.original:
                    raise PatchError(f"File changed after validation: {hunk.path}")
                mode_path = source if hunk.operation == "Update" else target
                mode = stat.S_IMODE(mode_path.stat().st_mode) if mode_path.exists() else None
                _write(target, contents, mode)
                if hunk.move_to:
                    entry["move_to"] = hunk.move_to
                    try:
                        source.unlink()
                    except OSError:
                        return {"changes": [*applied, {**entry, "source_removed": False}],
                                "error": f"Wrote {hunk.move_to}, but could not remove {hunk.path}"}
        except (OSError, ValueError) as error:
            return {"changes": applied, "error": str(error)}
        applied.append(entry)
    return {"changes": applied}
