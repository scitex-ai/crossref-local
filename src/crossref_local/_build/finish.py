#!/usr/bin/env python3
# File: src/crossref_local/_build/finish.py
"""Turn loaded tables into a corpus readers can open.

Each step is recorded in ``crossref_load_steps`` when it is through, and a rerun
starts at the first one that is not. An index build that is interrupted leaves
nothing behind and starts again from its beginning; the ones before it stay.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from .._core.normalize import reference_dois
from .parts import copy_rows
from .schema import (
    EDGE_COLUMNS,
    META,
    SKIPS,
    STEPS,
    edges_table,
    index_statements,
    title_index,
    read_meta,
    store_shape_statements,
    tables_exist,
    works_table,
    write_meta,
)
from .space import SpaceGuard
from .status import summarize
from .target import CORPUS_TARGET, BuildRefusedError, check_dsn, open_target

__all__ = ["finish_corpus", "open_stores", "remove_duplicates", "run_steps"]

_FETCH = 500


def remove_duplicates(
    conn: Any, works: str, edges: str, *, citations: bool, part: str | None = None
) -> int:
    """Keep the most recently indexed copy of each DOI, and its citations.

    The copies removed are listed with the skipped records. Returns their number.
    """
    with conn.transaction():
        conn.execute(
            "CREATE TEMP TABLE twice ON COMMIT DROP AS "
            f"SELECT _record FROM {works} GROUP BY _record HAVING count(*) > 1"
        )
        conn.execute("ANALYZE twice")
        dois = conn.execute("SELECT count(*) FROM twice").fetchone()[0]
        if not dois:
            return 0
        conn.execute(
            f"""
            CREATE TEMP TABLE surplus ON COMMIT DROP AS
            SELECT * FROM (
                SELECT tid, _record, stamp, row_number() OVER (
                    PARTITION BY _record
                    ORDER BY CASE WHEN stamp ~ '^[0-9]{{1,18}}$'
                             THEN stamp::bigint ELSE 0 END DESC, tid DESC) AS place
                FROM (
                    SELECT w.ctid AS tid, w._record,
                           w.metadata #>> '{{indexed,timestamp}}' AS stamp
                    FROM {works} w JOIN twice USING (_record)
                ) copies
            ) ranked WHERE place > 1
            """
        )
        conn.execute("ANALYZE surplus")
        removed = conn.execute(
            f"DELETE FROM {works} w USING surplus s WHERE w.ctid = s.tid"
        ).rowcount
        conn.execute(
            f"INSERT INTO {SKIPS} (part, reason, doi, detail) SELECT %s, 'duplicate_doi', "
            "_record, 'older copy, indexed ' || coalesce(stamp, 'at an unknown time') "
            "FROM surplus",
            (part,),
        )
        if citations:
            _rebuild_edges(conn, works, edges)
        return removed


def _remove_duplicates(conn: Any) -> str:
    """Runs before the primary key, which could not be built over duplicates."""
    citations = read_meta(conn).get("citations") == "True"
    removed = remove_duplicates(
        conn, works_table(), edges_table(), citations=citations
    )
    return f"{removed} older copies removed" if removed else "none"


def _rebuild_edges(conn: Any, works: str, edges: str) -> None:
    """Replace the edges of duplicated DOIs by those of the copy that stayed."""
    conn.execute(f"DELETE FROM {edges} USING twice WHERE citing_doi = twice._record")
    with conn.cursor(name="kept") as cursor:
        cursor.execute(
            f"SELECT w.year, w.doi, w.metadata FROM {works} w JOIN twice USING (_record)"
        )
        while rows := cursor.fetchmany(_FETCH):
            copy_rows(
                conn,
                edges,
                EDGE_COLUMNS,
                (
                    (year, doi, cited)
                    for year, doi, metadata in rows
                    for cited in reference_dois(metadata)
                ),
            )


def _add_store_columns(conn: Any) -> str:
    with conn.transaction():
        for statement in store_shape_statements():
            conn.execute(statement)
    return ""


def _vacuum(conn: Any) -> str:
    """Give back the space of interrupted parts and mark every page visible.

    Without this the first readers would do that work, page by page, and
    PostgreSQL would later rewrite the tables on its own to freeze old rows.
    """
    for table in (works_table(), edges_table()):
        conn.execute(f"VACUUM (FREEZE) {table}")
    return ""


def _analyze(conn: Any) -> str:
    """Statistics, after the text index so its expression gets some too."""
    for table in (works_table(), edges_table()):
        conn.execute(f"ANALYZE {table}")
        conn.execute(f"ALTER TABLE {table} RESET (autovacuum_enabled)")
    return ""


def open_stores(dsn: str) -> dict[str, Any]:
    """The five collections of ``dsn`` itself, whatever SCITEX_STORE_DSN says."""
    from scitex_dev.store import Store, StoreTarget, WriterPolicy

    from .._core.store import _SCHEMAS, PKG, node_id

    return {
        name: Store(
            StoreTarget.postgres(dsn, pkg=PKG, name=name),
            schema,
            node=node_id(),
            writer_policy=WriterPolicy.MULTI_WRITER,
        )
        for name, schema in _SCHEMAS.items()
    }


def _record_coverage(conn: Any, dsn: str) -> str:
    """Exact counts, what the data cover, and the date updates continue from."""
    from .._core.ingest import set_sync_value
    from .._core.stats import COVERAGE_KEY, refresh_stats

    summary = summarize(conn)
    stores = open_stores(dsn)
    try:
        counts = refresh_stats(
            stores["corpus_stats"],
            works=stores["works"],
            citations=stores["citations"],
        )
        # refresh_stats() writes 0 for a count that failed, so check both. Edges
        # were changed since the load only where duplicated DOIs were removed.
        edges, loaded = counts["citations"], summary["citations"]
        duplicates = "duplicate_doi" in summary["skipped"]
        if counts["works"] != summary["works"] or (
            bool(edges) != bool(loaded) if duplicates else edges != loaded
        ):
            raise RuntimeError(
                f"{counts['works']:,} works and {edges:,} citations are stored, but "
                f"{summary['works']:,} and {loaded:,} were loaded. Either a count "
                "failed or something else wrote to this database."
            )
        coverage = {
            "source": summary["source"],
            "cutoff": summary["cutoff"],
            "parts": summary["parts"]["done"],
            "records": summary["records_read"],
            "works": counts["works"],
            "citations": counts["citations"],
            "skipped": summary["skipped"],
            "loaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        sync = stores["sync_state"]
        set_sync_value(COVERAGE_KEY, json.dumps(coverage, sort_keys=True), sync)
        set_sync_value("last_sync_date", summary["cutoff"], sync)
    finally:
        for store in stores.values():
            store.close()
    write_meta(
        conn,
        {
            "citation_rows": counts["citations"],
            "load_completed": coverage["loaded_at"],
        },
    )
    return f"{counts['works']:,} works, {counts['citations']:,} citations"


def _index_titles(conn: Any) -> str:
    wanted = title_index(conn)
    if wanted is None:
        return "left out: this server has no UTF-8 collation of its own"
    collation, ddl = wanted
    conn.execute(ddl)
    write_meta(conn, {"title_collation": collation})
    return collation


def _steps(dsn: str) -> list[tuple[str, Callable[[Any], str]]]:
    def index(ddl: str) -> Callable[[Any], str]:
        def build(conn: Any) -> str:
            conn.execute(ddl)
            return ""

        return build

    return [
        ("duplicates", _remove_duplicates),
        ("store columns", _add_store_columns),
        ("vacuum", _vacuum),
        *((f"index {name}", index(ddl)) for name, ddl in index_statements()),
        ("index of exact titles", _index_titles),
        ("analyze", _analyze),
        ("coverage", lambda conn: _record_coverage(conn, dsn)),
    ]


def run_steps(
    conn: Any,
    dsn: str,
    guard: SpaceGuard,
    *,
    workers: int,
    memory: str,
    say: Callable[[str], None],
) -> None:
    """Run every step not yet recorded. Every part must be loaded."""
    conn.execute("SELECT set_config('maintenance_work_mem', %s, false)", (memory,))
    # One process does the work itself; the rest are helpers.
    for setting in (
        "max_parallel_maintenance_workers",
        "max_parallel_workers_per_gather",
    ):
        conn.execute("SELECT set_config(%s, %s, false)", (setting, str(workers - 1)))
    done = {row[0] for row in conn.execute(f"SELECT step FROM {STEPS}")}
    steps = _steps(dsn)
    for number, (name, action) in enumerate(steps, 1):
        if name in done:
            continue
        say(f"step {number}/{len(steps)}: {name}")
        start = time.monotonic()

        def record(detail: str) -> None:
            conn.execute(
                f"INSERT INTO {STEPS} (step, seconds, detail) VALUES (%s, %s, %s)",
                (name, time.monotonic() - start, detail),
            )

        with guard.watch(conn):
            if name == "vacuum":  # cannot run inside a transaction; safe to repeat
                record(action(conn))
            else:
                with conn.transaction():
                    record(action(conn))


def finish_corpus(
    dsn: str | None,
    *,
    min_free_gb: float,
    disk_path: str | None = None,
    workers: int = 2,
    memory: str = "1GB",
    allow_store_server: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Build the indexes of a loaded corpus; continues where it stopped.

    Raises:
        BuildRefusedError: parts are still to be loaded, or were damaged.
        OutOfSpaceError: the limit was reached; run again after making room.
    """
    dsn = check_dsn(dsn, allow_store_server=allow_store_server)
    if workers < 1:
        raise BuildRefusedError("At least one worker is needed.")
    conn = open_target(dsn)
    try:
        if not tables_exist(conn, [META]):
            raise BuildRefusedError(f"{CORPUS_TARGET} holds no bulk-loaded corpus.")
        guard = SpaceGuard(conn, min_free_gb, disk_path)
        summary = summarize(conn)
        if summary["state"] in ("partial", "failed"):
            parts = summary["parts"]
            raise BuildRefusedError(
                f"{parts['pending']:,} parts are not loaded and {parts['failed']:,} "
                "are damaged. Finish `crossref-local db build` first."
            )
        if summary["state"] == "loaded":
            run_steps(
                conn,
                dsn,
                guard,
                workers=workers,
                memory=memory,
                say=progress or (lambda _line: None),
            )
        return {"target": CORPUS_TARGET, **summarize(conn)}
    finally:
        conn.close()


# EOF
