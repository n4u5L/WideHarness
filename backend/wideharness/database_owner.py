"""Lifetime ownership of one local conversation database."""

import os
from pathlib import Path
from typing import BinaryIO


class DatabaseOwnedError(RuntimeError):
    code = "already_owned"

    def __init__(self) -> None:
        super().__init__("对话数据库仍由另一个后端进程使用")


def acquire_database(path: Path) -> BinaryIO:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never remove the sidecar. Contenders must open the same file after a crash.
    lock = path.with_name(path.name + ".owner.lock").open("ab")
    try:
        if os.name == "nt":
            from .windows_native import lock_file

            lock_file(lock.fileno())
        else:
            from fcntl import LOCK_EX, LOCK_NB, flock

            flock(lock, LOCK_EX | LOCK_NB)
    except BaseException as error:
        lock.close()
        if isinstance(error, BlockingIOError) or getattr(error, "winerror", None) in (32, 33):
            raise DatabaseOwnedError() from error
        raise
    return lock
