"""Set up child process ownership before replacing the startup helper."""

import ctypes
import json
import os
import signal
import sys


def set_parent_death_signal(parent_pid: int) -> None:
    if sys.platform not in ("linux", "android"):
        return
    libc = ctypes.CDLL(None, use_errno=True)
    pr_set_pdeathsig = 1
    if libc.prctl(pr_set_pdeathsig, ctypes.c_ulong(signal.SIGTERM), *([ctypes.c_ulong(0)] * 3)) < 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))
    if os.getppid() != parent_pid:
        os.kill(os.getpid(), signal.SIGTERM)


def main() -> None:
    status_fd = int(sys.argv[1])
    parent_pid = int(sys.argv[2])
    tty = sys.argv[3] == "tty"
    linker_environment = json.loads(sys.argv[4])
    argv = sys.argv[5:]
    try:
        os.set_inheritable(status_fd, False)
        if tty:
            import fcntl
            import termios

            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        # Starting a new Python interpreter can reinstall ignored signals.
        for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ", "SIGTERM"):
            if (signum := getattr(signal, name, None)) is not None:
                signal.signal(signum, signal.SIG_DFL)
        if hasattr(signal, "pthread_sigmask"):
            signal.pthread_sigmask(signal.SIG_SETMASK, [])
        set_parent_death_signal(parent_pid)
        os.write(status_fd, b"\0")
        os.execve(argv[0], argv, os.environ | linker_environment)
    except (OSError, ValueError) as error:
        os.write(status_fd, str(error).encode(errors="replace")[:2048])
        os._exit(127)


if __name__ == "__main__":
    main()
