#!/usr/bin/env python3
# File: src/crossref_local/_build/target.py
"""Which database a build may write to.

The corpus is around a terabyte. Written into the shared store by accident it
would fill the disk of every other user of that server, so nothing here has a
default: the DSN must name host, port and database itself (libpq would fill a
missing one from the environment), the shared store's server is refused, and so
is any database that already holds tables this loader did not make.
"""

from __future__ import annotations

import os
import time
from typing import Any

from .schema import META, tables_exist

__all__ = ["BuildRefusedError", "check_dsn", "connect", "describe", "open_target"]

#: The port the fleet's shared store listens on, on every host.
SHARED_STORE_PORT = "55432"

_LOCK = "crossref-local db build"
_MIN_SERVER = 160_000
_LOCK_WAIT = 5.0  # seconds


class BuildRefusedError(RuntimeError):
    """The build was not started; no record was written."""


def _parts(dsn: str) -> tuple[set[str], set[str], str]:
    from psycopg.conninfo import conninfo_to_dict

    info = conninfo_to_dict(dsn)
    hosts = f"{info.get('host') or ''},{info.get('hostaddr') or ''}"
    ports = str(info.get("port") or "")
    return (
        {h.strip().lower() for h in hosts.split(",") if h.strip()},
        {p.strip() for p in ports.split(",") if p.strip()},
        str(info.get("dbname") or ""),
    )


def describe(dsn: str) -> str:
    """Host, port and database. Never the user or a password."""
    hosts, ports, database = _parts(dsn)
    return f"{','.join(sorted(hosts))}:{','.join(sorted(ports))}/{database}"


def check_dsn(dsn: str | None, *, allow_store_server: bool = False) -> str:
    """Refuse a DSN that is absent, incomplete, or on the shared store's server."""
    import psycopg

    if not dsn:
        raise BuildRefusedError(
            "No target. Pass --dsn postgresql://USER@HOST:PORT/DATABASE. "
            "SCITEX_STORE_DSN is not used here: the shared store must never "
            "receive this corpus."
        )
    if not dsn.startswith(("postgresql://", "postgres://")):
        raise BuildRefusedError("The DSN must start with postgresql://")
    try:
        hosts, ports, database = _parts(dsn)
    except psycopg.Error:
        # libpq's message quotes the string, and with it a password.
        raise BuildRefusedError("The DSN cannot be read.") from None
    named = (("host", hosts), ("port", ports), ("database", database))
    missing = [name for name, value in named if not value]
    if missing:
        raise BuildRefusedError(
            f"The DSN names no {' and no '.join(missing)}. Name all three; a "
            "missing one would come from the environment."
        )
    if allow_store_server:
        return dsn
    same = False
    shared = os.environ.get("SCITEX_STORE_DSN")
    if shared:
        shared_hosts, shared_ports, _ = _parts(shared)
        same = bool(hosts & shared_hosts and ports & (shared_ports or {"5432"}))
    if same or SHARED_STORE_PORT in ports:
        raise BuildRefusedError(
            f"{describe(dsn)} is on the server of the shared store (port "
            f"{SHARED_STORE_PORT}, or the server SCITEX_STORE_DSN names). Use a "
            "PostgreSQL server of its own, or pass --allow-store-server if this "
            "server really is meant to hold the corpus."
        )
    return dsn


def connect(dsn: str, *, name: str = _LOCK) -> Any:
    """A session for loading.

    ``synchronous_commit`` is off: a server crash may lose the last few parts,
    but always a part's rows together with its "done" mark, so the rerun loads
    them again. ``client_connection_check_interval`` makes the server give up an
    index build whose client was killed, instead of finishing it for nobody.
    """
    import psycopg

    conn = psycopg.connect(
        dsn, autocommit=True, application_name=name, connect_timeout=15
    )
    conn.execute("SET synchronous_commit = off")
    conn.execute("SET client_connection_check_interval = '5s'")
    conn.execute("SET client_min_messages = warning")
    return conn


def open_target(dsn: str) -> Any:
    """Connect for a build, check the database, and take the one-loader lock."""
    import psycopg

    try:
        conn = connect(dsn)
    except psycopg.OperationalError as exc:
        raise BuildRefusedError(
            f"Cannot connect to {describe(dsn)}: {str(exc).strip()}\n"
            "The database must exist. Create it with: createdb --template=template0 "
            "--encoding=UTF8 --locale=C.UTF-8 NAME"
        ) from None
    try:
        _check_database(conn, dsn)
        # The server lets go of a lock a moment after its connection was closed,
        # so a step that follows another at once has to ask more than once.
        end = time.monotonic() + _LOCK_WAIT
        while not conn.execute(
            "SELECT pg_try_advisory_lock(hashtext(%s))", (_LOCK,)
        ).fetchone()[0]:
            if time.monotonic() >= end:
                raise BuildRefusedError(
                    f"Another load is running on {describe(dsn)}. If it was just "
                    "killed, the server may need longer to notice; try again."
                )
            time.sleep(0.1)
    except BaseException:
        conn.close()
        raise
    return conn


def _check_database(conn: Any, dsn: str) -> None:
    version = conn.info.server_version
    if version < _MIN_SERVER:
        raise BuildRefusedError(f"PostgreSQL 16 or newer is needed, found {version}.")
    encoding = conn.execute("SHOW server_encoding").fetchone()[0]
    if encoding != "UTF8":
        raise BuildRefusedError(
            f"{describe(dsn)} stores text as {encoding}; the corpus needs UTF8."
        )
    # The text index splits words by the locale of the database, which cannot be
    # changed later. In a C locale every character beyond ASCII is a letter.
    whole = conn.execute(
        "SELECT to_tsvector('english', %s) = to_tsvector('english', %s)",
        ("cells\u2014which \u00c9TUDE \u201cquantum", "cells which \u00e9tude quantum"),
    ).fetchone()[0]
    if not whole:
        raise BuildRefusedError(
            f"The locale of {describe(dsn)} takes dashes and quotation marks for "
            "letters, so many words could not be found. Create the database with "
            "--locale=C.UTF-8 instead of C."
        )
    if tables_exist(conn, [META]):
        return
    foreign = conn.execute(
        "SELECT n.nspname || '.' || c.relname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind IN ('r', 'p') AND n.nspname <> 'information_schema' "
        "AND n.nspname !~ '^pg_' ORDER BY 1 LIMIT 5"
    ).fetchall()
    if foreign:
        raise BuildRefusedError(
            f"{describe(dsn)} already holds tables this loader did not make "
            f"({', '.join(row[0] for row in foreign)}). Load into a new, empty "
            "database."
        )


# EOF
