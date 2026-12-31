#!/usr/bin/env python3
# File: src/crossref_local/_build/space.py
"""Stop before the disk is full.

A full disk stops the whole server, and whatever else uses that disk. The limit
is checked before each part and, through :meth:`SpaceGuard.watch`, every two
seconds while a long statement runs. A statement cancelled by the watch rolls
back and gives its space back.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from .target import BuildRefusedError

__all__ = ["OutOfSpaceError", "SpaceGuard"]

_GB = 10**9


class OutOfSpaceError(RuntimeError):
    """Free space fell to the limit. The run stopped and can be resumed."""


class SpaceGuard:
    """Free space on the file system that holds the database."""

    def __init__(self, conn: Any, min_free_gb: float, path: str | None = None):
        import psycopg

        if path is None:
            try:
                path = conn.execute("SHOW data_directory").fetchone()[0]
            except psycopg.errors.InsufficientPrivilege:
                path = None
        if path is None or not os.path.exists(path):
            raise BuildRefusedError(
                "The server's data directory cannot be seen from here, so its free "
                "space cannot be watched. Pass --disk-path with a folder on the "
                "same disk."
            )
        self.path = path
        self.limit = int(min_free_gb * _GB)

    def free(self) -> int:
        stat = os.statvfs(self.path)
        return stat.f_bavail * stat.f_frsize

    def _error(self, free: int) -> OutOfSpaceError:
        return OutOfSpaceError(
            f"Stopped: {free / _GB:,.1f} GB free on the disk of {self.path}, limit "
            f"{self.limit / _GB:,.1f} GB. What is loaded is kept; make room and run "
            "the same command again."
        )

    def check(self) -> None:
        free = self.free()
        if free < self.limit:
            raise self._error(free)

    @contextmanager
    def watch(self, conn: Any, every: float = 2.0) -> Iterator[None]:
        """Cancel whatever ``conn`` is running once the limit is reached."""
        import psycopg

        self.check()
        stop = threading.Event()
        low: list[int] = []

        def look() -> None:
            while not stop.wait(every):
                free = self.free()
                if free < self.limit:
                    low.append(free)
                    try:
                        conn.cancel_safe()
                    except psycopg.Error:
                        continue  # ask again; one lost request must not end the watch

        thread = threading.Thread(target=look, daemon=True)
        thread.start()
        try:
            yield
        except psycopg.errors.QueryCanceled:
            if low:
                raise self._error(low[0]) from None
            raise
        finally:
            stop.set()
            thread.join()


# EOF
