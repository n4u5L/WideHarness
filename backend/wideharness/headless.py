"""Run the desktop backend as a same-account, local service."""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import signal
import socket
import stat
import struct
import sys
from pathlib import Path

from .database_owner import acquire_database
from .worker import Output, WorkerConnection, frame, read_stream, write_stream

MAX_CONNECTIONS = 8


class StartupError(RuntimeError):
    code = "startup_error"


class DependencyError(StartupError):
    code = "dependency_error"


class DesktopService:
    def __init__(self) -> None:
        self._connections: dict[asyncio.Task[None], Output] = {}

    def attach(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self._connections) >= MAX_CONNECTIONS:
            writer.transport.abort()
            return
        if sys.platform == "linux":
            peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _, uid, _ = struct.unpack("3i", peer)
            if uid != os.getuid():
                writer.transport.abort()
                return
        output = Output(lambda data: write_stream(writer, data), writer.transport.abort)
        task = asyncio.create_task(self._serve_connection(reader, writer, output))
        self._connections[task] = output
        task.add_done_callback(self._connections.pop)

    async def _serve_connection(self, reader, writer, output: Output) -> None:
        output.send(frame({"ready": True}))
        try:
            await WorkerConnection(self.backend, output).run(lambda: read_stream(reader))
        except (EOFError, OSError, ValueError, TimeoutError):
            pass
        finally:
            await output.close()
            writer.transport.abort()

    def publish(self, event: dict) -> None:
        if not self._connections:
            return
        try:
            payload = frame(event)
        except ValueError:
            for output in self._connections.values():
                output.abort()
            return
        for output in self._connections.values():
            output.send(payload)

    async def close(self) -> None:
        connections = tuple(self._connections.items())
        for task, output in connections:
            output.abort()
            task.cancel()
        await asyncio.gather(*(entry for task, output in connections for entry in (task, output.close())),
                             return_exceptions=True)
        await self.backend.close()


def _executor(shell_path: str | None):
    env = dict(os.environ)
    if sys.platform == "linux":
        from .local_exec import LinuxExecEnvironment
        from .shell import detect_shell_type

        search_path = os.pathsep.join(part for part in os.get_exec_path(env) if Path(part).is_absolute())
        shell = shell_path or env.get("SHELL")
        path = Path(shell) if shell else None
        if shell_path and (not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK)
                           or detect_shell_type(path) is None):
            raise DependencyError("the configured Linux shell must be an executable bash, zsh or sh")
        executor = LinuxExecEnvironment(search_path=search_path, user_shell=path, platform_environment=env)
    elif sys.platform == "win32":
        from .windows_exec import PowerShell, WindowsExecEnvironment

        if sys.getwindowsversion().build < 26100:
            raise DependencyError("Windows 11 24H2 or newer is required for ConPTY cleanup")
        path = Path(shell_path) if shell_path else Path(
            shutil.which("powershell.exe") or Path(env["SystemRoot"]) /
            "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        )
        if not path.is_absolute() or not path.is_file() or path.stem.casefold() not in {"powershell", "pwsh"}:
            raise DependencyError("the configured Windows shell must be an absolute path to powershell.exe or pwsh.exe")
        executor = WindowsExecEnvironment(shell=PowerShell(path), platform_environment=env)
    else:
        raise StartupError("desktop backends support Windows and Linux")
    try:
        executor.default_user_shell()
    except OSError as error:
        raise DependencyError(str(error)) from error
    return executor


class UnixListener:
    @classmethod
    async def start(cls, endpoint: str, connected):
        path = Path(endpoint).absolute()
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        owner = path.parent.stat()
        if owner.st_uid != os.getuid() or stat.S_IMODE(owner.st_mode) & 0o077:
            raise StartupError("the socket must be in a directory private to the current account (0700)")
        lock = acquire_database(path)
        try:
            if path.exists() or path.is_symlink():
                if not stat.S_ISSOCK(path.lstat().st_mode):
                    raise StartupError("the endpoint path already exists and is not a socket")
                path.unlink()
            server = await asyncio.start_unix_server(connected, path)
        except BaseException:
            lock.close()
            raise
        result = cls()
        result._path, result._lock, result._server = path, lock, server
        return result

    def stop_accepting(self) -> None:
        self._server.close()

    async def close(self) -> None:
        try:
            self.stop_accepting()
            await self._server.wait_closed()
            self._path.unlink(missing_ok=True)
        finally:
            self._lock.close()

    async def wait_closed(self) -> None:
        await self._server.serve_forever()


async def connect(endpoint: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect a headless client to the local endpoint using the shared frames."""
    if sys.platform == "win32":
        from .windows_pipe import open_pipe

        return await open_pipe(endpoint)
    return await asyncio.open_unix_connection(endpoint)


async def _serve(args: argparse.Namespace) -> None:
    listener = service = None
    loop = asyncio.get_running_loop()
    try:
        from PIL import Image

        from .backend import Backend

        if not callable(Image.open):
            raise DependencyError("Pillow image decoding is unavailable")
        cwd = Path(args.cwd).resolve(strict=True)
        if not cwd.is_dir():
            raise StartupError("cwd must be an existing directory")
        database = Path(args.database).resolve()
        executor = _executor(args.shell)
        service = DesktopService()
        service.backend = Backend(
            executor=executor, environment_id="local", default_cwd=cwd, database_path=database,
            database_lock=acquire_database(database), allow_login_shell=args.allow_login_shell,
            approval_available=args.approvals, event_sink=service.publish, report_turn_cleanup=True,
        )
        if sys.platform == "win32":
            from .windows_pipe import PipeListener

            listener = PipeListener(args.endpoint, service.attach)
        else:
            listener = await UnixListener.start(args.endpoint, service.attach)
    except Exception as error:
        if service is not None and hasattr(service, "backend"):
            await service.close()
        code = "dependency_error" if isinstance(error, ImportError) else getattr(error, "code", "startup_error")
        _announce({"fatal": str(error), "code": code})
        raise SystemExit(1) from None

    _announce({"ready": True})
    task = asyncio.create_task(listener.wait_closed())
    if sys.platform == "linux":
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        listener.stop_accepting()
        try:
            await service.close()
        finally:
            await listener.close()


def _announce(message: dict) -> None:
    try:
        sys.stdout.buffer.write(frame(message))
        sys.stdout.buffer.flush()
    except BrokenPipeError:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="path to the service's SQLite database")
    parser.add_argument("--endpoint", required=True, help="Windows pipe name, or a Linux socket path in a private directory")
    parser.add_argument("--cwd", default=".", help="default directory for new conversations")
    parser.add_argument("--shell", help="absolute path to the default OS shell")
    parser.add_argument("--allow-login-shell", action="store_true", help="allow login shell or PowerShell profiles")
    parser.add_argument("--approvals", action="store_true", help="advertise and retain pending approvals for local clients")
    asyncio.run(_serve(parser.parse_args()))


if __name__ == "__main__":
    main()
