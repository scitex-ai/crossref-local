#!/usr/bin/env python3
# File: src/crossref_local/_build/status.py
"""What a build has done so far, and what it takes on disk."""

from __future__ import annotations

from typing import Any

from .schema import (
    DAYS,
    META,
    PARTS,
    SKIPS,
    STEPS,
    edges_table,
    read_meta,
    tables_exist,
    works_table,
)
from .target import CORPUS_TARGET, BuildRefusedError, check_dsn, connect

__all__ = ["corpus_status", "sizes", "summarize"]

_MAX_FAILED_LISTED = 50


def summarize(conn: Any) -> dict[str, Any]:
    """Counts of parts and records, every skip reason, and the state."""
    meta = read_meta(conn)
    parts = dict(
        conn.execute(f"SELECT status, count(*) FROM {PARTS} GROUP BY 1").fetchall()
    )
    records, loaded, edges = conn.execute(
        f"SELECT coalesce(sum(records), 0)::bigint, coalesce(sum(loaded), 0)::bigint, "
        f"coalesce(sum(edges), 0)::bigint FROM {PARTS} WHERE status = 'done'"
    ).fetchone()
    skipped = dict(
        conn.execute(
            f"SELECT reason, count(*) FROM {SKIPS} WHERE part IS NULL "
            f"OR part IN (SELECT part FROM {PARTS}) GROUP BY 1 ORDER BY 1"
        ).fetchall()
    )
    notes = dict(
        conn.execute(
            f"SELECT n.key, sum(n.value::bigint)::bigint FROM {PARTS}, "
            "jsonb_each_text(notes) n GROUP BY 1 ORDER BY 1"
        ).fetchall()
    )
    failed = conn.execute(
        f"SELECT part, error FROM {PARTS} WHERE status = 'failed' ORDER BY part "
        f"LIMIT {_MAX_FAILED_LISTED}"
    ).fetchall()
    updates = _updates(conn)
    if meta.get("load_completed"):
        state = "complete"
    elif parts.get("failed"):
        state = "failed"
    elif parts.get("pending") or not parts:
        state = "partial"
    else:
        state = "loaded"
    return {
        "state": state,
        "source": meta.get("source"),
        "cutoff": meta.get("cutoff"),
        "parts": {k: parts.get(k, 0) for k in ("done", "pending", "failed")},
        "records_read": records,
        "works": loaded - skipped.get("duplicate_doi", 0) + updates["new_works"],
        "with_citations": meta.get("citations") == "True",
        "citations": int(meta.get("citation_rows", edges))
        + updates["edges_added"]
        - updates["edges_removed"],
        "skipped": skipped,
        "changed_or_missing_values": notes,
        "failed_parts": [{"part": p, "error": e} for p, e in failed],
        "load_completed": meta.get("load_completed"),
        "updates": updates,
    }


def _updates(conn: Any) -> dict[str, Any]:
    """Totals over the merged day files."""
    columns = (
        *("new_works", "updated_works", "kept_works"),
        *("edges_added", "edges_removed", "skipped"),
    )
    if not tables_exist(conn, [DAYS]):
        return {"days": 0, "last_day": None, **dict.fromkeys(columns, 0)}
    sums = ", ".join(f"coalesce(sum({c}), 0)::bigint" for c in columns)
    days, last, *totals = conn.execute(
        f"SELECT count(*), max(day)::text, {sums} FROM {DAYS} WHERE status = 'done'"
    ).fetchone()
    failed = conn.execute(
        f"SELECT day::text, error FROM {DAYS} WHERE status = 'failed' ORDER BY day "
        f"LIMIT {_MAX_FAILED_LISTED}"
    ).fetchall()
    return {
        "days": days,
        "last_day": last,
        **dict(zip(columns, totals)),
        "failed_days": [{"day": d, "error": e} for d, e in failed],
    }


def sizes(conn: Any, works: int, citations: int) -> list[dict[str, Any]]:
    """Bytes of each table and each index: in total, per row and per work."""
    rows = []

    def per(size: int, count: int) -> float | None:
        return round(size / count, 1) if count else None

    def add(name: str, kind: str, size: int, count: int) -> None:
        rows.append(
            {
                "name": name,
                "kind": kind,
                "bytes": size,
                "bytes_per_row": per(size, count),
                "bytes_per_work": per(size, works),
            }
        )

    for table, count in ((works_table(), works), (edges_table(), citations)):
        oid, toast, main = conn.execute(
            "SELECT oid, reltoastrelid, pg_table_size(oid) FROM pg_class "
            "WHERE oid = to_regclass(%s)",
            (table,),
        ).fetchone()
        outside = (
            conn.execute("SELECT pg_total_relation_size(%s::oid)", (toast,)).fetchone()[0]
            if toast
            else 0
        )
        add(table, "rows", main - outside, count)
        if outside > 16_384:  # more than the empty one
            add(table, "long values (TOAST)", outside, count)
        for name, size in conn.execute(
            "SELECT c.relname, pg_relation_size(c.oid) FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = %s "
            "ORDER BY 2 DESC",
            (oid,),
        ).fetchall():
            add(name, "index", size, count)
    return rows


def corpus_status(dsn: str | None) -> dict[str, Any]:
    """Progress, coverage, steps and sizes of the build in ``dsn``. Reads only."""
    dsn = check_dsn(dsn, allow_store_server=True)
    conn = connect(dsn, name="crossref-local db status")
    try:
        if not tables_exist(conn, [META]):
            raise BuildRefusedError(f"{CORPUS_TARGET} holds no bulk-loaded corpus.")
        summary = summarize(conn)
        steps = conn.execute(
            f"SELECT step, seconds, detail FROM {STEPS} ORDER BY finished_at"
        ).fetchall()
        return {
            "target": CORPUS_TARGET,
            **summary,
            "steps": [
                {"step": s, "seconds": round(t, 1), "detail": d} for s, t, d in steps
            ],
            "sizes": sizes(conn, summary["works"], summary["citations"]),
        }
    finally:
        conn.close()


# EOF
