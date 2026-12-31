#!/usr/bin/env python3
"""``crossref-local db fetch`` against a CrossRef-like server on localhost."""

import gzip
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))

from _crossref_server import EMPTY, CrossrefServer  # noqa: E402

from crossref_local._build import BuildRefusedError, fetch  # noqa: E402
from crossref_local._core.crossref_api import (  # noqa: E402
    CONTACT_ENV,
    CrossrefApi,
    CrossrefApiError,
)
from crossref_local._core.ingest import IncompleteFeedError  # noqa: E402
from crossref_local.cli import cli  # noqa: E402

DAYS = ["2026-03-01", "2026-03-02", "2026-03-03"]


def works(per_day=2_300, days=DAYS):
    """Works updated on each day, created on dates spread from 1990 to 2025."""
    return [
        (
            day,
            f"{1990 + n % 36}-{1 + n % 12:02d}-{1 + n % 28:02d}",
            {"DOI": f"10.1/{day}.{n}", "title": [f"Work {n} é"]},
        )
        for day in days
        for n in range(per_day)
    ]


def run(server, folder, **options):
    api = CrossrefApi(
        url=server.url, pause=0, tries=options.pop("tries", 3), first_wait=0.01
    )
    options = {"since": DAYS[0], "until": DAYS[-1], "min_free_gb": 0, **options}
    return fetch.fetch_days(folder, api=api, **options)


def dois(path):
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return sorted(json.loads(line)["DOI"] for line in handle)


def expected(server, day):
    return sorted(item["DOI"] for updated, _, item in server.works if updated == day)


def names(folder):
    return sorted(p.name for p in folder.glob("*.gz"))


def test_each_day_gets_a_file_with_its_works(tmp_path):
    # Arrange
    with CrossrefServer(works()) as server:
        # Act
        run(server, tmp_path)
    # Assert
    assert [dois(tmp_path / f"{d}.jsonl.gz") for d in DAYS] == [
        expected(server, d) for d in DAYS
    ]


def test_requests_are_made_one_at_a_time(tmp_path):
    # Arrange
    with CrossrefServer(works()) as server:
        # Act
        run(server, tmp_path)
    # Assert
    assert server.most_at_once == 1


def test_a_rerun_asks_only_for_the_missing_day(tmp_path):
    # Arrange
    with CrossrefServer(works(5)) as server:
        run(server, tmp_path)
        (tmp_path / "2026-03-02.jsonl.gz").unlink()
        server.requests.clear()
        # Act
        run(server, tmp_path)
    # Assert
    assert {r["filter"] for r in server.requests} == {
        "from-update-date:2026-03-02,until-update-date:2026-03-02"
    }


def test_a_large_day_is_read_in_slices_and_is_whole(tmp_path):
    # Arrange
    with CrossrefServer(works(3_000, DAYS[:1])) as server:
        # Act
        run(server, tmp_path, until=DAYS[0], slice_max=500)
    # Assert
    assert dois(tmp_path / "2026-03-01.jsonl.gz") == expected(server, DAYS[0])


def test_slices_already_read_are_not_asked_for_again(tmp_path):
    # Arrange — stopped by errors in the middle of the slices.
    down = {n: (503, {}, b"") for n in range(30, 33)}
    with CrossrefServer(works(3_000, DAYS[:1]), down) as server:
        try:
            run(server, tmp_path, until=DAYS[0], slice_max=500)
        except CrossrefApiError:
            pass
        kept = {p.name for p in (tmp_path / ".partial" / DAYS[0]).glob("*.gz")}
        server.requests.clear()
        server.faults.clear()
        # Act
        run(server, tmp_path, until=DAYS[0], slice_max=500)
    # Assert
    again = {
        name
        for name in kept
        for r in server.requests
        if "cursor" in r and f"until-created-date:{name[:-9].split('_')[1]}" in r["filter"]
    }
    assert (len(kept) > 0, again) == (True, set())


def _drop_an_item(message):
    message["items"] = message["items"][:-1]


def _without(number):
    """A fault that loses one work of the first day."""
    lost = f"10.1/{DAYS[0]}.{number}"

    def lose(message):
        message["items"] = [i for i in message["items"] if i["DOI"] != lost]

    return lose


def _drop_the_cursor(message):
    message["next-cursor"] = None


def _drop_the_items(message):
    del message["items"]


#: One bad answer to the second page of a day, after which the server is well.
PASSING_FAULTS = {
    "too many requests": (429, {"Retry-After": "0"}, b"slow down"),
    "server error": (502, {}, b"<html>Bad gateway</html>"),
    "a page instead of JSON": (200, {}, b"<html>please wait</html>"),
    "lost cursor": (400, {}, b'{"status": "failed"}'),
    "item missing": _drop_an_item,
    "cursor missing": _drop_the_cursor,
    "list missing": _drop_the_items,
}


@pytest.mark.parametrize("name", PASSING_FAULTS)
def test_one_bad_answer_does_not_spoil_a_day(tmp_path, name):
    # Arrange — request 1 counts, 2 is the first page, 3 the second.
    with CrossrefServer(works(2_300, DAYS[:1]), {3: PASSING_FAULTS[name]}) as server:
        # Act
        run(server, tmp_path, until=DAYS[0])
    # Assert
    assert dois(tmp_path / "2026-03-01.jsonl.gz") == expected(server, DAYS[0])


@pytest.mark.parametrize("name", PASSING_FAULTS)
def test_a_lasting_fault_leaves_no_file_for_the_day(tmp_path, name):
    # Arrange
    faults = dict.fromkeys(range(3, 99), PASSING_FAULTS[name])
    with CrossrefServer(works(2_300, DAYS[:1]), faults) as server:
        # Act
        try:
            run(server, tmp_path, until=DAYS[0])
        except (CrossrefApiError, IncompleteFeedError):
            pass
    # Assert
    assert names(tmp_path) == []


def test_an_empty_page_before_the_end_is_asked_for_again(tmp_path):
    # Arrange — request 3 is the second page.
    with CrossrefServer(works(2_300, DAYS[:1]), {3: EMPTY}) as server:
        # Act
        run(server, tmp_path, until=DAYS[0])
        starts = [r for r in server.requests if r.get("cursor") == "*"]
    # Assert
    assert (len(starts), dois(tmp_path / "2026-03-01.jsonl.gz")) == (
        1,
        expected(server, DAYS[0]),
    )


def test_a_short_page_before_the_end_is_asked_for_again(tmp_path):
    # Arrange — request 3 is the second page.
    with CrossrefServer(works(2_300, DAYS[:1]), {3: _drop_an_item}) as server:
        # Act
        run(server, tmp_path, until=DAYS[0])
        starts = [r for r in server.requests if r.get("cursor") == "*"]
    # Assert
    assert (len(starts), dois(tmp_path / "2026-03-01.jsonl.gz")) == (
        1,
        expected(server, DAYS[0]),
    )


def test_a_short_page_that_is_gone_when_asked_again_does_not_stop_the_day(tmp_path):
    # Arrange
    faults = {3: _drop_an_item, 4: PASSING_FAULTS["lost cursor"]}
    with CrossrefServer(works(2_300, DAYS[:1]), faults) as server:
        # Act
        run(server, tmp_path, until=DAYS[0])
    # Assert
    assert dois(tmp_path / "2026-03-01.jsonl.gz") == expected(server, DAYS[0])


def test_a_last_page_is_not_asked_for_again(tmp_path):
    # Arrange
    with CrossrefServer(works(2_300, DAYS[:1])) as server:
        # Act
        run(server, tmp_path, until=DAYS[0])
    # Assert — the count and three pages.
    assert len(server.requests) == 4


def test_a_listing_that_keeps_breaking_is_cut_in_halves(tmp_path):
    # Arrange — the whole day breaks on its second page, three times.
    faults = dict.fromkeys(range(2, 5), PASSING_FAULTS["cursor missing"])
    with CrossrefServer(works(2_300, DAYS[:1]), faults) as server:
        # Act
        run(server, tmp_path, until=DAYS[0], split_min=100)
        cut = any("until-created-date" in r["filter"] for r in server.requests)
    # Assert
    assert (cut, dois(tmp_path / "2026-03-01.jsonl.gz")) == (
        True,
        expected(server, DAYS[0]),
    )


def test_two_readings_that_lose_different_works_make_a_whole_day(tmp_path):
    # Arrange — requests 2-11 are the first reading: 1,000 works, 999 (three
    # times), 300 (three times) and three empty pages; 12 starts the second.
    faults = dict.fromkeys(range(3, 9), _without("1500"))
    faults |= dict.fromkeys(range(12, 22), _without("1600"))
    with CrossrefServer(works(2_300, DAYS[:1]), faults) as server:
        # Act
        run(server, tmp_path, until=DAYS[0])
        starts = [r for r in server.requests if r.get("cursor") == "*"]
    # Assert
    assert (len(starts), dois(tmp_path / "2026-03-01.jsonl.gz")) == (
        2,
        expected(server, DAYS[0]),
    )


def test_works_that_left_the_day_do_not_hide_a_missing_one(tmp_path):
    # Arrange — both of the first readings (requests 2-11 and 12-21) lose the
    # same work, and another work moves to a later day in between (request 9,
    # after the last page).
    faults = dict.fromkeys(range(2, 22), _without("1500"))
    faults[9] = lambda _: server.works.pop(7)
    with CrossrefServer(works(2_300, DAYS[:1]), faults) as server:
        # Act
        run(server, tmp_path, until=DAYS[0])
    # Assert
    assert dois(tmp_path / "2026-03-01.jsonl.gz") == expected(server, DAYS[0])


def test_the_number_of_tries_is_bounded(tmp_path):
    # Arrange
    faults = dict.fromkeys(range(1, 99), (503, {}, b""))
    with CrossrefServer(works(5), faults) as server:
        # Act
        try:
            run(server, tmp_path, tries=4)
        except CrossrefApiError:
            pass
    # Assert
    assert len(server.requests) == 4


def test_retry_after_is_honoured(tmp_path):
    # Arrange
    with CrossrefServer(works(5), {1: (429, {"Retry-After": "1"}, b"")}) as server:
        start = time.monotonic()
        # Act
        run(server, tmp_path)
    # Assert
    assert time.monotonic() - start >= 1


def test_a_very_long_retry_after_stops_the_run(tmp_path):
    # Arrange
    with CrossrefServer(works(5), {1: (429, {"Retry-After": "86400"}, b"")}) as server:
        # Act
        # Assert
        with pytest.raises(CrossrefApiError, match="86,400"):
            run(server, tmp_path)


def test_the_pause_lies_between_requests(tmp_path):
    # Arrange — two requests for each of three days: five pauses.
    with CrossrefServer(works(5)) as server:
        api = CrossrefApi(url=server.url, pause=0.1)
        start = time.monotonic()
        # Act
        fetch.fetch_days(
            tmp_path, since=DAYS[0], until=DAYS[-1], api=api, min_free_gb=0
        )
    # Assert
    assert time.monotonic() - start >= 0.5


def test_a_day_announced_without_works_is_refused(tmp_path):
    # Arrange
    with CrossrefServer([]) as server:
        # Act
        # Assert
        with pytest.raises(IncompleteFeedError, match="no works at all"):
            run(server, tmp_path)


def test_a_day_announced_without_works_leaves_no_file(tmp_path):
    # Arrange
    with CrossrefServer([]) as server:
        # Act
        try:
            run(server, tmp_path)
        except IncompleteFeedError:
            pass
    # Assert
    assert names(tmp_path) == []


def test_no_contact_address_is_sent_by_default(tmp_path):
    # Arrange
    before = os.environ.pop(CONTACT_ENV, None)
    with CrossrefServer(works(5)) as server:
        # Act
        run(server, tmp_path)
    if before is not None:
        os.environ[CONTACT_ENV] = before
    # Assert
    assert (set(server.agents), any("mailto" in r for r in server.requests)) == (
        {"crossref-local"},
        False,
    )


def test_a_contact_address_from_the_environment_is_sent(tmp_path):
    # Arrange
    before = os.environ.get(CONTACT_ENV)
    os.environ[CONTACT_ENV] = "library@example.org"
    try:
        with CrossrefServer(works(5)) as server:
            # Act
            run(server, tmp_path)
    finally:
        del os.environ[CONTACT_ENV]
        if before is not None:
            os.environ[CONTACT_ENV] = before
    # Assert
    assert {r.get("mailto") for r in server.requests} == {"library@example.org"}


def _today():
    return datetime.now(timezone.utc).date()


def test_today_is_refused(tmp_path):
    # Arrange
    today = _today().isoformat()
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="not over"):
        fetch.fetch_days(tmp_path, since=today, until=today)


def test_the_default_end_is_the_day_before_yesterday(tmp_path):
    # Arrange
    since = (_today() - timedelta(days=4)).isoformat()
    # Act
    plan = fetch.fetch_days(tmp_path, since=since, dry_run=True)
    # Assert
    assert plan["until"] in {
        (_today() - timedelta(days=n)).isoformat() for n in (2, 3)
    }


def test_the_command_lists_missing_days(tmp_path):
    # Arrange
    args = ["db", "fetch", str(tmp_path), "--since", DAYS[0], "--until", DAYS[-1]]
    # Act
    result = CliRunner().invoke(cli, [*args, "--dry-run"])
    # Assert
    assert json.loads(result.stdout)["missing"] == DAYS


# EOF
