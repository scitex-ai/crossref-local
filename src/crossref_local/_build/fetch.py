#!/usr/bin/env python3
# File: src/crossref_local/_build/fetch.py
"""Download what CrossRef changed, one file per day.

``YYYY-MM-DD.jsonl.gz`` holds every work whose ``update-date`` is that day (UTC),
one per line, like the parts of the yearly file. A file exists under that name
only when the day is whole, so a rerun fetches exactly the missing days.

LARGE DAYS. One listing is read with a cursor, which is lost when it is left
unused for some minutes, and with it everything read so far. So a day of more
than ``SLICE_MAX`` works is cut by the date the works were CREATED, in halves,
until each slice is small enough. Finished slices are kept under ``.partial/``;
a stopped run loses at most the slice it was on.

IS IT WHOLE? A listing must give at least as many different DOIs as it
announced. For a day in slices, CrossRef is asked for the day's total once more
at the end. A work that is updated again leaves its old day for the new one, so
that total can only fall while we read; the work then comes with the later day.

CrossRef sometimes sends a page that is short, or empty, before the end of a
listing (seen in 2 of the first 4 real days, 2026-12-25). So a listing ends at the
announced number of works, not at the first short page. A short or empty page is
asked for again with the same cursor, which brings the missing works (2 of 2 short
pages of a real listing, 2026-12-25). A listing that still ends with works missing is read again and only the missing
works are added, since every reading may lose different ones; one that keeps
breaking is cut in halves, down to ``SPLIT_MIN`` works.
"""

from __future__ import annotations

import fcntl
import gzip
import json
import os
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .._core.crossref_api import CrossrefApi, CrossrefApiError
from .._core.ingest import IncompleteFeedError
from .._core.normalize import normalize_doi
from .space import SpaceGuard
from .target import BuildRefusedError

__all__ = ["day_file", "fetch_days", "parse_day"]

#: Works in one cursor listing: 20 requests, some minutes. A listing that lost
#: works is read again as a whole, so small ones waste little.
SLICE_MAX = 20_000

ROWS = 1_000

#: Listings started over from the beginning before they are cut, or the run stops.
_LISTING_TRIES = 3

#: A listing of fewer works that keeps breaking is not cut any further.
SPLIT_MIN = 2_000

#: Empty pages in a row before a listing counts as broken.
_EMPTY_PAGES = 3

#: Times a page that came short before the end is asked for again.
_SHORT_PAGES = 2

#: Where cutting by creation date starts; DOIs were first registered around then.
#: The first slice also takes everything older.
_FIRST_CREATED = date(2000, 1, 1)

_ONE_DAY = timedelta(days=1)


def parse_day(text: str, name: str) -> date:
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise BuildRefusedError(f"{name} must be YYYY-MM-DD, got {text!r}.") from None


def day_file(folder: Path, day: date) -> Path:
    return Path(folder) / f"{day.isoformat()}.jsonl.gz"


def _line(item: dict) -> bytes:
    try:
        text = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        return text.encode("utf-8") + b"\n"
    except UnicodeEncodeError:  # half of a surrogate pair; the loader repairs it
        return json.dumps(item, separators=(",", ":")).encode("ascii") + b"\n"


class _Day:
    """One day's listing, whole or in slices."""

    def __init__(
        self,
        api: CrossrefApi,
        day: date,
        folder: Path,
        slice_max: int,
        split_min: int = SPLIT_MIN,
    ):
        self.api = api
        self.filter = f"from-update-date:{day},until-update-date:{day}"
        self.day = day
        self.partial = folder / ".partial" / day.isoformat()
        self.slice_max = slice_max
        self.split_min = split_min

    def total(self, created: str = "") -> int:
        """How many works CrossRef announces."""
        return self._announced(self.api.message(filter=self.filter + created, rows=0))

    @staticmethod
    def _announced(message: dict) -> int:
        total = message.get("total-results")
        if not isinstance(total, int):
            raise IncompleteFeedError("CrossRef did not say how many works there are.")
        return total

    def slices(self, first: date | None, last: date | None) -> Iterator[Path]:
        """Fetch the works created from ``first`` to ``last``; None is no bound."""
        name = f"{first or 'start'}_{last or 'end'}.jsonl.gz"
        path = self.partial / name
        created = (f",from-created-date:{first}" if first else "") + (
            f",until-created-date:{last}" if last else ""
        )
        low, high = first or _FIRST_CREATED, last or max(self.day, _FIRST_CREATED)
        if path.exists():
            yield path
        elif low >= high:
            self.listing(created, path)
            yield path
        elif self._read_in_one(created, path):
            yield path
        else:
            middle = low + (high - low) // 2
            yield from self.slices(first, middle)
            yield from self.slices(middle + _ONE_DAY, last)

    def _read_in_one(self, created: str, path: Path) -> bool:
        """Read the listing, unless it is too large or keeps breaking."""
        total = self.total(created)
        if total > self.slice_max:
            return False
        try:
            self.listing(created, path)
        except IncompleteFeedError as exc:
            if total <= self.split_min:
                raise
            self.api.say(f"{exc} Cutting this listing in halves.")
            return False
        return True

    def listing(self, created: str, path: Path) -> None:
        """Read one listing into ``path``; read it again for what is missing."""
        self.partial.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.unlink(missing_ok=True)  # left by a run that was stopped
        kept: set[str] = set()
        before: int | None = None
        for attempt in range(1, _LISTING_TRIES + 1):
            try:
                first = self._page(created, "*")
                announced = self._announced(first)
                if before not in (None, announced):
                    # Works were changed again and left for a later day. Those
                    # read before would hide as many that are really missing.
                    kept.clear()
                    temporary.unlink(missing_ok=True)
                before = announced
                self._read_listing(created, first, temporary, kept)
                _publish(temporary, path)
                return
            except IncompleteFeedError as exc:
                if attempt == _LISTING_TRIES:
                    raise IncompleteFeedError(
                        f"{self.day}: {exc} Tried {attempt} times; the day is not "
                        "kept as complete."
                    ) from None
                self.api.say(f"{self.day}: {exc} Starting this listing again.")

    def _page(self, created: str, cursor: str) -> dict:
        try:
            return self.api.message(
                filter=self.filter + created, rows=ROWS, cursor=cursor
            )
        except CrossrefApiError as exc:
            # A lost cursor is refused like a bad request.
            if cursor == "*" or exc.status is None or exc.status >= 429:
                raise
            raise IncompleteFeedError(f"The cursor was lost ({exc}).") from None

    def _short_page_again(
        self, created: str, cursor: str, items: list, still: int
    ) -> list:
        """The works of a short page, with those it brings when asked again.

        ``still`` works of the listing were missing before this page; a page that
        has them all is the last one, and short by right.
        """
        works = {normalize_doi(i.get("DOI") or ""): i for i in items}
        for _ in range(_SHORT_PAGES):
            if not items or len(works) >= min(ROWS, still):
                break
            try:
                again = self._page(created, cursor).get("items")
            except IncompleteFeedError:  # the page is gone; go on with what came
                break
            for item in again if isinstance(again, list) else []:
                works.setdefault(normalize_doi(item.get("DOI") or ""), item)
        return list(works.values())

    def _read_listing(
        self, created: str, first: dict, temporary: Path, kept: set[str]
    ) -> None:
        """Add the listing's works to ``temporary``, except those in ``kept``."""
        announced = self._announced(first)
        message: dict | None = first
        cursor, dois, empty = "*", set(), 0
        with gzip.open(temporary, "ab", compresslevel=6) as out:
            while True:
                if message is None:
                    message = self._page(created, cursor)
                items = message.get("items")
                if not isinstance(items, list):
                    raise IncompleteFeedError("CrossRef answered without a list.")
                before = len(dois)
                if len(items) < ROWS:
                    items = self._short_page_again(
                        created, cursor, items, announced - before
                    )
                for item in items:
                    doi = normalize_doi(item.get("DOI") or "")
                    dois.add(doi)
                    if doi not in kept:
                        kept.add(doi)
                        out.write(_line(item))
                if len(items) < ROWS and len(dois) >= announced:
                    break
                if not items:
                    empty += 1
                    if empty == _EMPTY_PAGES:
                        break
                    cursor = message.get("next-cursor") or cursor
                    message = None
                    continue
                empty = 0
                if len(dois) == before:
                    raise IncompleteFeedError("CrossRef sent the same page twice.")
                cursor = message.get("next-cursor")
                if not cursor:
                    raise IncompleteFeedError("CrossRef sent no cursor to go on with.")
                message = None
        if len(kept) < announced:
            raise IncompleteFeedError(
                f"CrossRef announced {announced:,} works but sent {len(dois):,}"
                f" ({len(kept):,} with the readings before)."
            )

    def fetch(self, target: Path) -> int:
        """Write the whole day to ``target``. Returns the number of lines."""
        parts = list(self.slices(None, None))
        temporary = target.with_name(target.name + ".tmp")
        dois: set[str] = set()
        lines = 0
        with open(temporary, "wb") as out:
            for part in parts:
                # Gzip files one after another are one valid gzip file.
                with open(part, "rb") as source:
                    shutil.copyfileobj(source, out, 1 << 20)
                with gzip.open(part, "rb") as source:
                    for raw in source:
                        lines += 1
                        if len(parts) > 1:
                            dois.add(normalize_doi(json.loads(raw).get("DOI") or ""))
        if len(parts) > 1:
            total = self.total()
            if len(dois) < total:
                temporary.unlink()
                shutil.rmtree(self.partial)
                raise IncompleteFeedError(
                    f"{self.day}: the slices hold {len(dois):,} works, the day has "
                    f"{total:,}. The slices were deleted; run again."
                )
        if not lines:
            # Real days hold a hundred thousand works; an empty one would be merged
            # as complete, and nobody would look at it again.
            temporary.unlink()
            shutil.rmtree(self.partial)
            raise IncompleteFeedError(
                f"{self.day}: CrossRef announced no works at all. Run again."
            )
        _publish(temporary, target)
        shutil.rmtree(self.partial)
        return lines


def _publish(temporary: Path, path: Path) -> None:
    """Give a finished file its name, after its content is on the disk."""
    with open(temporary, "rb") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, path)


@contextmanager
def _only_one(folder: Path) -> Iterator[None]:
    """Two fetches at once would ask CrossRef two things at a time."""
    with open(folder / ".fetch.lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BuildRefusedError(f"Another fetch is writing to {folder}.") from None
        yield


def _days(since: str, until: str | None) -> list[date]:
    today = datetime.now(timezone.utc).date()
    first = parse_day(since, "--since")
    # Yesterday may still be on its way into CrossRef's index.
    last = parse_day(until, "--until") if until else today - 2 * _ONE_DAY
    if last >= today:
        raise BuildRefusedError(
            f"{last} is not over yet (UTC). The last day that can be fetched is "
            f"{today - _ONE_DAY}."
        )
    if until and last < first:
        raise BuildRefusedError(f"--until {last} is before --since {first}.")
    return [first + n * _ONE_DAY for n in range((last - first).days + 1)]


def fetch_days(
    folder: str | Path,
    *,
    since: str,
    until: str | None = None,
    pause: float = 1.0,
    tries: int = 8,
    max_days: int | None = None,
    min_free_gb: float = 10.0,
    slice_max: int = SLICE_MAX,
    split_min: int = SPLIT_MIN,
    dry_run: bool = False,
    progress: Callable[[str], None] | None = None,
    api: CrossrefApi | None = None,
) -> dict[str, Any]:
    """Fetch each missing day from ``since`` to ``until``, both included.

    Args:
        until: Last day (default: the day before yesterday, UTC). Never today.
        pause: Seconds between two requests, which are made one at a time.
        tries: Attempts for one request before the run stops.
        max_days: Stop after this many days.
        min_free_gb: Stop before the disk of ``folder`` has less than this free.
        dry_run: Only list the missing days; asks CrossRef nothing.

    Raises:
        BuildRefusedError: before anything was asked.
        CrossrefApiError, IncompleteFeedError: CrossRef did not deliver. The days
            finished so far are kept; run again for the rest.
    """
    say = progress or (lambda _line: None)
    folder = Path(folder)
    days = _days(since, until)
    missing = [d for d in days if not day_file(folder, d).exists()]
    summary: dict[str, Any] = {
        "folder": str(folder),
        "since": since,
        "until": days[-1].isoformat() if days else None,
        "days": len(days),
        "already_there": len(days) - len(missing),
    }
    if dry_run:
        return {**summary, "missing": [d.isoformat() for d in missing]}

    folder.mkdir(parents=True, exist_ok=True)
    guard = SpaceGuard(None, min_free_gb, str(folder))
    api = api or CrossrefApi(pause=pause, tries=tries, say=say)
    works = 0
    to_do = missing[:max_days]
    with _only_one(folder):
        for day in days:  # left by a run killed right after its last slice
            if day_file(folder, day).exists():
                shutil.rmtree(folder / ".partial" / day.isoformat(), ignore_errors=True)
        for number, day in enumerate(to_do, 1):
            guard.check()
            target = day_file(folder, day)
            lines = _Day(api, day, folder, slice_max, split_min).fetch(target)
            works += lines
            say(f"{day}: {lines:,} works ({number:,} of {len(to_do):,} days)")
    return {
        **summary,
        "fetched": len(to_do),
        "works": works,
        "still_missing": len(missing) - len(to_do),
    }


# EOF
