#!/usr/bin/env python3
# File: src/crossref_local/_build/loader.py
"""Load a folder of parts into a new database; safe to stop and run again.

1. check the target (:mod:`.target`) and the free space (:mod:`.space`);
2. register every part, then load the ones not yet done, a few at a time;
3. when every part is in, build the indexes and record what the data cover
   (:mod:`.finish`). A damaged part keeps the corpus unfinished: a server must
   not present data with a hole in it as complete.
"""

from __future__ import annotations

import multiprocessing
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .finish import run_steps
from .parts import list_parts, load_part
from .schema import (
    META,
    PARTS,
    create_load_tables,
    read_meta,
    tables_exist,
    write_meta,
)
from .space import SpaceGuard
from .status import summarize
from .target import CORPUS_TARGET, BuildRefusedError, check_dsn, connect, open_target

__all__ = ["DEFAULT_SOURCE", "DEFAULT_WORKERS", "build_corpus", "plan_build"]

DEFAULT_SOURCE = "CrossRef public data file"
DEFAULT_WORKERS = 2

Progress = Callable[[str], None]


def _check_date(text: str) -> str:
    try:
        date = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise BuildRefusedError(
            f"The cut-off date must be YYYY-MM-DD, got {text!r}."
        ) from None
    if date > datetime.now(timezone.utc):
        raise BuildRefusedError(f"The cut-off date {text} is in the future.")
    return text


def _find_parts(folder: Path, expect: int | None) -> dict[str, int]:
    found = list_parts(folder)
    if not found:
        raise BuildRefusedError(f"No *.jsonl.gz file under {folder}.")
    if expect is not None and len(found) != expect:
        raise BuildRefusedError(
            f"{len(found):,} parts under {folder}, expected {expect:,}. Finish the "
            "download first."
        )
    return found


def plan_build(
    folder: str | Path,
    dsn: str | None,
    *,
    cutoff: str,
    expect_parts: int | None = None,
    allow_store_server: bool = False,
) -> dict[str, Any]:
    """What :func:`build_corpus` would load. Connects to nothing."""
    dsn = check_dsn(dsn, allow_store_server=allow_store_server)
    _check_date(cutoff)
    found = _find_parts(Path(folder), expect_parts)
    return {
        "target": CORPUS_TARGET,
        "cutoff": cutoff,
        "parts": len(found),
        "compressed_gb": round(sum(found.values()) / 10**9, 3),
        "empty_parts": [name for name, size in found.items() if size == 0],
    }


def _register(conn: Any, found: dict[str, int], identity: dict[str, str]) -> None:
    """Note the parts and check that this is the same load as before."""
    meta = read_meta(conn)
    for key, value in identity.items():
        if key in meta and meta[key] != value:
            raise BuildRefusedError(
                f"This database holds a load with {key} = {meta[key]!r}, not "
                f"{value!r}. Use the same options, or a new database."
            )
    known = dict(conn.execute(f"SELECT part, bytes FROM {PARTS}").fetchall())
    done = {
        r[0] for r in conn.execute(f"SELECT part FROM {PARTS} WHERE status = 'done'")
    }
    changed = sorted(p for p in done if p in found and found[p] != known[p])
    if changed:
        raise BuildRefusedError(
            f"{len(changed)} parts changed after they were loaded, for example "
            f"{changed[0]}. Load into a new database."
        )
    # A part that was damaged, and is now gone, is still missing from the corpus.
    lost = sorted(set(known) - done - set(found))
    if lost:
        raise BuildRefusedError(
            f"{len(lost)} parts are not loaded and no longer in the folder, for "
            f"example {lost[0]}."
        )
    new = sorted(set(found) - set(known))
    if new and meta.get("load_completed"):
        raise BuildRefusedError(
            f"This load is complete, but the folder has {len(new)} more parts, for "
            f"example {new[0]}. Load into a new database."
        )
    with conn.transaction():
        write_meta(conn, identity)
        with conn.cursor() as cur:
            cur.executemany(
                f"INSERT INTO {PARTS} (part, bytes) VALUES (%s, %s) "
                "ON CONFLICT (part) DO UPDATE SET bytes = EXCLUDED.bytes",
                [(p, found[p]) for p in sorted(set(found) - done)],
            )


# -- workers -----------------------------------------------------------------

_worker: dict[str, Any] = {}


def _start_worker(dsn: str, folder: str, citations: bool, pause: float) -> None:
    import signal

    # Ctrl-C goes to the whole process group. The parent decides; a worker
    # finishes the part it is on.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    parent = multiprocessing.parent_process()

    def follow_parent() -> None:
        parent.join()
        os._exit(1)

    threading.Thread(target=follow_parent, daemon=True).start()
    _worker.update(
        conn=connect(dsn, name="crossref-local db build worker"),
        folder=Path(folder),
        citations=citations,
        pause=pause,
    )


def _work(part: str) -> dict[str, Any]:
    result = load_part(_worker["conn"], _worker["folder"], part, _worker["citations"])
    time.sleep(_worker["pause"])
    return result


def _duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes else f"{seconds:.0f}s"


class _Meter:
    """Rate and remaining time, by compressed bytes, of this run."""

    def __init__(self, sizes: dict[str, int], total: int, say: Progress, every: float):
        self.sizes, self.total, self.say, self.every = sizes, total, say, every
        self.start = self.last = time.monotonic()
        self.parts = self.records = self.bytes = 0
        self.to_do = sum(sizes.values())

    def add(self, result: dict[str, Any]) -> None:
        self.parts += 1
        self.records += result["records"]
        self.bytes += self.sizes[result["part"]]
        now = time.monotonic()
        if now - self.last >= self.every or self.parts == len(self.sizes):
            self.last = now
            spent = max(now - self.start, 1e-6)
            left = (self.to_do - self.bytes) * spent / max(self.bytes, 1)
            done = self.total - len(self.sizes) + self.parts
            self.say(
                f"{done:,}/{self.total:,} parts, {self.records:,} records in this "
                f"run, {self.records / spent:,.0f} records/s, "
                f"{_duration(left)} left for loading"
            )


def _load(
    dsn: str,
    folder: Path,
    sizes: dict[str, int],
    total: int,
    guard: SpaceGuard,
    *,
    citations: bool,
    workers: int,
    pause: float,
    say: Progress,
    every: float,
) -> None:
    meter = _Meter(sizes, total, say, every)
    if workers == 1:
        with connect(dsn, name="crossref-local db build worker") as conn:
            for part in sizes:
                guard.check()
                result = load_part(conn, folder, part, citations)
                if result["status"] == "failed":
                    say(f"FAILED {part}: {result['error']}")
                meter.add(result)
                time.sleep(pause)
        return
    pool = ProcessPoolExecutor(
        max_workers=min(workers, len(sizes)),
        mp_context=multiprocessing.get_context("spawn"),
        initializer=_start_worker,
        initargs=(dsn, str(folder), citations, pause),
    )
    queue = iter(sizes)
    running: set = set()
    try:
        while True:
            # Few parts ahead, so that a stop takes effect within seconds.
            while len(running) < workers + 1:
                part = next(queue, None)
                if part is None:
                    break
                guard.check()
                running.add(pool.submit(_work, part))
            if not running:
                return
            finished, running = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                result = future.result()
                if result["status"] == "failed":
                    say(f"FAILED {result['part']}: {result['error']}")
                meter.add(result)
    finally:
        # Parts in progress are finished, those not started are dropped.
        pool.shutdown(wait=True, cancel_futures=True)


def build_corpus(
    folder: str | Path,
    dsn: str | None,
    *,
    cutoff: str,
    min_free_gb: float,
    source: str = DEFAULT_SOURCE,
    disk_path: str | None = None,
    citations: bool = True,
    workers: int = DEFAULT_WORKERS,
    pause: float = 0.0,
    max_parts: int | None = None,
    expect_parts: int | None = None,
    index: bool = True,
    memory: str = "1GB",
    allow_store_server: bool = False,
    progress: Progress | None = None,
    progress_every: float = 30.0,
) -> dict[str, Any]:
    """Load ``folder`` into the new database ``dsn`` and return a summary.

    Running it again continues where the last run stopped. ``summary["state"]``
    is ``complete``, ``loaded`` (indexes to do), ``partial`` (parts to do) or
    ``failed`` (damaged parts).

    Args:
        cutoff: The date the source is complete up to. It becomes the date from
            which ``update-db`` continues, once every part is in.
        min_free_gb: Stop before free disk space falls below this.
        pause: Seconds each worker rests after a part, to spare the server.
        max_parts: Stop after this many parts, for a trial or a time window.
        expect_parts: Refuse unless the folder holds exactly this many.
        memory: ``maintenance_work_mem`` for the index builds.

    Raises:
        BuildRefusedError: before anything was written.
        OutOfSpaceError: the limit was reached; run again after making room.
    """
    say = progress or (lambda _line: None)
    dsn = check_dsn(dsn, allow_store_server=allow_store_server)
    _check_date(cutoff)
    if workers < 1:
        raise BuildRefusedError("At least one worker is needed.")
    folder = Path(folder)
    found = _find_parts(folder, expect_parts)

    conn = open_target(dsn)
    try:
        guard = SpaceGuard(conn, min_free_gb, disk_path)
        guard.check()
        if not tables_exist(conn, [META]):
            say(f"new corpus in {CORPUS_TARGET}")
            create_load_tables(conn)
            write_meta(conn, {"load_started": datetime.now(timezone.utc).isoformat()})
        _register(
            conn,
            found,
            {"source": source, "cutoff": cutoff, "citations": str(citations)},
        )
        to_do = dict(
            conn.execute(
                f"SELECT part, bytes FROM {PARTS} WHERE status <> 'done' ORDER BY part"
            ).fetchall()
        )
        if to_do:
            total = conn.execute(f"SELECT count(*) FROM {PARTS}").fetchone()[0]
            say(f"{len(to_do):,} of {total:,} parts to load, {workers} workers")
            if max_parts is not None:
                to_do = dict(list(to_do.items())[:max_parts])
            if to_do:
                _load(
                    dsn,
                    folder,
                    to_do,
                    total,
                    guard,
                    citations=citations,
                    workers=workers,
                    pause=pause,
                    say=say,
                    every=progress_every,
                )
        if index and summarize(conn)["state"] == "loaded":
            run_steps(conn, dsn, guard, workers=workers, memory=memory, say=say)
        return {"target": CORPUS_TARGET, **summarize(conn)}
    finally:
        conn.close()


# EOF
