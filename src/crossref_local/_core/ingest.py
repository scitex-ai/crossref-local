#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Differential (incremental) ingest of CrossRef works into the store.

Refreshes the works collection from the CrossRef REST API: only works whose
``from-update-date`` is newer than the recorded watermark are fetched and
upserted, one by one, without citation pairs.

FOR SMALL STORES ONLY. A corpus built from the yearly public data file has its
own way to stay current (``crossref-local db fetch`` and ``db merge``), and this
module refuses it; it also refuses a range of more than :data:`MAX_WORKS`.

Steps:
    1. Read the watermark from the sync-state collection.
    2. Deep-page the CrossRef REST API from ``from-update-date=<since>``
       (``cursor=*`` -> ``message.next-cursor`` until a short page arrives).
    3. Normalise each CrossRef JSON work into a works record and upsert it.
    4. Advance the watermark ONLY after a successful run, so an interrupted
       run re-covers the same range and leaves no gap.

WHY THIS LIVES IN THE PACKAGE NOW
---------------------------------
It used to be ``scripts/database/10_differential_update.py``, loaded by file
path through ``importlib.spec_from_file_location`` because it sat outside
the importable package — and it reached further still, prepending a
vendored loader project under ``vendor/`` to ``sys.path`` to borrow that
project's row model and table DDL so the incremental path would write rows
shaped exactly like the bulk loader's.

Both detours existed to agree with a file format. That file is gone: the
schema in :mod:`crossref_local._core.store` is the single declaration of a
work's shape, and :mod:`.normalize` the single way to fill it, shared with
the bulk loader. So the engine is an ordinary module, imported by name.

There is also no separate index to maintain. ``title`` / ``abstract`` /
``authors`` are fields on the record, written in the same upsert — which
removes the class of bug where a work was present but unsearchable because
the second write was skipped or the index had not been built.
"""

from __future__ import annotations

import argparse
import json
import scitex_logging as slogging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Callable, Optional, TYPE_CHECKING

from .crossref_api import CrossrefApi
from .normalize import clean_item, work_values
from .store import sync_state_store, works_store

if TYPE_CHECKING:  # pragma: no cover - typing only
    from scitex_dev.store import Store

__all__ = [
    "IncompleteFeedError",
    "MAX_WORKS",
    "NoSyncDateError",
    "NotForThisStoreError",
    "differential_update",
    "get_last_sync_date",
    "iter_crossref_works",
    "set_sync_value",
    "upsert_work",
    "work_values",
]

DEFAULT_ROWS = 1000

#: The most works one run accepts. They are written one at a time, each with an
#: operation-log row, at some hundreds a second; CrossRef changes about 100,000
#: a day.
MAX_WORKS = 1_000_000

_BULK_ROUTE = (
    "Build a corpus with `crossref-local db build`, and keep it current with "
    "`crossref-local db fetch` and `crossref-local db merge`."
)

#: How many upserts share one transaction. The primitive commits per
#: operation outside a batch, and one logical upsert costs three statements,
#: so batching is worth ~9x on this workload (measured upstream).
BATCH_SIZE = 500

logger = slogging.getLogger(__name__)


class IncompleteFeedError(RuntimeError):
    """The feed ended early. Nothing may be recorded as synced."""


class NoSyncDateError(RuntimeError):
    """No sync date is recorded and the caller gave none."""


class NotForThisStoreError(RuntimeError):
    """This route would be too slow, or would leave the corpus incomplete."""


# ---------------------------------------------------------------------------
# Watermark helpers
# ---------------------------------------------------------------------------
def get_last_sync_date(store: "Optional[Store]" = None) -> Optional[str]:
    """Return the recorded ``last_sync_date``, or ``None`` if unset.

    A store that cannot be read raises. Answering ``None`` there would report
    "never synced" for a corpus whose date is merely out of reach.
    """
    store = store if store is not None else sync_state_store()
    row = store.get({"key": "last_sync_date"})
    if row is None:
        return None
    value = row.values.get("value")
    return str(value) if value else None


def set_sync_value(key: str, value: str, store: "Optional[Store]" = None) -> None:
    """Upsert one sync-state key/value pair."""
    from scitex_dev.store import ANY_REVISION

    store = store if store is not None else sync_state_store()
    store.put({"key": key, "value": value}, expected_revision=ANY_REVISION)


# ---------------------------------------------------------------------------
# CrossRef REST API fetcher (network path; injectable for tests)
# ---------------------------------------------------------------------------
# Offline feed override: when this env var points to a JSON file, pages are
# read from it instead of the network. The file is a JSON list of
# ``message`` objects (``{"items": [...], "next-cursor": ...}``) returned
# one per successive cursor. Lets callers (CI, cron dry-runs, air-gapped
# hosts) drive the real code path against a fixed feed with no network.
_FEED_ENV_VAR = "CROSSREF_LOCAL_UPDATE_FEED"


def _feed_pages() -> Optional[list]:
    """Load the offline feed pages if the feed env var is set."""
    feed_path = os.environ.get(_FEED_ENV_VAR)
    if not feed_path:
        return None
    with open(feed_path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _make_feed_fetcher(pages: list) -> "Callable[[str, str, int, str], dict]":
    """Return a fetcher that serves the given feed pages in order."""
    state = {"i": 0}

    def fetch(since, cursor, rows, mailto):
        idx = min(state["i"], len(pages) - 1)
        state["i"] += 1
        return pages[idx]

    return fetch


def http_fetch_page(since: str, cursor: str, rows: int, mailto: "Optional[str]") -> dict:
    """Fetch one page of the CrossRef ``/works`` cursor feed.

    Returns the parsed ``message`` object, which carries ``items`` and
    ``next-cursor``. This is the ONLY function here that touches the network; an
    offline feed file (``CROSSREF_LOCAL_UPDATE_FEED``) short-circuits it,
    and tests may also inject a fetcher directly.
    """
    return CrossrefApi(contact=mailto, say=logger.warning).message(
        filter=f"from-update-date:{since}", rows=rows, cursor=cursor
    )


def iter_crossref_works(
    since: str,
    rows: int = DEFAULT_ROWS,
    mailto: Optional[str] = None,
    fetch_page: "Optional[Callable[[str, str, int, str], dict]]" = None,
    max_works: Optional[int] = None,
):
    """Yield CrossRef work items via cursor deep-paging.

    Starts at ``cursor=*`` and follows ``message.next-cursor`` until a page
    returns fewer than ``rows`` items (the deep-paging terminator).

    Raises :class:`IncompleteFeedError` when the feed stops before its end: an
    answer without ``items``, a full page with no cursor to go on with, the
    same full page twice, or fewer works than ``total-results`` announced.
    Ending quietly there would let the caller record a sync date that covers
    works it never received.

    Parameters
    ----------
    since : str
        Start date (``YYYY-MM-DD``) for the ``from-update-date`` filter.
    rows : int
        Page size requested from the API.
    mailto : str, optional
        Contact address to name in requests; by default the one in
        ``CROSSREF_LOCAL_CONTACT_EMAIL``, or none.
    max_works : int, optional
        Raise :class:`NotForThisStoreError` before the first work when the feed
        announces more than this.
    fetch_page : callable, optional
        Injected page fetcher ``(since, cursor, rows, mailto) -> message``.
        Defaults to :func:`http_fetch_page`. Tests pass a fake here so no
        network call is made.
    """
    if fetch_page is None:
        feed = _feed_pages()
        if feed is not None:
            fetch_page = _make_feed_fetcher(feed)
    fetch = fetch_page or http_fetch_page
    cursor = "*"
    seen = 0
    announced = None
    previous = None
    while True:
        message = fetch(since, cursor, rows, mailto)
        items = message.get("items")
        if items is None:
            raise IncompleteFeedError(
                f"CrossRef answered without an item list after {seen:,} works."
            )
        if announced is None:
            announced = message.get("total-results")
            if max_works and isinstance(announced, int) and announced > max_works:
                raise NotForThisStoreError(
                    f"CrossRef announces {announced:,} works changed since {since}, "
                    f"more than the {max_works:,} this command accepts. {_BULK_ROUTE}"
                )
        # The API may repeat one cursor string for every page, so an unchanged
        # cursor is not the end. An unchanged full PAGE is a feed that is stuck.
        dois = [item.get("DOI") for item in items]
        if len(items) >= rows and dois == previous:
            raise IncompleteFeedError(
                f"CrossRef sent the same page twice after {seen:,} works."
            )
        previous = dois
        yield from items
        seen += len(items)
        # Deep-paging terminates when a page is not full.
        if len(items) < rows:
            break
        cursor = message.get("next-cursor")
        if not cursor:
            raise IncompleteFeedError(
                f"CrossRef sent a full page without a cursor after {seen:,} works."
            )
    if isinstance(announced, int) and seen < announced:
        raise IncompleteFeedError(
            f"CrossRef announced {announced:,} works but sent {seen:,}."
        )


# ---------------------------------------------------------------------------
# Upsert (the normalisation is .normalize, shared with the bulk loader)
# ---------------------------------------------------------------------------
def upsert_work(store: "Store", item: dict) -> bool:
    """Normalise and upsert a single CrossRef work. Returns whether it wrote.

    ``ANY_REVISION`` rather than a read-then-compare: an ingest run is
    authoritative for the record it just fetched, and there is no value read
    from the store that a concurrent writer could invalidate. The compare-
    and-swap exists to protect a read-modify-write, and this is neither.
    """
    from scitex_dev.store import ANY_REVISION

    values = work_values(clean_item(item))
    if values is None:
        return False
    store.put(values, expected_revision=ANY_REVISION)
    return True


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def differential_update(
    since: Optional[str] = None,
    rows: int = DEFAULT_ROWS,
    mailto: Optional[str] = None,
    dry_run: bool = False,
    fetch_page: "Optional[Callable[[str, str, int, str], dict]]" = None,
    store: "Optional[Store]" = None,
    sync_store: "Optional[Store]" = None,
    refresh_counts: bool = True,
    max_works: Optional[int] = MAX_WORKS,
) -> dict:
    """Run the incremental CrossRef update.

    Parameters
    ----------
    since : str, optional
        Override start date (``YYYY-MM-DD``). Defaults to the recorded
        watermark. With neither, the run stops with :class:`NoSyncDateError`.
    rows : int
        API page size.
    mailto : str, optional
        Contact address to name in requests.
    dry_run : bool
        Page the API to COUNT what would be upserted; write nothing.
    fetch_page : callable, optional
        Injected page fetcher (tests avoid the network via this).
    store, sync_store : Store, optional
        Works and sync-state stores; this host's are opened otherwise.
    refresh_counts : bool
        Recompute the exact-count cache after a successful run.
    max_works : int, optional
        Refuse a feed that announces more works than this.

    Raises
    ------
    NoSyncDateError
        No date is recorded and none was given.
    NotForThisStoreError
        The store holds a bulk-loaded corpus, or the feed is too large.

    Returns
    -------
    dict
        Statistics: ``records_upserted``, ``elapsed_seconds``,
        ``last_sync_date`` (and ``dry_run`` when applicable).

    Raises
    ------
    ValueError
        No ``since`` was given and no watermark is recorded. Guessing a date
        would skip every older change for good, because a successful run then
        records today as the watermark.
    """
    sync = sync_store if sync_store is not None else sync_state_store()

    # A bulk-loaded corpus has citation pairs, which this route does not write,
    # and moving its date here would hide that from `db merge` for good.
    from .stats import COVERAGE_KEY

    if sync.get({"key": COVERAGE_KEY}) is not None:
        raise NotForThisStoreError(
            "This is a bulk-loaded corpus. `update-db` writes no citation pairs "
            "and would leave it incomplete. Use `crossref-local db fetch` and "
            "`crossref-local db merge`."
        )

    # Explicit `since` > recorded watermark > stop. There is no default range:
    # a guess such as "the last 7 days" leaves every older change out, and then
    # records a sync date that says they are in.
    recorded = get_last_sync_date(sync)
    if since is None:
        since = recorded
        if since:
            logger.info("Last sync date: %s", since)
    if since is None:
        raise NoSyncDateError(
            "No last sync date is recorded in this store. Pass --since "
            "YYYY-MM-DD with the date up to which the corpus is complete."
        )
    datetime.strptime(since, "%Y-%m-%d")

    # The UTC date at the START of the run. East of Greenwich the local date is
    # ahead of CrossRef's, and the works indexed in between would be skipped.
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    start_time = time.time()

    works = iter_crossref_works(
        since=since,
        rows=rows,
        mailto=mailto,
        fetch_page=fetch_page,
        max_works=max_works,
    )

    if dry_run:
        logger.info("DRY RUN — no changes will be made.")
        count = sum(1 for item in works if (item.get("DOI") or ""))
        elapsed = time.time() - start_time
        logger.info("[dry-run] %s works would be upserted.", f"{count:,}")
        return {
            "records_upserted": count,
            "elapsed_seconds": elapsed,
            "last_sync_date": since,
            "dry_run": True,
        }

    target = store if store is not None else works_store()
    upserted = 0
    without_doi = 0
    pending = 0
    batch = target.batch()
    batch.__enter__()
    try:
        for item in works:
            if upsert_work(target, item):
                upserted += 1
                pending += 1
            else:
                without_doi += 1
            if pending >= BATCH_SIZE:
                batch.__exit__(None, None, None)
                logger.info("Upserted %s works...", f"{upserted:,}")
                pending = 0
                batch = target.batch()
                batch.__enter__()
    except BaseException:
        batch.__exit__(*sys.exc_info())
        raise
    else:
        batch.__exit__(None, None, None)

    # Advance the watermark ONLY after a successful pass, so an interrupted
    # run re-covers the same range (no gaps). A run that started LATER than the
    # recorded date leaves a gap between the two, so it keeps the recorded one.
    if recorded and since > recorded:
        logger.warning(
            "This run started at %s but the corpus is complete only up to %s; "
            "the sync date stays %s.", since, recorded, recorded,
        )
        new_date = recorded
    else:
        new_date = today
        set_sync_value("last_sync_date", today, sync)
    set_sync_value(
        "last_update_completed", time.strftime("%Y-%m-%d %H:%M:%S"), sync
    )
    set_sync_value("last_update_records", str(upserted), sync)

    # Refresh the exact-count cache so info() and /info report exact counts
    # without ever counting on the read path. Slow here is fine — an update
    # run already takes minutes.
    if refresh_counts:
        try:
            from .stats import refresh_stats

            refresh_stats()
            logger.info("count cache refreshed (exact counts)")
        except Exception as exc:  # noqa: BLE001 - report, do not fail the run
            logger.warning(
                "count cache NOT refreshed (%s); run `crossref-local "
                "sync-stats` manually",
                type(exc).__name__,
            )

    elapsed = time.time() - start_time
    logger.info("=" * 60)
    logger.info("Differential update complete!")
    logger.info("  Records upserted: %s", f"{upserted:,}")
    if without_doi:
        logger.warning("  Records without a DOI, not stored: %s", without_doi)
    logger.info("  last_sync_date: %s", new_date)
    logger.info("  Elapsed: %.1f minutes", elapsed / 60)

    return {
        "records_upserted": upserted,
        "elapsed_seconds": elapsed,
        "last_sync_date": new_date,
        "records_without_doi": without_doi,
    }


def main(argv: "Optional[list[str]]" = None) -> None:
    """Command-line entry point (``python -m crossref_local._core.ingest``)."""
    slogging.set_level("info")
    parser = argparse.ArgumentParser(
        description="Incremental CrossRef store update (REST API)"
    )
    parser.add_argument(
        "--since", type=str, default=None,
        help="Start date (YYYY-MM-DD). Default: the last sync date recorded in "
        "the store; required when none is recorded.",
    )
    parser.add_argument(
        "--rows", type=int, default=DEFAULT_ROWS,
        help=f"API page size (default: {DEFAULT_ROWS})",
    )
    parser.add_argument(
        "--mailto", type=str, default=None,
        help="Contact address to name in requests.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Count updates without writing to the store.",
    )

    args = parser.parse_args(argv)

    stats = differential_update(
        since=args.since,
        rows=args.rows,
        mailto=args.mailto,
        dry_run=args.dry_run,
    )

    # The stats JSON is the command's product: prefix-free on stdout.
    slogging.getPlainConsole(__name__).emit(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()

# EOF
