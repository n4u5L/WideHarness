"""Attach the control terminal in the new session, then exec the command."""

import fcntl
import os
import signal
import sys
import termios


def main() -> None:
    status_fd = int(sys.argv[1])
    argv = sys.argv[2:]
    try:
        os.set_inheritable(status_fd, False)
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        # Starting a new Python interpreter can reinstall ignored signals.
        for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
            if (signum := getattr(signal, name, None)) is not None:
                signal.signal(signum, signal.SIG_DFL)
        if hasattr(signal, "pthread_sigmask"):
            signal.pthread_sigmask(signal.SIG_SETMASK, [])
        os.write(status_fd, b"\0")
        os.execve(argv[0], argv, os.environ)
    except (OSError, ValueError) as error:
        os.write(status_fd, str(error).encode(errors="replace")[:2048])
        os._exit(127)


if __name__ == "__main__":
    main()
