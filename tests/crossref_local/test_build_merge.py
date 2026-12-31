#!/usr/bin/env python3
# ruff: noqa: F811 - fixtures are imported and then named as arguments
"""``crossref-local db merge``: day files into a bulk-loaded corpus.

Real files and a real, private PostgreSQL; generated or hand-written records.
"""

import contextlib
import json
import signal
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))

from _private_corpus import (  # noqa: E402, F401
    CUTOFF,
    EDGES,
    WORKS,
    build,
    execute,
    new_database,
    query,
    server,
    serving,
    work,
)
from _public_data_file import Generator, write_part  # noqa: E402

from crossref_local._build import (  # noqa: E402
    BuildRefusedError,
    OutOfSpaceError,
    corpus_status,
    merge_days,
    plan_merge,
)
from crossref_local.cli import cli  # noqa: E402


def cites(*dois):
    return {"reference": [{"DOI": doi} for doi in dois]}


def day(n):
    return (date.fromisoformat(CUTOFF) + timedelta(days=n)).isoformat()


def write_day(folder, n, records):
    return write_part(folder / f"{day(n)}.jsonl.gz", records)


def merge(folder, dsn, **options):
    return merge_days(folder, dsn, **{"min_free_gb": 0, "memory": "64MB", **options})


def titles(dsn):
    return dict(query(dsn, f"SELECT doi, title FROM {WORKS}"))


def pairs(dsn):
    return query(dsn, f"SELECT citing_doi, cited_doi FROM {EDGES} ORDER BY 1, 2")


def sync_date(dsn):
    from crossref_local._core.ingest import get_last_sync_date

    with serving(dsn):
        return get_last_sync_date()


BASE = [
    work("10.1/old", "Old", 10, **cites("10.1/x", "10.1/y")),
    work("10.1/same", "Same", 10, **cites("10.1/x")),
    work("10.1/newer", "Newer than the file", 50, **cites("10.1/x")),
    work("10.1/untouched", "Untouched", 10, **cites("10.1/y")),
    {"DOI": "10.1/no-time", "title": ["No time"]},
]


@pytest.fixture
def base(new_database, tmp_path):
    """A small corpus of hand-written works; ``(dsn, folder for day files)``."""
    parts, days = tmp_path / "parts", tmp_path / "days"
    dsn = new_database()
    write_part(parts / "0.jsonl.gz", BASE)
    days.mkdir()
    build(parts, dsn)
    yield dsn, days


@pytest.fixture
def merged(base):
    """The corpus after two day files; ``(dsn, folder, summary)``."""
    dsn, folder = base
    write_day(
        folder,
        0,
        [
            work("10.1/OLD", "Middle", 20, **cites("10.1/x", "10.1/w")),
            work("10.1/old", "New", 30, **cites("10.1/x", "10.1/z")),
            work("10.1/same", "Same time, other text", 10, **cites("10.1/q")),
            work("10.1/newer", "Older", 40, **cites("10.1/q")),
            work("10.1/no-time", "Has a time", 1),
            "{broken",
        ],
    )
    write_day(folder, 1, [work("10.1/added", "Added", 60, **cites("10.1/old"))])
    yield dsn, folder, merge(folder, dsn)


def test_only_newer_copies_are_written(merged):
    # Arrange
    dsn, _, _ = merged
    # Act
    # Assert
    assert titles(dsn) == {
        "10.1/old": "New",
        "10.1/same": "Same",
        "10.1/newer": "Newer than the file",
        "10.1/untouched": "Untouched",
        "10.1/no-time": "Has a time",
        "10.1/added": "Added",
    }


def test_citations_are_replaced_for_exactly_the_written_works(merged):
    # Arrange
    dsn, _, _ = merged
    # Act
    # Assert
    assert pairs(dsn) == [
        ("10.1/added", "10.1/old"),
        ("10.1/newer", "10.1/x"),
        ("10.1/old", "10.1/x"),
        ("10.1/old", "10.1/z"),
        ("10.1/same", "10.1/x"),
        ("10.1/untouched", "10.1/y"),
    ]


def test_a_merge_without_a_gap_moves_the_date(merged):
    # Arrange
    dsn, _, summary = merged
    # Act
    # Assert
    assert (summary["state"], sync_date(dsn)) == ("current", day(1))


def test_the_coverage_tells_the_last_merged_day(merged):
    # Arrange
    from crossref_local._core.stats import read_coverage

    dsn, _, _ = merged
    # Act
    with serving(dsn):
        coverage = read_coverage()
    # Assert
    assert (coverage["cutoff"], coverage["merged_until"], coverage["works"]) == (
        CUTOFF,
        day(1),
        6,
    )


def test_the_running_totals_equal_the_stored_rows(merged):
    # Arrange
    dsn, _, _ = merged
    # Act
    status = corpus_status(dsn)
    # Assert
    assert (status["works"], status["citations"]) == (len(titles(dsn)), len(pairs(dsn)))


def test_what_happened_to_each_record_is_counted(merged):
    # Arrange
    _, _, summary = merged
    # Act
    counts = summary["merged_so_far"]
    # Assert
    assert {
        k: counts[k] for k in ("new_works", "updated_works", "kept_works", "skipped")
    } == {"new_works": 1, "updated_works": 2, "kept_works": 2, "skipped": 1}


def test_merging_again_writes_nothing(merged):
    # Arrange
    dsn, folder, _ = merged
    before = query(dsn, f"SELECT _record, xmin::text, _revision FROM {WORKS}")
    # Act
    merge(folder, dsn)
    # Assert
    assert query(dsn, f"SELECT _record, xmin::text, _revision FROM {WORKS}") == before


def test_a_merge_leaves_no_operation_log(merged):
    # Arrange
    dsn, _, _ = merged
    # Act
    rows = query(dsn, "SELECT count(*) FROM crossref_works_oplog")
    # Assert
    assert rows == [(0,)]


def test_the_revision_rises_only_for_updated_works(merged):
    # Arrange
    dsn, _, _ = merged
    # Act
    rows = query(dsn, f"SELECT doi FROM {WORKS} WHERE _revision = 2 ORDER BY 1")
    # Assert
    assert rows == [("10.1/no-time",), ("10.1/old",)]


def test_a_writer_that_read_before_the_merge_is_refused(base):
    # Arrange
    from scitex_dev.store import StoreError

    from crossref_local._core.ingest import work_values
    from crossref_local._core.store import works_store

    dsn, folder = base
    write_day(folder, 0, [work("10.1/old", "New", 30)])
    with serving(dsn):
        seen = works_store().revision({"doi": "10.1/old"})
    merge(folder, dsn)
    with serving(dsn):
        store = works_store()
        # Act
        # Assert
        with pytest.raises(StoreError):
            store.put(work_values(work("10.1/old", "Mine")), expected_revision=seen)


def test_a_store_put_before_and_after_a_merge(base):
    # Arrange — written through the store, then merged over, then written again.
    from crossref_local._core.ingest import upsert_work
    from crossref_local._core.store import works_store

    dsn, folder = base
    write_day(folder, 0, [work("10.1/old", "Merged", 30)])
    seen = []
    # Act
    with serving(dsn):
        upsert_work(works_store(), work("10.1/old", "First put", 20))
    merge(folder, dsn)
    with serving(dsn):
        store = works_store()
        seen.append(store.get({"doi": "10.1/old"}).values["title"])
        upsert_work(store, work("10.1/old", "Second put", 40))
        seen.append(store.get({"doi": "10.1/old"}).values["title"])
    # Assert
    assert seen == ["Merged", "Second put"]


def test_the_citation_count_follows_the_pairs(merged):
    # Arrange
    from crossref_local._core.citations import get_citation_count

    dsn, _, _ = merged
    # Act
    with serving(dsn):
        count = get_citation_count("10.1/old")
    # Assert
    assert count == 1


def test_a_merged_work_is_found_by_its_new_text_only(merged):
    # Arrange
    from crossref_local import search

    dsn, _, _ = merged
    # Act
    with serving(dsn):
        found = [[w.doi for w in search(q).works] for q in ("Added", "Old")]
    # Assert
    assert found == [["10.1/added"], []]


# ---------------------------------------------------------------------------
# Gaps and damage
# ---------------------------------------------------------------------------
@pytest.fixture
def with_gap(base):
    """Days 0, 1 and 3 are there, day 2 is not; the outcome of the command."""
    dsn, folder = base
    for n in (0, 1, 3):
        write_day(folder, n, [work(f"10.2/{n}")])
    args = ["db", "merge", str(folder), "--dsn", dsn, "--min-free-gb", "0", "--yes"]
    yield dsn, folder, CliRunner().invoke(cli, args)


def test_a_gap_does_not_move_the_date(with_gap):
    # Arrange
    dsn, _, _ = with_gap
    # Act
    # Assert
    assert sync_date(dsn) == CUTOFF


def test_a_gap_is_named_and_ends_with_status_1(with_gap):
    # Arrange
    _, _, result = with_gap
    # Act
    missing = json.loads(result.stdout)["missing_days"]
    # Assert
    assert (result.exit_code, missing) == (1, [day(2)])


def test_filling_the_gap_moves_the_date_to_the_last_day(with_gap):
    # Arrange — an empty file: a day on which nothing changed.
    dsn, folder, _ = with_gap
    write_day(folder, 2, [])
    # Act
    merge(folder, dsn)
    # Assert
    assert sync_date(dsn) == day(3)


def test_files_that_do_not_reach_back_to_the_date_are_a_gap(base):
    # Arrange
    dsn, folder = base
    write_day(folder, 1, [work("10.2/a")])
    # Act
    summary = merge(folder, dsn)
    # Assert
    assert (summary["state"], summary["missing_days"]) == ("gap", [CUTOFF])


@pytest.fixture
def with_damage(base):
    """Day 1 of 0 to 2 is cut off."""
    dsn, folder = base
    for n in range(3):
        write_day(folder, n, [work(f"10.2/{n}.{k}") for k in range(50)])
    path = folder / f"{day(1)}.jsonl.gz"
    path.write_bytes(path.read_bytes()[:-30])
    yield dsn, folder, merge(folder, dsn)


def test_a_damaged_day_is_kept_as_failed(with_damage):
    # Arrange
    dsn, _, _ = with_damage
    # Act
    failed = [d["day"] for d in corpus_status(dsn)["updates"]["failed_days"]]
    # Assert
    assert failed == [day(1)]


def test_nothing_of_a_damaged_day_is_stored(with_damage):
    # Arrange
    dsn, _, _ = with_damage
    # Act
    # Assert
    assert len(titles(dsn)) == len(BASE) + 100


def test_a_damaged_day_does_not_move_the_date(with_damage):
    # Arrange
    dsn, _, summary = with_damage
    # Act
    # Assert
    assert (summary["state"], sync_date(dsn)) == ("failed", CUTOFF)


def test_a_replaced_day_completes_the_merge(with_damage):
    # Arrange
    dsn, folder, _ = with_damage
    write_day(folder, 1, [work("10.2/1.0")])
    # Act
    merge(folder, dsn)
    # Assert
    assert sync_date(dsn) == day(2)


# ---------------------------------------------------------------------------
# Refused, stopped, continued
# ---------------------------------------------------------------------------
def test_a_database_without_a_corpus_is_refused(new_database, tmp_path):
    # Arrange
    write_day(tmp_path, 0, [work("10.1/a")])
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="no bulk-loaded corpus"):
        merge(tmp_path, new_database())


def test_the_shared_store_is_refused(tmp_path):
    # Arrange
    write_day(tmp_path, 0, [work("10.1/a")])
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="shared store"):
        merge(tmp_path, "postgresql://db:55432/scitex")


def test_too_little_free_space_stops_the_merge(base):
    # Arrange
    dsn, folder = base
    write_day(folder, 0, [work("10.2/a")])
    # Act
    # Assert
    with pytest.raises(OutOfSpaceError):
        merge(folder, dsn, min_free_gb=10**9)


def test_a_plan_lists_files_and_gaps(base):
    # Arrange
    dsn, folder = base
    write_day(folder, 0, [work("10.2/a")])
    write_day(folder, 2, [work("10.2/b")])
    # Act
    plan = plan_merge(folder, dsn)
    # Assert
    assert (plan["to_merge"], plan["missing_days"]) == ([day(0), day(2)], [day(1)])


def test_a_merge_in_slices_moves_the_date_at_the_end(base):
    # Arrange
    dsn, folder = base
    for n in range(3):
        write_day(folder, n, [work(f"10.2/{n}")])
    # Act
    dates = [merge(folder, dsn, max_files=2)["last_sync_date"] for _ in range(2)]
    # Assert
    assert dates == [CUTOFF, day(2)]


_WORKS = 6_000


def _later(generator, numbers):
    """Works CrossRef touched after the parts were written."""
    for number in numbers:
        item = generator.work(number)
        item["indexed"]["timestamp"] += 10**9
        yield item


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    """Parts of ``_WORKS`` works, and two days that change half of them."""
    root = tmp_path_factory.mktemp("generated")
    old, new = Generator(1, _WORKS), Generator(2, _WORKS)
    write_part(root / "parts" / "0.jsonl.gz", map(old.work, range(_WORKS)))
    for n in range(2):
        write_day(root / "days", n, _later(new, range(n, _WORKS + 500, 4)))
    return root


def _everything(dsn):
    return (
        query(
            dsn,
            f"SELECT _record, _revision, md5(metadata::text), title, authors, abstract "
            f"FROM {WORKS} ORDER BY 1",
        ),
        query(dsn, f"SELECT citing_doi, cited_doi, citing_year FROM {EDGES} ORDER BY 1, 2"),
    )


def test_a_merge_killed_in_the_middle_ends_like_one_in_one_go(
    new_database, generated
):
    # Arrange
    killed, whole = new_database(), new_database()
    for dsn in (killed, whole):
        build(generated / "parts", dsn)
    command = [
        *(sys.executable, "-m", "crossref_local", "db", "merge"),
        *(str(generated / "days"), "--dsn", killed, "--min-free-gb", "0", "--yes"),
    ]
    process = subprocess.Popen(command, stderr=subprocess.DEVNULL)
    active = (
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
        "AND query LIKE '%%WITH changed AS%%' AND pid <> pg_backend_pid()"
    )
    end = time.monotonic() + 60
    while query(killed, active) == [(0,)] and time.monotonic() < end:
        time.sleep(0.01)
    process.send_signal(signal.SIGKILL)
    was_running = process.wait() == -signal.SIGKILL
    # Act
    for dsn in (killed, whole):
        for _ in range(30):  # the server needs a moment to drop the lock
            with contextlib.suppress(BuildRefusedError):
                merge(generated / "days", dsn)
                break
            time.sleep(1)
    # Assert
    assert (was_running, _everything(killed)) == (True, _everything(whole))


def test_a_merge_gives_what_a_fresh_load_of_the_result_gives(
    new_database, generated, tmp_path
):
    # Arrange
    dsn, fresh = new_database(), new_database()
    build(generated / "parts", dsn)
    merge(generated / "days", dsn)
    for path in [*(generated / "parts").iterdir(), *(generated / "days").iterdir()]:
        (tmp_path / path.name).symlink_to(path)
    # Act — the loader keeps the newest copy of every DOI, too.
    build(tmp_path, fresh)
    execute(dsn, f"UPDATE {WORKS} SET _revision = 1")
    # Assert
    assert _everything(dsn) == _everything(fresh)


# EOF
