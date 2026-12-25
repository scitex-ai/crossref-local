#!/usr/bin/env python3
# File: src/crossref_local/_build/parts.py
"""Read one ``*.jsonl.gz`` part and COPY it, all or nothing.

A part's rows and its "done" mark are written in one transaction. A run killed
in the middle leaves the part "pending" with no visible row, and the rerun
loads it from the start.
"""

from __future__ import annotations

import gzip
import json
import zlib
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from .._core.normalize import DOI_MAX_BYTES, clean_item, reference_dois, work_values
from .schema import EDGE_COLUMNS, PARTS, SKIPS, WORK_COLUMNS, edges_table, works_table

__all__ = [
    "DamagedPartError",
    "PartReader",
    "copy_rows",
    "copy_skips",
    "list_parts",
    "load_part",
]

PATTERN = "*.jsonl.gz"

#: Records per COPY. Bounds the memory of a worker (about 7 kB a record).
_CHUNK = 2_500

#: Characters kept of the DOI and the detail of a skipped record.
_DETAIL_MAX = 500

_DOI_AT = WORK_COLUMNS.index("doi")
_YEAR_AT = WORK_COLUMNS.index("year")


class DamagedPartError(RuntimeError):
    """The part is not a whole, readable file."""


def list_parts(folder: Path) -> dict[str, int]:
    """``{path relative to folder: size}`` of every part, sorted."""
    found = sorted(p for p in Path(folder).rglob(PATTERN) if p.is_file())
    return {str(p.relative_to(folder)): p.stat().st_size for p in found}


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _lines(path: Path) -> Iterator[tuple[int, bytes]]:
    """Every line of the part. Raises when the file is empty or cut off."""
    try:
        if path.stat().st_size == 0:
            raise DamagedPartError("the file is empty")
        with gzip.open(path, "rb") as handle:
            yield from enumerate(handle, 1)
    except (EOFError, zlib.error, OSError) as exc:
        raise DamagedPartError(f"{type(exc).__name__}: {exc}") from None


class PartReader:
    """Copies one part into two tables; keeps counters, skips and the open chunk."""

    def __init__(
        self,
        conn: Any,
        part: str,
        citations: bool,
        *,
        works: str | None = None,
        edges: str | None = None,
    ):
        self.conn = conn
        self.works_table = works or works_table()
        self.edges_table = edges or edges_table()
        self.part = part
        self.citations = citations
        self.records = self.loaded = self.edges = 0
        self.notes: dict[str, int] = {}
        self.skips: list[tuple] = []
        self.chunk: list[tuple[int, tuple, list]] = []

    def skip(self, line: int, reason: str, doi: str | None, detail: str) -> None:
        def safe(text: str | None) -> str | None:
            return None if text is None else clean_item(text)[:_DETAIL_MAX]

        self.skips.append((self.part, line, reason, safe(doi), safe(detail)))

    def read(self, path: Path, *, allow_empty: bool = False) -> None:
        for number, raw in _lines(path):
            if not raw.strip():
                continue
            self.records += 1
            self._read_line(number, raw)
            if len(self.chunk) >= _CHUNK:
                self._flush()
        self._flush()
        if not self.loaded and (self.records or not allow_empty):
            why = f", first problem: {self.skips[0][2]}" if self.skips else ""
            raise DamagedPartError(f"no usable record in {self.records} lines{why}")

    def _read_line(self, number: int, raw: bytes) -> None:
        try:
            text = raw.decode("utf-8")
            item = json.loads(text, parse_constant=_refuse_constant)
        except (ValueError, RecursionError) as exc:
            # A last line that is no JSON and has no line end: the text was cut
            # off before it was compressed.
            if not raw.endswith(b"\n"):
                raise DamagedPartError(f"cut off in line {number}") from None
            reason = "not_utf8" if isinstance(exc, UnicodeDecodeError) else "bad_json"
            self.skip(number, reason, None, str(exc))
            return
        if not isinstance(item, dict):
            self.skip(number, "not_a_record", None, type(item).__name__)
            return
        # The line itself is stored, unless it holds a character PostgreSQL
        # refuses. Only an escape can carry one through the JSON parser.
        if "\\u0000" in text or "\\ud" in text or "\\uD" in text:
            item = clean_item(item, self.notes)
            text = json.dumps(item, ensure_ascii=False)
        values = work_values(item, self.notes)
        if values is None:
            self.skip(number, "no_doi", None, text)
            return
        doi = values["doi"]
        if len(doi.encode("utf-8")) > DOI_MAX_BYTES:
            self.skip(number, "doi_too_long", doi, f"{len(doi)} characters")
            return
        values["_record"] = doi
        values["metadata"] = text
        cited = reference_dois(item, self.notes) if self.citations else []
        self.chunk.append((number, tuple(values[c] for c in WORK_COLUMNS), cited))

    def _flush(self) -> None:
        import psycopg

        if not self.chunk:
            return
        kept = self.chunk
        try:
            with self.conn.transaction():
                rows = (row for _, row, _ in kept)
                copy_rows(self.conn, self.works_table, WORK_COLUMNS, rows)
        except psycopg.Error as exc:
            if not _is_record_fault(exc):
                raise
            kept = self._insert_one_by_one()
        edges = [
            (row[_YEAR_AT], row[_DOI_AT], cited)
            for _, row, dois in kept
            for cited in dois
        ]
        copy_rows(self.conn, self.edges_table, EDGE_COLUMNS, edges)
        self.loaded += len(kept)
        self.edges += len(edges)
        self.chunk = []

    def _insert_one_by_one(self) -> list[tuple[int, tuple, list]]:
        """PostgreSQL refused a value we did not foresee: find it, skip it."""
        import psycopg

        sql = (
            f"INSERT INTO {self.works_table} ({', '.join(WORK_COLUMNS)}) "
            f"VALUES ({', '.join(['%s'] * len(WORK_COLUMNS))})"
        )
        kept = []
        for entry in self.chunk:
            number, row, _ = entry
            try:
                with self.conn.transaction():
                    self.conn.execute(sql, row)
                kept.append(entry)
            except psycopg.Error as exc:
                if not _is_record_fault(exc):
                    raise
                self.skip(number, "refused_by_postgresql", row[_DOI_AT], str(exc))
        return kept


def _is_record_fault(exc: Any) -> bool:
    """Whether the error is about a value (skip it) or the server (stop)."""
    import psycopg

    if exc.sqlstate is None:  # raised by the driver, before the server saw it
        return isinstance(exc, psycopg.DataError)
    return exc.sqlstate[:2] in ("22", "54")  # data exception, limit exceeded


def copy_rows(
    conn: Any, table: str, columns: tuple[str, ...], rows: Iterable[tuple]
) -> None:
    with conn.cursor() as cur:
        with cur.copy(f"COPY {table} ({', '.join(columns)}) FROM STDIN") as copy:
            for row in rows:
                copy.write_row(row)


def copy_skips(conn: Any, skips: list[tuple]) -> None:
    copy_rows(conn, SKIPS, ("part", "line", "reason", "doi", "detail"), skips)


def load_part(conn: Any, folder: Path, part: str, citations: bool) -> dict[str, Any]:
    """Load one part, or record it as failed. Returns what happened."""
    state = PartReader(conn, part, citations)
    try:
        with conn.transaction():
            # The row lock makes a second loader of this part wait, then see
            # "done". It keeps a leftover worker from doubling rows.
            status = conn.execute(
                f"SELECT status FROM {PARTS} WHERE part = %s FOR UPDATE", (part,)
            ).fetchone()[0]
            if status == "done":
                return {"part": part, "status": "done", "records": 0}
            state.read(Path(folder) / part)
            copy_skips(conn, state.skips)
            conn.execute(
                f"UPDATE {PARTS} SET status = 'done', records = %s, loaded = %s, "
                "edges = %s, skipped = %s, notes = %s, error = NULL, "
                "finished_at = clock_timestamp() WHERE part = %s",
                (
                    state.records,
                    state.loaded,
                    state.edges,
                    len(state.skips),
                    json.dumps(state.notes),
                    part,
                ),
            )
    except DamagedPartError as exc:
        conn.execute(
            f"UPDATE {PARTS} SET status = 'failed', error = %s, "
            "finished_at = clock_timestamp() WHERE part = %s AND status <> 'done'",
            (str(exc), part),
        )
        return {"part": part, "status": "failed", "records": 0, "error": str(exc)}
    return {"part": part, "status": "done", "records": state.records}


# EOF
