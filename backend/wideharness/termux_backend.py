"""Configure the shared backend for the Android host's private runtime."""

import os
from collections.abc import Mapping
from pathlib import Path

from .backend import Backend, TurnSubmissionError
from .database_owner import acquire_database
from .local_exec import TermuxExecEnvironment


class TermuxBackend(Backend):
    def __init__(
        self, *, prefix: str | None = None, environ: Mapping[str, str] | None = None,
        database_path: Path | None = None, event_sink=None,
    ) -> None:
        if os.name != "posix":
            raise OSError("the Termux backend requires a POSIX host")
        environment = os.environ if environ is None else environ
        prefix = environment.get("PREFIX") if prefix is None else prefix
        if not prefix or not Path(prefix).is_absolute():
            raise ValueError("set PREFIX to the absolute Termux installation directory")
        root = Path(prefix)
        user_shell = Path(shell) if (shell := environment.get("SHELL")) else None
        executor = TermuxExecEnvironment(
            prefix=root, search_path=(root / "bin", root / "bin" / "applets", Path("/system/bin")),
            user_shell=user_shell if user_shell is not None and user_shell.is_absolute() else None,
            platform_environment=environment,
        )
        executor.default_user_shell()
        database_path = (database_path or Path(environment.get("WIDEHARNESS_DATABASE") or
                         root / "var" / "lib" / "wideharness" / "conversations.sqlite3")).resolve()
        super().__init__(
            executor=executor, environment_id="termux", default_cwd=Path.cwd(),
            database_path=database_path, database_lock=acquire_database(database_path), event_sink=event_sink,
            report_turn_cleanup=True,
            image_directory=database_path.parent / "chat-images",
        )
