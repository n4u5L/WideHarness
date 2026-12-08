"""Local POSIX pipe and PTY transports for Linux and Android."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar

from .shell import LinuxShellEnvironment, TermuxShellEnvironment

if TYPE_CHECKING:
    from .unified_exec import PreparedExecCommand


_READ_SIZE = 64 * 1024
_EXIT_POLL_SECONDS = 0.025
_EXEC_CHILD = Path(__file__).resolve().with_name("_exec_child.py")
_PLATFORM_VARIABLES = frozenset({
    "ANDROID_ASSETS", "ANDROID_DATA", "ANDROID_ROOT", "ANDROID_STORAGE",
    "ANDROID_RUNTIME_ROOT", "ANDROID_ART_ROOT", "ANDROID_I18N_ROOT", "ANDROID_TZDATA_ROOT",
    "EXTERNAL_STORAGE", "ASEC_MOUNTPOINT", "LOOP_MOUNTPOINT",
    "BOOTCLASSPATH", "DEX2OATBOOTCLASSPATH", "SYSTEMSERVERCLASSPATH",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "TERMUX_VERSION",
})


class PosixExec:
    supports_split_output: ClassVar[bool] = True
    supports_tty: ClassVar[bool] = True

    async def start_process(self, prepared: PreparedExecCommand, /) -> _LocalProcess:
        if prepared.turn_environment.environment is not self:
            raise ValueError("prepared command belongs to a different execution environment")
        env = self._child_environment(prepared)
        return await (_spawn_pty if prepared.tty else _spawn_pipe)(prepared, env)


@dataclass(frozen=True, slots=True, kw_only=True)
class TermuxExecEnvironment(TermuxShellEnvironment, PosixExec):
    """A local executor with an immutable, trusted startup environment."""

    platform_environment: Mapping[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        TermuxShellEnvironment.__post_init__(self)
        platform = {k: v for k, v in self.platform_environment.items() if k in _PLATFORM_VARIABLES}
        if self.platform_environment.get("WIDEHARNESS_PRIVATE_RUNTIME") == "1":
            for key in ("LD_LIBRARY_PATH", "LD_PRELOAD"):
                if (value := self.platform_environment.get(f"WIDEHARNESS_TERMUX_{key}")) is not None:
                    platform[key] = value
        if any(not isinstance(value, str) or "\0" in value for value in platform.values()):
            raise ValueError("platform environment values must be strings without null characters")
        object.__setattr__(self, "platform_environment", MappingProxyType(platform))

    def _child_environment(self, prepared: PreparedExecCommand) -> dict[str, str]:
        search_path = dict.fromkeys((*self.search_path, self.prefix / "bin"))
        return {
            **self.platform_environment,
            "HOME": str(self.prefix.parent / "home"),
            "PREFIX": str(self.prefix),
            "TMPDIR": str(self.prefix / "tmp"),
            "PATH": ":".join(map(str, search_path)),
            "PWD": str(prepared.cwd),
            "NO_COLOR": "1",
            "TERM": "dumb",
            "LANG": "C.UTF-8",
            "LC_CTYPE": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "COLORTERM": "",
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "GH_PAGER": "cat",
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class LinuxExecEnvironment(LinuxShellEnvironment, PosixExec):
    platform_environment: Mapping[str, str] = field(repr=False)

    def _child_environment(self, prepared: PreparedExecCommand) -> dict[str, str]:
        return {**self.platform_environment, "PATH": self.search_path, "PWD": str(prepared.cwd),
                "TERM": "xterm-256color" if prepared.tty else "dumb", "GIT_PAGER": "cat"}


class _Fd:
    """Own one descriptor and at most one readiness waiter per direction."""

    def __init__(self, fd: int) -> None:
        self.fd: int | None = fd
        self._loop = asyncio.get_running_loop()
        self._waiters: dict[bool, asyncio.Future[None]] = {}

    async def ready(self, *, write: bool = False) -> None:
        fd = self.fd
        if fd is None:
            return
        if write in self._waiters:
            raise RuntimeError("descriptor already has a waiter in this direction")
        waiter = self._loop.create_future()
        self._waiters[write] = waiter
        add = self._loop.add_writer if write else self._loop.add_reader
        remove = self._loop.remove_writer if write else self._loop.remove_reader

        def wake() -> None:
            remove(fd)
            if not waiter.done():
                waiter.set_result(None)

        try:
            add(fd, wake)
            await waiter
        finally:
            self._waiters.pop(write)
            if self.fd is not None:
                remove(fd)

    def close(self) -> None:
        fd, self.fd = self.fd, None
        if fd is None:
            return
        for write, waiter in self._waiters.items():
            remove = self._loop.remove_writer if write else self._loop.remove_reader
            remove(fd)
            if not waiter.done():
                waiter.set_result(None)
        os.close(fd)

    async def read(self, n: int, *, tty: bool = False) -> bytes:
        while (fd := self.fd) is not None:
            try:
                return os.read(fd, n)
            except BlockingIOError:
                await self.ready()
            except OSError as error:
                if tty and error.errno == errno.EIO:
                    return b""
                raise
        return b""


class _LocalProcess:
    def __init__(
        self, process: subprocess.Popen[bytes], output: _Fd, *, tty: bool, stderr: _Fd | None = None,
    ) -> None:
        self._process = process
        self._output = output
        self._stderr = stderr
        self._tty = tty
        self._exit_task = asyncio.create_task(self._observe_exit())
        self._close_task: asyncio.Task[None] | None = None

    async def read_output(self) -> AsyncIterator[bytes]:
        while chunk := await self._output.read(_READ_SIZE, tty=self._tty):
            yield chunk
            await asyncio.sleep(0)

    async def read_stderr(self) -> AsyncIterator[bytes]:
        assert self._stderr is not None
        while chunk := await self._stderr.read(_READ_SIZE):
            yield chunk
            await asyncio.sleep(0)

    async def wait(self) -> int:
        return await asyncio.shield(self._exit_task)

    async def _observe_exit(self) -> int:
        if hasattr(os, "pidfd_open"):
            try:
                pidfd = _Fd(os.pidfd_open(self._process.pid))
            except (OSError, NotImplementedError):
                pass
            else:
                try:
                    await pidfd.ready()
                finally:
                    pidfd.close()

        # Keep the PID allocated until group cleanup, even if the leader exits
        # before descendants close their output descriptors.
        if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            while True:
                try:
                    status = os.waitid(os.P_PID, self._process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                except ChildProcessError:
                    self._process.poll()
                    raise
                except NotImplementedError:
                    break
                except OSError as error:
                    if error.errno not in (errno.ENOSYS, errno.EINVAL, errno.EPERM):
                        raise
                    break
                if status is not None:
                    return status.si_status if status.si_code == os.CLD_EXITED else -status.si_status
                await asyncio.sleep(_EXIT_POLL_SECONDS)

        while (code := self._process.poll()) is None:
            await asyncio.sleep(_EXIT_POLL_SECONDS)
        return code

    async def write(self, data: bytes, /) -> None:
        if not self._tty:
            raise BrokenPipeError("stdin is closed for a non-TTY process")
        pending = memoryview(data)
        while pending:
            if (fd := self._output.fd) is None:
                raise BrokenPipeError("the PTY is closed")
            try:
                written = os.write(fd, pending)
            except BlockingIOError:
                await self._output.ready(write=True)
            else:
                pending = pending[written:]

    def _signal_group(self, signum: signal.Signals) -> None:
        # Without WNOWAIT, poll may already have reaped the group leader.
        if self._process.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(self._process.pid, signum)

    async def interrupt(self) -> None:
        if self._tty:
            await self.write(b"\x03")
        else:
            self._signal_group(signal.SIGINT)

    async def terminate(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._terminate())
        await asyncio.shield(self._close_task)

    async def _terminate(self) -> None:
        try:
            self._signal_group(signal.SIGKILL)
            try:
                await self.wait()
            finally:
                self._process.poll()
        finally:
            self._output.close()
            if self._stderr is not None:
                self._stderr.close()


async def _start_owned_process(
    prepared: PreparedExecCommand, env: dict[str, str], output: _Fd, *,
    stdin: int, stdout: int, stderr: int, tty: bool, stderr_output: _Fd | None = None,
) -> _LocalProcess:
    if not sys.executable:
        raise OSError(errno.ENOSYS, "process startup requires a Python executable")
    status_reader, status_writer = os.pipe()
    status = _Fd(status_reader)
    handle = None
    try:
        try:
            os.set_blocking(status_reader, False)
            helper_environment = env.copy()
            linker_environment = {}
            if os.environ.get("WIDEHARNESS_PRIVATE_RUNTIME") == "1":
                for key in ("LD_LIBRARY_PATH", "LD_PRELOAD"):
                    if key in helper_environment:
                        linker_environment[key] = helper_environment.pop(key)
            process = subprocess.Popen(
                (sys.executable, "-I", "-S", "-B", str(_EXEC_CHILD), str(status_writer), str(os.getpid()),
                 "tty" if tty else "pipe", json.dumps(linker_environment), *prepared.argv),
                cwd=prepared.cwd, env=helper_environment, stdin=stdin, stdout=stdout, stderr=stderr,
                pass_fds=(status_writer,), start_new_session=True,
            )
            handle = _LocalProcess(process, output, tty=tty, stderr=stderr_output)
        finally:
            os.close(status_writer)
        reply = bytearray()
        while chunk := await status.read(4096):
            reply.extend(chunk)
        if reply != b"\0":
            message = reply.lstrip(b"\0").decode(errors="replace")
            raise OSError(message or "process startup helper exited before executing the command")
        return handle
    except BaseException:
        if handle is not None:
            await handle.terminate()
        raise
    finally:
        status.close()


async def _spawn_pipe(prepared: PreparedExecCommand, env: dict[str, str]) -> _LocalProcess:
    reader, writer = os.pipe()
    output = _Fd(reader)
    stderr = None
    stderr_writer = writer
    try:
        os.set_blocking(reader, False)
        if prepared.split_stderr:
            stderr_reader, stderr_writer = os.pipe()
            stderr = _Fd(stderr_reader)
            os.set_blocking(stderr_reader, False)
        return await _start_owned_process(
            prepared, env, output, stdin=subprocess.DEVNULL, stdout=writer,
            stderr=stderr_writer, tty=False, stderr_output=stderr,
        )
    except BaseException:
        output.close()
        if stderr is not None:
            stderr.close()
        raise
    finally:
        os.close(writer)
        if stderr_writer != writer:
            os.close(stderr_writer)


def _open_pty() -> tuple[int, int]:
    if hasattr(os, "openpty"):
        try:
            return os.openpty()
        except NotImplementedError:
            pass
        except OSError as error:
            if error.errno != errno.ENOSYS:
                raise

    # Match Termux JNI on runtimes without an openpty() wrapper.
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    try:
        grantpt, unlockpt, ptsname_r = libc.grantpt, libc.unlockpt, libc.ptsname_r
    except AttributeError as error:
        raise OSError(errno.ENOSYS, "Unix98 PTY allocation is unavailable") from error
    grantpt.argtypes = unlockpt.argtypes = (ctypes.c_int,)
    ptsname_r.argtypes = (ctypes.c_int, ctypes.POINTER(ctypes.c_char), ctypes.c_size_t)

    master = os.open("/dev/ptmx", os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
    try:
        for initialize in (grantpt, unlockpt):
            if initialize(master) != 0:
                code = ctypes.get_errno() or errno.EIO
                raise OSError(code, os.strerror(code))
        path = ctypes.create_string_buffer(256)
        status = ptsname_r(master, path, len(path))
        if status != 0:
            code = status if status > 0 else ctypes.get_errno() or errno.EIO
            raise OSError(code, os.strerror(code))
        slave = os.open(path.value, os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
        return master, slave
    except BaseException:
        os.close(master)
        raise


async def _spawn_pty(prepared: PreparedExecCommand, env: dict[str, str]) -> _LocalProcess:
    import termios

    master, slave = _open_pty()
    output = _Fd(master)
    try:
        os.set_blocking(master, False)
        termios.tcsetwinsize(slave, (24, 80))
        attrs = termios.tcgetattr(slave)
        attrs[0] = (attrs[0] | getattr(termios, "IUTF8", 0)) & ~(termios.IXON | termios.IXOFF)
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        return await _start_owned_process(prepared, env, output, stdin=slave, stdout=slave, stderr=slave, tty=True)
    except BaseException:
        output.close()
        raise
    finally:
        os.close(slave)
