"""Same-account Windows named pipes for the desktop backend."""

import asyncio
import ctypes as C
import hashlib
from asyncio.windows_utils import PipeHandle
from contextlib import contextmanager
from ctypes import wintypes as W

from .windows_native import SecurityAttributes, advapi, bind, check, current_user_sid, kernel, local_free


_create_pipe = bind(kernel, "CreateNamedPipeW", W.HANDLE, W.LPCWSTR, W.DWORD, W.DWORD,
                    W.DWORD, W.DWORD, W.DWORD, W.DWORD, C.POINTER(SecurityAttributes))
_security_descriptor = bind(advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW", W.BOOL,
                            W.LPCWSTR, W.DWORD, C.POINTER(C.c_void_p), C.c_void_p)


def _identity(endpoint: str) -> tuple[str, str]:
    sid = current_user_sid()
    digest = hashlib.sha256((sid + "\0" + endpoint).encode()).hexdigest()
    return sid, rf"\\.\pipe\WideHarness-{digest}"


@contextmanager
def _pipe_security(sid: str):
    descriptor = C.c_void_p()
    check(_security_descriptor(f"D:P(A;;GA;;;{sid})", 1, C.byref(descriptor), None))
    try:
        yield SecurityAttributes(C.sizeof(SecurityAttributes), descriptor, False)
    finally:
        local_free(descriptor)


class PipeListener:
    def __init__(self, endpoint: str, connected) -> None:
        self._sid, self._name = _identity(endpoint)
        self._loop = asyncio.get_running_loop()
        self._connected = connected
        self._accepting = self._new_pipe(first=True)
        self._task = asyncio.create_task(self._accept())

    def _new_pipe(self, *, first: bool = False) -> PipeHandle:
        with _pipe_security(self._sid) as security:
            flags = 0x40000003  # FILE_FLAG_OVERLAPPED | PIPE_ACCESS_DUPLEX
            if first:
                flags |= 0x80000  # FILE_FLAG_FIRST_PIPE_INSTANCE
            handle = _create_pipe(self._name, flags, 8, 255, 65536, 65536, 0, C.byref(security))
            if handle == C.c_void_p(-1).value:
                raise C.WinError(C.get_last_error())
            return PipeHandle(handle)

    async def _accept(self) -> None:
        try:
            while True:
                pipe = self._accepting
                handoff = False
                try:
                    await self._loop._proactor.accept_pipe(pipe)
                    self._accepting = self._new_pipe()
                    reader = asyncio.StreamReader()
                    protocol = asyncio.StreamReaderProtocol(reader, self._connected)
                    self._loop._make_duplex_pipe_transport(pipe, protocol)
                    handoff = True
                except (BrokenPipeError, ConnectionResetError):
                    self._accepting = self._new_pipe()
                finally:
                    if not handoff:
                        pipe.close()
        finally:
            self._accepting.close()

    def stop_accepting(self) -> None:
        self._task.cancel()

    async def close(self) -> None:
        self.stop_accepting()
        await asyncio.gather(self._task, return_exceptions=True)

    async def wait_closed(self) -> None:
        await asyncio.shield(self._task)


async def open_pipe(endpoint: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    _, address = _identity(endpoint)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    transport, protocol = await loop.create_pipe_connection(lambda: asyncio.StreamReaderProtocol(reader), address)
    return reader, asyncio.StreamWriter(transport, protocol, reader, loop)
