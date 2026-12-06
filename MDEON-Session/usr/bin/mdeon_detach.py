"""Helpers for detaching interactive GUI launches from a terminal."""

import os
import sys


def detach_from_terminal():
    if not any(os.isatty(fd) for fd in (0, 1, 2)):
        return

    sys.stdout.flush()
    sys.stderr.flush()

    try:
        pid = os.fork()
        if pid > 0:
            os._exit(0)

        os.setsid()
        pid = os.fork()
        if pid > 0:
            os._exit(0)

        null_fd = os.open(os.devnull, os.O_RDWR)
        try:
            for fd in (0, 1, 2):
                os.dup2(null_fd, fd)
        finally:
            if null_fd > 2:
                os.close(null_fd)
    except OSError as exc:
        raise RuntimeError(f"Unable to detach GUI from terminal: {exc}") from exc
