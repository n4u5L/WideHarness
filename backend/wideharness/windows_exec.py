"""Windows pipes and ConPTY, with a Job assigned during process creation."""

from __future__ import annotations

import _winapi
import asyncio
import base64
import ctypes as C
import ntpath
import os
import subprocess
from asyncio import windows_utils
from contextlib import ExitStack
from ctypes import wintypes as W
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, ClassVar

from .exec_process import ProcessNotStarted
from .windows_native import INVALID_HANDLE, bind, check, close_handle, kernel

if TYPE_CHECKING:
    from .unified_exec import PreparedExecCommand


class _StartupInfo(C.Structure):
    _fields_ = [
        ("size", W.DWORD), ("reserved", W.LPWSTR), ("desktop", W.LPWSTR), ("title", W.LPWSTR),
        *((name, W.DWORD) for name in ("x", "y", "xsize", "ysize", "xchars", "ychars", "fill", "flags")),
        ("show", W.WORD), ("reserved_size", W.WORD), ("reserved_bytes", C.c_void_p),
        ("stdin", W.HANDLE), ("stdout", W.HANDLE), ("stderr", W.HANDLE), ("attributes", C.c_void_p),
    ]


class _ProcessInfo(C.Structure):
    _fields_ = [("process", W.HANDLE), ("thread", W.HANDLE), ("pid", W.DWORD), ("tid", W.DWORD)]


class _JobLimits(C.Structure):
    _fields_ = [("process_time", C.c_longlong), ("job_time", C.c_longlong), ("flags", W.DWORD),
                ("min_working_set", C.c_size_t), ("max_working_set", C.c_size_t),
                ("active_process_limit", W.DWORD), ("affinity", C.c_size_t),
                ("priority", W.DWORD), ("scheduling", W.DWORD)]


class _ExtendedJobLimits(C.Structure):
    _fields_ = [("limits", _JobLimits), ("io", C.c_ulonglong * 6), ("memory", C.c_size_t * 4)]


class _JobAccounting(C.Structure):
    _fields_ = [("times", C.c_longlong * 4), ("faults", W.DWORD), ("total", W.DWORD),
                ("active", W.DWORD), ("terminated", W.DWORD)]


class _Coord(C.Structure):
    _fields_ = [("x", C.c_short), ("y", C.c_short)]


_create_job = bind(kernel, "CreateJobObjectW", W.HANDLE, C.c_void_p, W.LPCWSTR)
_set_job = bind(kernel, "SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
_query_job = bind(kernel, "QueryInformationJobObject", W.BOOL, W.HANDLE, C.c_int,
                  C.c_void_p, W.DWORD, C.c_void_p)
_terminate_job = bind(kernel, "TerminateJobObject", W.BOOL, W.HANDLE, W.UINT)
_init_attributes = bind(kernel, "InitializeProcThreadAttributeList", W.BOOL, C.c_void_p,
                        W.DWORD, W.DWORD, C.POINTER(C.c_size_t))
_delete_attributes = bind(kernel, "DeleteProcThreadAttributeList", None, C.c_void_p)
_update_attributes = bind(kernel, "UpdateProcThreadAttribute", W.BOOL, C.c_void_p, W.DWORD,
                          C.c_size_t, C.c_void_p, C.c_size_t, C.c_void_p, C.c_void_p)
_create_process = bind(kernel, "CreateProcessW", W.BOOL, W.LPCWSTR, W.LPWSTR,
                       C.c_void_p, C.c_void_p, W.BOOL, W.DWORD, C.c_void_p, W.LPCWSTR,
                       C.POINTER(_StartupInfo), C.POINTER(_ProcessInfo))
_create_console = bind(kernel, "CreatePseudoConsole", W.LONG, _Coord, W.HANDLE, W.HANDLE,
                       W.DWORD, C.POINTER(W.HANDLE))
_close_console = bind(kernel, "ClosePseudoConsole", None, W.HANDLE)
_release_console = bind(kernel, "ReleasePseudoConsole", W.LONG, W.HANDLE)

_JOB_LIST = 0x2000D
_HANDLE_LIST = 0x20002
_PSEUDOCONSOLE = 0x20016
_READ_SIZE = 64 * 1024


@dataclass(frozen=True, slots=True)
class PowerShell:
    path: Path

    def derive_exec_args(self, command: str, use_login_shell: bool) -> tuple[str, ...]:
        preamble = ("[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
                    "$OutputEncoding = [Console]::OutputEncoding; $ProgressPreference = 'SilentlyContinue'; ")
        encoded = base64.b64encode((preamble + command).encode("utf-16-le")).decode("ascii")
        profile = () if use_login_shell else ("-NoProfile",)
        return str(self.path), "-NoLogo", *profile, "-EncodedCommand", encoded


@dataclass(frozen=True, slots=True, kw_only=True)
class WindowsExecEnvironment:
    shell: PowerShell
    platform_environment: dict[str, str]
    supports_tty: ClassVar[bool] = True
    supports_split_output: ClassVar[bool] = True

    def is_remote(self) -> bool:
        return False

    def resolve_workdir(self, base: PurePath, workdir: str) -> Path:
        path = Path(ntpath.normpath(base / workdir))
        if not path.is_absolute():
            raise ValueError("workdir must be absolute or relative to the session directory")
        return path

    def default_user_shell(self) -> PowerShell:
        return self.shell

    def get_shell_by_model_provided_path(self, shell_path: str, /) -> PowerShell:
        if Path(shell_path).stem.casefold() not in ("powershell", "pwsh", self.shell.path.stem.casefold()):
            raise ValueError("the configured Windows shell is PowerShell")
        return self.shell

    async def start_process(self, prepared: PreparedExecCommand, /) -> _WindowsProcess:
        if prepared.turn_environment.environment is not self:
            raise ValueError("prepared command belongs to a different execution environment")
        env = {**self.platform_environment, "PYTHONIOENCODING": "utf-8", "GIT_PAGER": "cat"}
        return _spawn(prepared, env)


def _assign_job(attributes, jobs) -> None:
    if not _update_attributes(attributes, 0, _JOB_LIST, jobs, C.sizeof(jobs), None, None):
        raise ProcessNotStarted(str(C.WinError(C.get_last_error())))


def _pipe(owned: ExitStack, child_ends: ExitStack, *, input_pipe: bool = False):
    reader, writer = windows_utils.pipe(overlapped=(not input_pipe, input_pipe))
    parent, child = (writer, reader) if input_pipe else (reader, writer)
    parent = windows_utils.PipeHandle(parent)
    owned.callback(parent.close)
    child_ends.callback(close_handle, child)
    return parent, child


def _spawn(prepared: PreparedExecCommand, env: dict[str, str]) -> _WindowsProcess:
    with ExitStack() as owned, ExitStack() as child_ends:
        job = check(_create_job(None, None))
        owned.callback(close_handle, job)
        limits = _ExtendedJobLimits()
        limits.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        check(_set_job(job, 9, C.byref(limits), C.sizeof(limits)))
        jobs = (W.HANDLE * 1)(job)
        output, stdout = _pipe(owned, child_ends)
        stdin_pipe = stderr_pipe = console = None
        startup = _StartupInfo(size=C.sizeof(_StartupInfo))
        startup.flags = 0x100  # STARTF_USESTDHANDLES
        if prepared.tty:
            stdin_pipe, stdin = _pipe(owned, child_ends, input_pipe=True)
            handle = W.HANDLE()
            status = _create_console(_Coord(80, 24), stdin, stdout, 0, C.byref(handle))
            if status < 0:
                raise OSError(f"CreatePseudoConsole failed (0x{status & 0xffffffff:08x})")
            console = handle.value
            owned.callback(_close_console, console)
            startup.stdin = startup.stdout = startup.stderr = INVALID_HANDLE
            second = (_PSEUDOCONSOLE, console, C.sizeof(W.HANDLE))
        else:
            stdin = _winapi.CreateFile("NUL", _winapi.GENERIC_READ, 3, 0, _winapi.OPEN_EXISTING, 0, 0)
            child_ends.callback(close_handle, stdin)
            stderr = stdout
            if prepared.split_stderr:
                stderr_pipe, stderr = _pipe(owned, child_ends)
            inherited = tuple(dict.fromkeys((stdin, stdout, stderr)))
            for handle in inherited:
                os.set_handle_inheritable(handle, True)
            handles = (W.HANDLE * len(inherited))(*inherited)
            startup.stdin, startup.stdout, startup.stderr = stdin, stdout, stderr
            second = (_HANDLE_LIST, C.cast(handles, C.c_void_p), C.sizeof(handles))

        size = C.c_size_t()
        _init_attributes(None, 2, 0, C.byref(size))
        attributes = C.create_string_buffer(size.value)
        check(_init_attributes(attributes, 2, 0, C.byref(size)))
        child_ends.callback(_delete_attributes, attributes)
        _assign_job(attributes, jobs)
        key, value, width = second
        check(_update_attributes(attributes, 0, key, value, width, None, None))
        startup.attributes = C.cast(attributes, C.c_void_p)
        command = C.create_unicode_buffer(subprocess.list2cmdline(prepared.argv))
        environment = C.create_unicode_buffer("\0".join(
            f"{key}={value}" for key, value in sorted(env.items(), key=lambda pair: pair[0].upper())
        ) + "\0")
        info = _ProcessInfo()
        flags = 0x80000 | 0x400  # EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
        if not console:
            flags |= 0x08000000  # CREATE_NO_WINDOW
        if not _create_process(prepared.program, command, None, None, not console, flags, environment,
                               str(prepared.cwd), C.byref(startup), C.byref(info)):
            raise ProcessNotStarted(str(C.WinError(C.get_last_error())))
        owned.callback(close_handle, info.process)
        child_ends.callback(close_handle, info.thread)
        child_ends.close()
        if console and (status := _release_console(console)) < 0:
            check(_terminate_job(job, 1))
            raise OSError(f"ReleasePseudoConsole failed (0x{status & 0xffffffff:08x})")
        result = _WindowsProcess(info.process, job, output, stderr_pipe, stdin_pipe, console)
        owned.pop_all()
        return result


class _WindowsProcess:
    def __init__(self, process, job, output, stderr, stdin, console) -> None:
        self._proactor = asyncio.get_running_loop()._proactor
        self._process, self._job, self._console = process, job, console
        self._stdout, self._stderr, self._stdin = output, stderr, stdin
        self._after_cr = False
        self._readers = {output, stderr} - {None}
        self._drained = asyncio.Event()
        self._exit = asyncio.create_task(self._wait())
        self._closing: asyncio.Task[None] | None = None

    async def _read(self, pipe):
        try:
            while data := await self._proactor.recv(pipe, _READ_SIZE):
                yield data
        finally:
            self._readers.discard(pipe)
            if not self._readers:
                self._drained.set()

    def read_output(self):
        return self._read(self._stdout)

    def read_stderr(self):
        return self._read(self._stderr)

    async def _wait(self) -> int:
        await self._proactor.wait_for_handle(self._process)
        return _winapi.GetExitCodeProcess(self._process)

    async def wait(self) -> int:
        return await asyncio.shield(self._exit)

    async def write(self, data: bytes, /) -> None:
        if self._stdin is None:
            raise BrokenPipeError("stdin is closed for a non-TTY process")
        # A console Enter is CR. Keep CRLF folding state across write_stdin calls.
        normalized = bytearray()
        for byte in data:
            if byte != 10 or not self._after_cr:
                normalized.append(13 if byte == 10 else byte)
            self._after_cr = byte == 13
        if normalized:
            await self._proactor.send(self._stdin, bytes(normalized))

    async def interrupt(self) -> None:
        await self.write(b"\x03")

    def _close_console(self) -> None:
        if self._console is not None:
            _close_console(self._console)
            self._console = None

    async def terminate(self) -> None:
        if self._closing is None:
            self._closing = asyncio.create_task(self._terminate())
        await asyncio.shield(self._closing)

    async def _terminate(self) -> None:
        try:
            check(_terminate_job(self._job, 1))
            await self.wait()
            accounting = _JobAccounting()
            async with asyncio.timeout(5):
                while True:
                    check(_query_job(self._job, 1, C.byref(accounting), C.sizeof(accounting), None))
                    if not accounting.active:
                        break
                    await asyncio.sleep(0.01)
            async with asyncio.timeout(5):
                await self._drained.wait()
        finally:
            self._close_console()
            for pipe in (self._stdin, self._stdout, self._stderr):
                if pipe is not None:
                    pipe.close()
            close_handle(self._process)
            close_handle(self._job)
