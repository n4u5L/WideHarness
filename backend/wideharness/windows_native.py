"""Win32 handle definitions shared by the Windows host adapters."""

import ctypes as C
import msvcrt
from ctypes import wintypes as W

kernel = C.WinDLL("kernel32", use_last_error=True)
advapi = C.WinDLL("advapi32", use_last_error=True)
INVALID_HANDLE = C.c_void_p(-1).value


def bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


def check(result):
    if not result:
        raise C.WinError(C.get_last_error())
    return result


class Overlapped(C.Structure):
    _fields_ = [("internal", C.c_size_t), ("internal_high", C.c_size_t),
                ("offset", W.DWORD), ("offset_high", W.DWORD), ("event", W.HANDLE)]


class SecurityAttributes(C.Structure):
    _fields_ = [("size", W.DWORD), ("descriptor", C.c_void_p), ("inherit", W.BOOL)]


close_handle = bind(kernel, "CloseHandle", W.BOOL, W.HANDLE)
_lock_file = bind(kernel, "LockFileEx", W.BOOL, W.HANDLE, W.DWORD, W.DWORD,
                  W.DWORD, W.DWORD, C.POINTER(Overlapped))
_current_process = bind(kernel, "GetCurrentProcess", W.HANDLE)
_open_token = bind(advapi, "OpenProcessToken", W.BOOL, W.HANDLE, W.DWORD, C.POINTER(W.HANDLE))
_token_info = bind(advapi, "GetTokenInformation", W.BOOL, W.HANDLE, C.c_int, C.c_void_p,
                   W.DWORD, C.POINTER(W.DWORD))
_sid_text = bind(advapi, "ConvertSidToStringSidW", W.BOOL, C.c_void_p, C.POINTER(W.LPWSTR))
local_free = bind(kernel, "LocalFree", C.c_void_p, C.c_void_p)


def lock_file(fd: int) -> None:
    check(_lock_file(msvcrt.get_osfhandle(fd), 3, 0, 1, 0, C.byref(Overlapped())))


def current_user_sid() -> str:
    token = W.HANDLE()
    check(_open_token(_current_process(), 8, C.byref(token)))
    try:
        size = W.DWORD()
        _token_info(token, 1, None, 0, C.byref(size))
        buffer = C.create_string_buffer(size.value)
        check(_token_info(token, 1, buffer, size, C.byref(size)))
        sid = C.cast(buffer, C.POINTER(C.c_void_p))[0]
        value = W.LPWSTR()
        check(_sid_text(sid, C.byref(value)))
        try:
            return value.value
        finally:
            local_free(C.cast(value, C.c_void_p))
    finally:
        close_handle(token)
