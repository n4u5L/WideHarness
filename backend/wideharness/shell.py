"""POSIX shell arguments and shell discovery for a local Termux executor."""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Protocol, runtime_checkable


class ShellType(Enum):
    ZSH = "zsh"
    BASH = "bash"
    SH = "sh"


@dataclass(frozen=True, slots=True, kw_only=True)
class Shell:
    shell_type: ShellType
    shell_path: PurePosixPath

    def derive_exec_args(self, command: str, use_login_shell: bool) -> tuple[str, str, str]:
        return str(self.shell_path), "-lc" if use_login_shell else "-c", command


@dataclass(frozen=True, slots=True, kw_only=True)
class ShellInvocation:
    shell: Shell
    use_login_shell: bool


@runtime_checkable
class LocalShellEnvironment(Protocol):
    def default_user_shell(self) -> Shell: ...

    def get_shell_by_model_provided_path(self, shell_path: str, /) -> Shell: ...


def detect_shell_type(shell_path: str | PurePosixPath) -> ShellType | None:
    name = PurePosixPath(shell_path).name
    while name:
        try:
            return ShellType(name)
        except ValueError:
            stem = PurePosixPath(name).stem
            if stem == name:
                break
            name = stem
    return None


@dataclass(frozen=True, slots=True, kw_only=True)
class TermuxShellEnvironment:
    """Shell discovery bound to the local executor's startup configuration.

    Use its Termux PREFIX, absolute PATH entries and optional configured user
    shell. Do not search the coordinator's PATH or the command's workdir.
    """

    prefix: PurePosixPath
    search_path: tuple[PurePosixPath, ...] = ()
    user_shell: PurePosixPath | None = None

    def __post_init__(self) -> None:
        _require_absolute_path(self.prefix)
        if not isinstance(self.search_path, tuple):
            raise TypeError("search_path must be a tuple of absolute POSIX paths")
        for directory in self.search_path:
            _require_absolute_path(directory)
        if self.user_shell is not None:
            _require_absolute_path(self.user_shell)

    def is_remote(self) -> bool:
        return False

    def default_user_shell(self) -> Shell:
        if self.user_shell is not None:
            shell_type = detect_shell_type(self.user_shell)
            if shell_type is not None and (shell := self.get_shell(shell_type)) is not None:
                return shell
        for shell_type in (ShellType.BASH, ShellType.ZSH):
            if (shell := self.get_shell(shell_type)) is not None:
                return shell
        return self.ultimate_fallback_shell()

    def get_shell_by_model_provided_path(self, shell_path: str, /) -> Shell:
        # As in Codex, an override selects a type, never an executable path.
        shell_type = detect_shell_type(shell_path)
        if shell_type is not None and (shell := self.get_shell(shell_type)) is not None:
            return shell
        return self.ultimate_fallback_shell()

    def get_shell(self, shell_type: ShellType) -> Shell | None:
        if (
            self.user_shell is not None
            and detect_shell_type(self.user_shell) is shell_type
            and _is_executable(self.user_shell)
        ):
            return Shell(shell_type=shell_type, shell_path=self.user_shell)

        for directory in (*self.search_path, self.prefix / "bin"):
            candidate = directory / shell_type.value
            if _is_executable(candidate):
                return Shell(shell_type=shell_type, shell_path=candidate)
        return None

    def ultimate_fallback_shell(self) -> Shell:
        path = self.prefix / "bin" / "sh"
        if not _is_executable(path):
            raise FileNotFoundError(f"Termux fallback shell is not executable: {path}")
        return Shell(shell_type=ShellType.SH, shell_path=path)


def _require_absolute_path(path: PurePosixPath) -> None:
    if not isinstance(path, PurePosixPath):
        raise TypeError("expected a POSIX path")
    if not path.is_absolute() or "\0" in str(path):
        raise ValueError("expected an absolute POSIX path without null characters")


def _is_executable(path: PurePosixPath) -> bool:
    if os.name != "posix":
        return False
    local_path = Path(path)
    try:
        return local_path.is_file() and os.access(local_path, os.X_OK)
    except OSError:
        return False
