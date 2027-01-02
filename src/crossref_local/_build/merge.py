#!/usr/bin/env python3
# File: src/crossref_local/_build/merge.py
"""Bring a bulk-loaded corpus up to date from day files (:mod:`.fetch`).

Each file is one transaction: its works go to temporary tables, the ones newer
than what is stored are written, and the citation pairs of exactly those works
are made to match. "Newer" is CrossRef's ``indexed.timestamp``, so files can be
merged in any order and twice, and never set a record back.

WHAT THE STORE SEES. The rows are written past ``Store.put``; there is no
operation-log entry, because one per record would cost more than the record.
A merged row looks like a bulk-loaded one: ``_field_hlc`` is empty and ``_seq``
is null. Its ``_revision`` goes up by one, so a writer that read the record
before notices. ``_hidden`` stays as it was. Readers see the new values at once;
a later ``Store.put`` wins over them; anything that follows the operation log
(replicas, change feeds) does not see a merge at all.

THE DATE. ``last_sync_date`` moves only when every day from the recorded date to
the last file is merged. A gap stays visible until it is filled.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .fetch import day_file, parse_day
from .finish import open_stores, remove_duplicates
from .parts import DamagedPartError, PartReader, copy_skips
from .schema import (
    DAYS,
    META,
    SKIPS,
    WORK_COLUMNS,
    create_day_table,
    edges_table,
    read_meta,
    tables_exist,
    works_table,
)
from .space import SpaceGuard
from .status import summarize
from .target import CORPUS_TARGET, BuildRefusedError, check_dsn, open_target

__all__ = ["merge_days", "plan_merge"]

_NEW_WORKS, _NEW_EDGES = "new_works", "new_edges"

#: Share of dead rows after which a run ends with a VACUUM. PostgreSQL's own
#: threshold, a fifth of the table, is 36 million rows here.
_DEAD_SHARE = 0.02


def _stamp(metadata: str) -> str:
    """SQL for a work's ``indexed.timestamp``; -1 when it has none."""
    text = f"({metadata} #>> '{{indexed,timestamp}}')"
    return f"(CASE WHEN {text} ~ '^[0-9]{{1,18}}$' THEN {text}::bigint ELSE -1 END)"


def _find_days(folder: Path) -> dict[date, int]:
    """``{day: size}`` of the day files directly in ``folder``."""
    found = {}
    for path in sorted(folder.glob("????-??-??.jsonl.gz")):
        day = parse_day(path.name[:10], f"The date in the name of {path.name}")
        found[day] = path.stat().st_size
    if not found:
        raise BuildRefusedError(
            f"No YYYY-MM-DD.jsonl.gz file in {folder}. Get them with "
            "`crossref-local db fetch`."
        )
    return found


def _known_days(conn: Any) -> dict[date, tuple[str, int]]:
    if not tables_exist(conn, [DAYS]):
        return {}
    rows = conn.execute(f"SELECT day, status, bytes FROM {DAYS}").fetchall()
    return {day: (status, size) for day, status, size in rows}


def _to_merge(found: dict[date, int], known: dict[date, tuple[str, int]]) -> list[date]:
    """New files, failed ones, and ones fetched again since. In order."""
    return [day for day in sorted(found) if known.get(day) != ("done", found[day])]


def _gaps(first: date, days: set[date], done: set[date]) -> list[date]:
    """Days not merged between ``first`` and the last day there is a file for."""
    span = (max(days) - first).days + 1
    return [d for n in range(span) if (d := first + timedelta(days=n)) not in done]


def _check_corpus(conn: Any, dsn: str) -> dict[str, Any]:
    if not tables_exist(conn, [META]):
        raise BuildRefusedError(
            f"{CORPUS_TARGET} holds no bulk-loaded corpus. Make one with "
            "`crossref-local db build`."
        )
    summary = summarize(conn)
    if summary["state"] != "complete":
        raise BuildRefusedError(
            f"The load of {CORPUS_TARGET} is not finished ({summary['state']}). "
            "Finish `crossref-local db build` first."
        )
    return summary


# -- one file ----------------------------------------------------------------


def _create_temporary_tables(conn: Any) -> None:
    for new, table in ((_NEW_WORKS, works_table()), (_NEW_EDGES, edges_table())):
        columns = (
            ", ".join(WORK_COLUMNS)
            if new == _NEW_WORKS
            else "citing_year, citing_doi, cited_doi"
        )
        conn.execute(
            f"CREATE TEMP TABLE {new} ON COMMIT DROP AS "
            f"SELECT {columns} FROM {table} WITH NO DATA"
        )


def _write_works(conn: Any) -> tuple[int, int]:
    """Write the newer works; their keys go to ``written``. (new, updated)"""
    works = works_table()
    data = [c for c in WORK_COLUMNS if c != "_record"]
    changes = ", ".join(f"{c} = excluded.{c}" for c in data)
    conn.execute(
        "CREATE TEMP TABLE written (_record TEXT, is_new BOOLEAN) ON COMMIT DROP"
    )
    # A stored copy without a time cannot be shown to be newer, so it gives way.
    # The comparison is made on the locked row, so a Store.put cannot slip in
    # between.
    conn.execute(
        f"""
        WITH changed AS (
            INSERT INTO {works} AS old ({", ".join(WORK_COLUMNS)})
            SELECT {", ".join(WORK_COLUMNS)} FROM {_NEW_WORKS} ORDER BY _record
            ON CONFLICT (_record) DO UPDATE SET {changes},
                _revision = old._revision + 1, _hlc = DEFAULT,
                _field_hlc = DEFAULT, _seq = NULL
            WHERE {_stamp("old.metadata")} < {_stamp("excluded.metadata")}
               OR {_stamp("old.metadata")} = -1
            RETURNING _record, _revision = 1 AS is_new
        )
        INSERT INTO written SELECT _record, is_new FROM changed
        """
    )
    conn.execute("ANALYZE written")
    return conn.execute(
        "SELECT count(*) FILTER (WHERE is_new), count(*) FILTER (WHERE NOT is_new) "
        "FROM written"
    ).fetchone()


def _write_edges(conn: Any) -> tuple[int, int]:
    """Make the citations of the written works match. (added, removed)

    Most updates leave the reference list alone, so only the difference is
    written: the same result without a dead row for every unchanged pair.
    """
    edges = edges_table()
    conn.execute(f"CREATE INDEX ON {_NEW_EDGES} (citing_doi)")
    conn.execute(f"ANALYZE {_NEW_EDGES}")
    conn.execute(
        f"""
        CREATE TEMP TABLE old_edges ON COMMIT DROP AS
        SELECT e.ctid AS tid, e.citing_year, e.citing_doi, e.cited_doi
        FROM written w JOIN {edges} e ON e.citing_doi = w._record
        WHERE NOT w.is_new
        """
    )
    conn.execute("ANALYZE old_edges")
    same = (
        "o.citing_doi = n.citing_doi AND o.cited_doi = n.cited_doi "
        "AND o.citing_year IS NOT DISTINCT FROM n.citing_year"
    )
    # In two steps, so that the big table is reached by row address only.
    conn.execute(
        "CREATE TEMP TABLE gone_edges ON COMMIT DROP AS SELECT o.tid FROM old_edges o "
        f"WHERE NOT EXISTS (SELECT 1 FROM {_NEW_EDGES} n WHERE {same})"
    )
    conn.execute("ANALYZE gone_edges")
    removed = conn.execute(
        f"DELETE FROM {edges} e USING gone_edges g WHERE e.ctid = g.tid"
    ).rowcount
    added = conn.execute(
        f"INSERT INTO {edges} (citing_year, citing_doi, cited_doi) "
        f"SELECT n.citing_year, n.citing_doi, n.cited_doi FROM {_NEW_EDGES} n "
        "JOIN written w ON w._record = n.citing_doi "
        f"WHERE NOT EXISTS (SELECT 1 FROM old_edges o WHERE {same})"
    ).rowcount
    return added, removed


def _merge_day(conn: Any, folder: Path, day: date, citations: bool) -> dict[str, Any]:
    path = day_file(folder, day)
    size = path.stat().st_size
    reader = PartReader(
        conn, path.name, citations, works=_NEW_WORKS, edges=_NEW_EDGES
    )
    try:
        with conn.transaction():
            _create_temporary_tables(conn)
            conn.execute(f"DELETE FROM {SKIPS} WHERE part = %s", (path.name,))
            # A day on which CrossRef changed nothing is a valid, empty file.
            reader.read(path, allow_empty=True)
            twice = remove_duplicates(
                conn, _NEW_WORKS, _NEW_EDGES, citations=citations, part=path.name
            )
            conn.execute(f"ANALYZE {_NEW_WORKS}")
            new, updated = _write_works(conn)
            added, removed = _write_edges(conn) if citations else (0, 0)
            copy_skips(conn, reader.skips)
            conn.execute(
                f"""
                INSERT INTO {DAYS} AS old (day, bytes, status, records, new_works,
                    updated_works, kept_works, edges_added, edges_removed, skipped,
                    notes, finished_at)
                VALUES (%s, %s, 'done', %s, %s, %s, %s, %s, %s, %s, %s,
                        clock_timestamp())
                ON CONFLICT (day) DO UPDATE SET bytes = excluded.bytes,
                    status = 'done', error = NULL, records = excluded.records,
                    new_works = old.new_works + excluded.new_works,
                    updated_works = old.updated_works + excluded.updated_works,
                    kept_works = excluded.kept_works,
                    edges_added = old.edges_added + excluded.edges_added,
                    edges_removed = old.edges_removed + excluded.edges_removed,
                    skipped = excluded.skipped, notes = excluded.notes,
                    finished_at = excluded.finished_at
                """,
                (
                    *(day, size, reader.records, new, updated),
                    reader.loaded - twice - new - updated,
                    *(added, removed, len(reader.skips), json.dumps(reader.notes)),
                ),
            )
    except DamagedPartError as exc:
        conn.execute(
            f"INSERT INTO {DAYS} (day, bytes, status, error, finished_at) "
            "VALUES (%s, %s, 'failed', %s, clock_timestamp()) ON CONFLICT (day) "
            "DO UPDATE SET bytes = excluded.bytes, status = 'failed', "
            "error = excluded.error, finished_at = excluded.finished_at",
            (day, size, str(exc)),
        )
        return {"status": "failed", "error": str(exc)}
    return {
        "status": "done",
        "records": reader.records,
        "new": new,
        "updated": updated,
    }


# -- after the files ---------------------------------------------------------


def _vacuum(conn: Any, say: Callable[[str], None]) -> list[str]:
    """Make the space of replaced rows usable for the next month's."""
    done = []
    conn.execute("SELECT pg_stat_force_next_flush()")
    for table in (works_table(), edges_table()):
        dead, live = conn.execute(
            "SELECT n_dead_tup, n_live_tup FROM pg_stat_user_tables "
            "WHERE relid = to_regclass(%s)",
            (table,),
        ).fetchone()
        if dead > _DEAD_SHARE * max(live, 1):
            say(f"vacuum {table}: {dead:,} replaced rows")
            conn.execute(f"VACUUM (ANALYZE) {table}")
            done.append(table)
    return done


def _record_date(stores: dict[str, Any], last: date) -> dict[str, int]:
    """Exact counts, the coverage record, and last of all the date."""
    from .._core.ingest import set_sync_value
    from .._core.stats import COVERAGE_KEY, get_counts, refresh_stats

    before = get_counts(stores["corpus_stats"])
    counts = refresh_stats(
        stores["corpus_stats"], works=stores["works"], citations=stores["citations"]
    )
    for name in ("works", "citations"):
        # refresh_stats() writes 0 for a count that failed.
        if before.get(name) and not counts[name]:
            raise RuntimeError(f"Counting the {name} failed; the date was not moved.")
    sync = stores["sync_state"]
    coverage = json.loads(sync.get({"key": COVERAGE_KEY}).values["value"])
    coverage.update(
        works=counts["works"],
        citations=counts["citations"],
        merged_until=last.isoformat(),
        merged_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    set_sync_value(COVERAGE_KEY, json.dumps(coverage, sort_keys=True), sync)
    set_sync_value("last_sync_date", last.isoformat(), sync)
    return counts


def plan_merge(
    folder: str | Path, dsn: str | None, *, allow_store_server: bool = False
) -> dict[str, Any]:
    """What :func:`merge_days` would do. Reads only."""
    return merge_days(
        folder, dsn, min_free_gb=0, allow_store_server=allow_store_server, dry_run=True
    )


def merge_days(
    folder: str | Path,
    dsn: str | None,
    *,
    min_free_gb: float,
    disk_path: str | None = None,
    max_files: int | None = None,
    vacuum: bool = True,
    memory: str = "1GB",
    allow_store_server: bool = False,
    dry_run: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Merge every day file in ``folder`` that is not merged yet.

    ``summary["state"]`` is ``current`` (the date is the last file's), ``partial``
    (files left because of ``max_files``), ``gap`` (days missing) or ``failed``
    (damaged files). Only ``current`` moves the date.

    Raises:
        BuildRefusedError: before anything was written.
        OutOfSpaceError: the limit was reached; run again after making room.
    """
    from .._core.ingest import get_last_sync_date

    say = progress or (lambda _line: None)
    dsn = check_dsn(dsn, allow_store_server=allow_store_server)
    folder = Path(folder)
    found = _find_days(folder)
    with closing(open_target(dsn)) as conn:
        corpus = _check_corpus(conn, dsn)
        stores = open_stores(dsn)
        try:
            recorded = get_last_sync_date(stores["sync_state"])
            if recorded is None:
                raise BuildRefusedError("The corpus has no recorded sync date.")
            first = parse_day(recorded, "The recorded sync date")
            to_do = _to_merge(found, _known_days(conn))
            if dry_run:
                known = _known_days(conn)
                done = {d for d, (status, _) in known.items() if status == "done"}
                return {
                    "target": CORPUS_TARGET,
                    "last_sync_date": recorded,
                    "to_merge": [d.isoformat() for d in to_do],
                    "missing_days": _names(
                        _gaps(first, set(found) | set(known) | {first}, done | set(found))
                    ),
                }
            guard = SpaceGuard(conn, min_free_gb, disk_path)
            guard.check()
            create_day_table(conn)
            conn.execute(
                "SELECT set_config('maintenance_work_mem', %s, false), "
                "set_config('work_mem', '64MB', false), "
                "set_config('temp_buffers', '64MB', false), "
                # Values keep the compression they got in the temporary table.
                "set_config('default_toast_compression', %s, false)",
                (memory, read_meta(conn).get("compression", "pglz")),
            )
            chosen = to_do[:max_files]
            for number, day in enumerate(chosen, 1):
                start = time.monotonic()
                with guard.watch(conn):
                    result = _merge_day(
                        conn, folder, day, corpus["with_citations"]
                    )
                if result["status"] == "failed":
                    say(f"FAILED {day}: {result['error']}")
                    continue
                spent = max(time.monotonic() - start, 1e-6)
                say(
                    f"{day}: {result['records']:,} records, {result['new']:,} new, "
                    f"{result['updated']:,} updated, "
                    f"{result['records'] / spent:,.0f} records/s "
                    f"({number:,} of {len(chosen):,} files)"
                )
            vacuumed = []
            if vacuum and chosen:
                with guard.watch(conn):
                    vacuumed = _vacuum(conn, say)

            known = _known_days(conn)
            done = {d for d, (status, _) in known.items() if status == "done"}
            failed = sorted(d for d, (status, _) in known.items() if status == "failed")
            left = [d for d in _to_merge(found, known) if d not in failed]
            missing = _gaps(first, set(known) | set(found) | {first}, done)
            if failed:
                state = "failed"
            elif left:
                state = "partial"
            elif missing:
                state = "gap"
            else:
                state = "current"
                last = max(done)
                if last > first or to_do:
                    say(f"counting, then moving the sync date to {last}")
                    _record_date(stores, last)
            return {
                "target": CORPUS_TARGET,
                "state": state,
                "last_sync_date": get_last_sync_date(stores["sync_state"]),
                "files_merged": len(chosen) - len(set(failed) & set(chosen)),
                "files_left": len(left),
                "missing_days": _names([d for d in missing if d not in left]),
                "vacuumed": vacuumed,
                "merged_so_far": summarize(conn)["updates"],
            }
        finally:
            for store in stores.values():
                store.close()


def _names(days: list[date], most: int = 40) -> list[str]:
    names = [d.isoformat() for d in days[:most]]
    return names + ([f"and {len(days) - most:,} more"] if len(days) > most else [])


# EOF
