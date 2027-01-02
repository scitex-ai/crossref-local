#!/usr/bin/env python3
# ruff: noqa: F811 - fixtures are imported and then named as arguments
"""``crossref-local db build``: real files into a real, private PostgreSQL.

Every test uses a database of its own on a server started for this module (a
UNIX socket in a temporary directory), never the store ``SCITEX_STORE_DSN``
names. The records are generated or hand-written, not real CrossRef data.
"""

import contextlib
import gzip
import itertools
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))

from _private_corpus import (  # noqa: E402, F401
    CUTOFF,
    EDGES,
    WORKS,
    build,
    contents,
    execute,
    new_database,
    query,
    server,
    serving,
    work,
)
from _public_data_file import write_folder, write_part  # noqa: E402

from crossref_local._build import (  # noqa: E402
    BuildRefusedError,
    OutOfSpaceError,
    corpus_status,
    finish_corpus,
)
from crossref_local._build.space import SpaceGuard  # noqa: E402
from crossref_local._build.target import check_dsn, connect  # noqa: E402
from crossref_local._core.normalize import TEXT_MAX_BYTES  # noqa: E402
from crossref_local.cli import cli  # noqa: E402

# ---------------------------------------------------------------------------
# Refused before anything is written
# ---------------------------------------------------------------------------
REFUSED_DSNS = {
    "none": None,
    "no host": "postgresql:///corpus?port=5433",
    "no port": "postgresql://db/corpus",
    "no database": "postgresql://db:5433",
    "store port": "postgresql://db:55432/corpus",
    "not a url": "host=db port=5433 dbname=corpus",
}


@pytest.mark.parametrize("name", REFUSED_DSNS)
def test_an_unsafe_target_is_refused(name):
    # Arrange
    dsn = REFUSED_DSNS[name]
    # Act
    # Assert
    with pytest.raises(BuildRefusedError):
        check_dsn(dsn)


@pytest.fixture
def store_dsn():
    """Set SCITEX_STORE_DSN for one test, then put it back."""
    before = os.environ.get("SCITEX_STORE_DSN")
    os.environ["SCITEX_STORE_DSN"] = "postgresql://db:5999/scitex"
    yield "postgresql://db:5999/another"
    if before is None:
        del os.environ["SCITEX_STORE_DSN"]
    else:
        os.environ["SCITEX_STORE_DSN"] = before


def test_the_server_of_the_shared_store_is_refused_on_any_port(store_dsn):
    # Arrange
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="shared store"):
        check_dsn(store_dsn)


@pytest.mark.parametrize(
    "connection",
    [
        "postgresql://example:{}@catalog-db.example.invalid:55432/corpus",
        "postgresql://catalog-db.example.invalid:55432/corpus?password={}",
    ],
)
def test_shared_store_refusal_hides_connection_details(connection):
    # Arrange
    dsn = connection.format("synthetic-marker")
    # Act
    refusal = _refusal(check_dsn, dsn)
    # Assert
    assert not any(
        value in str(refusal)
        for value in ("catalog-db.example.invalid", "synthetic-marker", "postgresql://")
    )


def _refusal(action, dsn, **options):
    with pytest.raises(BuildRefusedError) as refusal:
        action(dsn, **options)
    return refusal.value


def test_a_refusal_does_not_show_the_password():
    # Arrange
    marker = "synthetic-marker"
    dsn = f"postgresql://example:{marker}@db:55432/corpus"
    # Act
    refusal = _refusal(check_dsn, dsn)
    # Assert
    assert marker not in str(refusal)


@pytest.fixture
def invalid_shared_connection():
    before = os.environ.get("SCITEX_STORE_DSN")
    marker = "synthetic-marker"
    os.environ["SCITEX_STORE_DSN"] = f"postgressql://example:{marker}@db"
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("SCITEX_STORE_DSN", None)
        else:
            os.environ["SCITEX_STORE_DSN"] = before


def test_invalid_shared_connection_has_no_raw_exception(invalid_shared_connection):
    # Arrange
    dsn = "postgresql://db:5433/corpus"
    # Act
    refusal = _refusal(check_dsn, dsn)
    # Assert
    assert (str(refusal), refusal.__cause__, refusal.__context__) == (
        "SCITEX_STORE_DSN cannot be read.",
        None,
        None,
    )


def test_invalid_target_connection_has_no_raw_exception():
    # Arrange
    marker = "synthetic-marker"
    dsn = f"postgresql://db:5433/corpus?password={marker}&unknown=1"
    # Act
    refusal = _refusal(check_dsn, dsn, allow_store_server=True)
    # Assert
    assert (str(refusal), refusal.__cause__, refusal.__context__) == (
        "The target DSN cannot be read.",
        None,
        None,
    )


def test_connection_failure_has_no_raw_exception(tmp_path):
    # Arrange
    marker = "synthetic-marker"
    dsn = f"host={tmp_path} port=5433 dbname=corpus password={marker}"
    # Act
    refusal = _refusal(connect, dsn)
    # Assert
    assert (marker in str(refusal), refusal.__cause__, refusal.__context__) == (
        False,
        None,
        None,
    )


def test_a_database_with_other_tables_is_refused(new_database, tmp_path):
    # Arrange
    dsn = new_database()
    execute(dsn, "CREATE TABLE somebody (id int)")
    write_part(tmp_path / "0.jsonl.gz", [work("10.1/a")])
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="somebody"):
        build(tmp_path, dsn)


def test_a_database_that_takes_dashes_for_letters_is_refused(new_database, tmp_path):
    # Arrange
    dsn = new_database(locale="C")
    write_part(tmp_path / "0.jsonl.gz", [work("10.1/a")])
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="C.UTF-8 instead of C"):
        build(tmp_path, dsn)


def test_a_second_loader_is_refused_while_one_runs(new_database, tmp_path):
    # Arrange
    dsn = new_database()
    write_part(tmp_path / "0.jsonl.gz", [work("10.1/a")])
    from crossref_local._build.target import open_target

    # Act
    # Assert
    with contextlib.closing(open_target(dsn)):
        with pytest.raises(BuildRefusedError, match="Another load"):
            build(tmp_path, dsn)


def test_a_lock_that_is_let_go_soon_is_waited_for(new_database, tmp_path):
    # Arrange
    dsn = new_database()
    write_part(tmp_path / "0.jsonl.gz", [work("10.1/a")])
    from crossref_local._build.target import open_target

    first = open_target(dsn)
    letting_go = threading.Timer(1, first.close)
    letting_go.start()
    # Act
    build(tmp_path, dsn)
    letting_go.join()
    # Assert
    assert query(dsn, f"SELECT count(*) FROM {WORKS}") == [(1,)]


def test_a_wrong_number_of_parts_is_refused(new_database, tmp_path):
    # Arrange
    write_part(tmp_path / "0.jsonl.gz", [work("10.1/a")])
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="expected 2"):
        build(tmp_path, new_database(), expect_parts=2)


@pytest.mark.parametrize(
    "args",
    [
        ["--dsn", "postgresql://db:1/x", "--min-free-gb", "1"],  # no --yes
        ["--dsn", "postgresql://db:1/x", "--yes"],  # no --min-free-gb
        ["--min-free-gb", "1", "--yes"],  # no --dsn
    ],
)
def test_the_command_refuses_with_status_2(tmp_path, args):
    # Arrange
    write_part(tmp_path / "0.jsonl.gz", [work("10.1/a")])
    # Act
    result = CliRunner().invoke(
        cli, ["db", "build", str(tmp_path), "--cutoff", CUTOFF, *args]
    )
    # Assert
    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# Difficult records
# ---------------------------------------------------------------------------
def _distinct_words(size):
    """Text of ``size`` bytes that costs the text index as much as possible."""
    words = (f"{n:x}-{n * 7:x}q" for n in itertools.count(1))
    out, length = [], 0
    while length < size:
        out.append(next(words))
        length += len(out[-1]) + 1
    return " ".join(out)


_LONG = _distinct_words(max(TEXT_MAX_BYTES.values()) * 2)


@pytest.fixture(scope="module")
def difficult(new_database, tmp_path_factory):
    """One corpus with every kind of difficult record; ``(dsn, summary)``."""
    folder = tmp_path_factory.mktemp("difficult")
    write_part(
        folder / "0.jsonl.gz",
        [
            work("10.1/good", title="Plain record"),
            work("10.1/ÄRZTE-日本", title="Non-ASCII"),
            work("10.1/nul", title="nul \x00 inside"),
            work("10.1/surrogate"),
            '{"DOI": "10.1/half", "title": ["half \\ud83d pair"]}',
            {"DOI": "10.1/no-title", "title": []},
            {"DOI": "10.1/nulls", "title": None, "author": None, "reference": None},
            work("10.1/odd-date", published={"date-parts": [[None]]}),
            work("10.1/odd-count", **{"is-referenced-by-count": "many"}),
            work(
                "10.1/long",
                title=_LONG,
                abstract=_LONG,
                author=[{"family": _LONG}],
                **{"container-title": [_LONG]},
            ),
            work("10.1/twice", "Older", 1, reference=[{"DOI": "10.1/old"}]),
            {"title": ["no DOI"]},
            work("10.1/" + "x" * 3000),
            "{not json",
            '{"DOI": "10.1/nan", "score": NaN}',
            '["a", "list"]',
            b'{"DOI": "10.1/latin", "title": ["caf\xe9"]}',
            '{"DOI": "10.1/huge", "is": 1' + "0" * 200_000 + "}",
            "",
        ],
    )
    write_part(
        folder / "1.jsonl.gz",
        [
            work("10.1/TWICE", "Newer", 2, reference=[{"DOI": "10.1/new"}]),
            work("10.1/cites", reference=[{"DOI": "10.1/GOOD"}, {"DOI": "10.1/good"}]),
        ],
    )
    dsn = new_database()
    return dsn, build(folder, dsn)


def test_difficult_records_do_not_stop_the_load(difficult):
    # Arrange
    _, summary = difficult
    # Act
    # Assert
    assert summary["state"] == "complete"


def test_every_skipped_record_is_counted_with_its_reason(difficult):
    # Arrange
    _, summary = difficult
    # Act
    # Assert — the number of 200,001 digits is valid JSON that Python refuses.
    assert summary["skipped"] == {
        "bad_json": 3,
        "doi_too_long": 1,
        "duplicate_doi": 1,
        "no_doi": 1,
        "not_a_record": 1,
        "not_utf8": 1,
    }


def test_stored_and_skipped_add_up_to_the_records_read(difficult):
    # Arrange
    _, summary = difficult
    # Act
    total = summary["works"] + sum(summary["skipped"].values())
    # Assert
    assert total == summary["records_read"]


def test_changed_values_are_counted(difficult):
    # Arrange
    _, summary = difficult
    # Act
    notes = summary["changed_or_missing_values"]
    # Assert
    assert {
        name: notes.get(name)
        for name in ("nul_removed", "broken_character_replaced", "missing_title")
    } == {"nul_removed": 1, "broken_character_replaced": 1, "missing_title": 2}


def test_a_skipped_record_can_be_found_again(difficult):
    # Arrange
    dsn, _ = difficult
    # Act
    rows = query(
        dsn, "SELECT part, line FROM crossref_load_skips WHERE reason = 'no_doi'"
    )
    # Assert
    assert rows == [("0.jsonl.gz", 12)]


def test_the_newer_copy_of_a_duplicated_doi_stays(difficult):
    # Arrange
    dsn, _ = difficult
    # Act
    rows = query(dsn, f"SELECT title FROM {WORKS} WHERE doi = '10.1/twice'")
    # Assert
    assert rows == [("Newer",)]


def test_a_duplicated_doi_keeps_the_citations_of_its_newer_copy(difficult):
    # Arrange
    dsn, _ = difficult
    # Act
    rows = query(dsn, f"SELECT cited_doi FROM {EDGES} WHERE citing_doi = '10.1/twice'")
    # Assert
    assert rows == [("10.1/new",)]


def test_the_same_reference_twice_is_one_citation(difficult):
    # Arrange
    dsn, _ = difficult
    # Act
    rows = query(dsn, f"SELECT cited_doi FROM {EDGES} WHERE citing_doi = '10.1/cites'")
    # Assert
    assert rows == [("10.1/good",)]


def test_a_very_long_title_is_whole_in_the_metadata(difficult):
    # Arrange
    dsn, _ = difficult
    # Act
    rows = query(
        dsn, f"SELECT metadata -> 'title' ->> 0 FROM {WORKS} WHERE doi = '10.1/long'"
    )
    # Assert
    assert rows == [(_LONG,)]


# ---------------------------------------------------------------------------
# Damaged parts
# ---------------------------------------------------------------------------
def _damage(folder):
    """Four damaged parts and a good one."""
    whole = write_part(folder / "0.jsonl.gz", [work(f"10.1/{n}") for n in range(99)])
    data = whole.read_bytes()
    (folder / "1.jsonl.gz").write_bytes(data[: len(data) // 2])
    (folder / "2.jsonl.gz").write_bytes(b"")
    (folder / "3.jsonl.gz").write_bytes(b"<html>404</html>")
    # Valid compression around a text that was cut off before.
    lines = "\n".join(json.dumps(work(f"10.3/{n}")) for n in range(99))
    (folder / "4.jsonl.gz").write_bytes(gzip.compress(lines.encode()[:-20]))
    middle = bytearray(data)
    middle[len(data) // 2] ^= 0xFF
    (folder / "5.jsonl.gz").write_bytes(bytes(middle))


@pytest.fixture(scope="module")
def damaged(new_database, tmp_path_factory):
    folder = tmp_path_factory.mktemp("damaged")
    _damage(folder)
    dsn = new_database()
    result = CliRunner().invoke(
        cli,
        [
            *("db", "build", str(folder), "--cutoff", CUTOFF, "--dsn", dsn),
            *("--min-free-gb", "0", "--yes"),
        ],
    )
    return folder, dsn, result


def test_a_damaged_part_ends_the_command_with_status_1(damaged):
    # Arrange
    _, _, result = damaged
    # Act
    # Assert
    assert result.exit_code == 1


def test_every_damaged_part_is_recorded_as_failed(damaged):
    # Arrange
    _, dsn, _ = damaged
    # Act
    failed = [p["part"][0] for p in corpus_status(dsn)["failed_parts"]]
    # Assert
    assert failed == ["1", "2", "3", "4", "5"]


def test_nothing_of_a_damaged_part_is_stored(damaged):
    # Arrange
    _, dsn, _ = damaged
    # Act
    rows = query(dsn, f"SELECT count(*) FROM {WORKS}")
    # Assert
    assert rows == [(99,)]


def test_a_corpus_with_a_damaged_part_cannot_be_indexed(damaged):
    # Arrange
    _, dsn, _ = damaged
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="damaged"):
        finish_corpus(dsn, min_free_gb=0)


def test_replacing_the_damaged_parts_completes_the_corpus(
    new_database, tmp_path_factory
):
    # Arrange
    folder, dsn = tmp_path_factory.mktemp("repaired"), new_database()
    _damage(folder)
    build(folder, dsn)
    for n in range(1, 6):
        write_part(folder / f"{n}.jsonl.gz", [work(f"10.{n + 1}/a")])
    # Act
    summary = build(folder, dsn)
    # Assert
    assert (summary["state"], summary["works"]) == ("complete", 104)


# ---------------------------------------------------------------------------
# Interrupted, continued, repeated
# ---------------------------------------------------------------------------
_PARTS, _PER_PART = 6, 700


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    folder = tmp_path_factory.mktemp("generated")
    write_folder(folder, _PARTS, per_part=_PER_PART)
    return folder


@pytest.fixture(scope="module")
def corpus(new_database, generated):
    """A corpus loaded in one go."""
    dsn = new_database()
    build(generated, dsn)
    return dsn


def _wait(condition, seconds=60):
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            raise AssertionError("waited too long")
        time.sleep(0.02)


@pytest.fixture(scope="module")
def killed(new_database, generated):
    """A load killed with SIGKILL after its first part; the state right after."""
    dsn = new_database()
    command = [
        *(sys.executable, "-m", "crossref_local", "db", "build", str(generated)),
        *("--cutoff", CUTOFF, "--dsn", dsn, "--min-free-gb", "0", "--yes"),
    ]
    process = subprocess.Popen(command, stderr=subprocess.DEVNULL)

    def first_part_done():
        assert process.poll() is None, "the load ended before it could be killed"
        with contextlib.suppress(Exception):
            return corpus_status(dsn)["parts"]["done"] >= 1

    _wait(first_part_done)
    process.send_signal(signal.SIGKILL)
    process.wait()
    _wait(
        lambda: (
            query(
                dsn,
                "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                "current_database() AND application_name LIKE '%% worker'",
            )
            == [(0,)]
        )
    )
    return dsn, corpus_status(dsn), query(dsn, f"SELECT count(*) FROM {WORKS}")


def test_the_kill_came_in_the_middle_of_the_load(killed):
    # Arrange
    _, status, _ = killed
    # Act
    # Assert
    assert status["parts"]["pending"] > 0


def test_after_a_kill_only_whole_parts_are_visible(killed):
    # Arrange
    _, status, rows = killed
    # Act
    # Assert
    assert rows == [(status["parts"]["done"] * _PER_PART,)]


def test_a_rerun_after_a_kill_gives_the_same_corpus_as_one_go(
    killed, corpus, generated
):
    # Arrange
    dsn, _, _ = killed
    # Act
    build(generated, dsn)
    # Assert
    assert contents(dsn) == contents(corpus)


def test_running_a_finished_load_again_changes_nothing(new_database, generated):
    # Arrange
    dsn = new_database()
    build(generated, dsn)
    before = contents(dsn)
    # Act
    build(generated, dsn)
    # Assert
    assert contents(dsn) == before


def test_a_load_in_slices_ends_complete(new_database, generated):
    # Arrange
    dsn = new_database()
    # Act
    states = [build(generated, dsn, max_parts=3)["state"] for _ in range(2)]
    # Assert
    assert states == ["partial", "complete"]


def test_index_steps_already_done_are_not_repeated(new_database, generated):
    # Arrange
    dsn = new_database()
    build(generated, dsn, index=False)
    lines = []
    finish_corpus(dsn, min_free_gb=0)
    # Act — as after a kill between the last index and the end.
    execute(
        dsn,
        "DELETE FROM crossref_load_meta WHERE key = 'load_completed'",
        "DELETE FROM crossref_load_steps WHERE step IN ('analyze', 'coverage')",
    )
    finish_corpus(dsn, min_free_gb=0, progress=lines.append)
    # Assert
    assert [line.split(": ")[1] for line in lines] == ["analyze", "coverage"]


def test_continuing_with_another_cutoff_is_refused(new_database, generated):
    # Arrange
    dsn = new_database()
    build(generated, dsn, max_parts=1)
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="cutoff"):
        build(generated, dsn, cutoff="2025-03-01")


def test_a_loaded_part_that_changed_is_refused(new_database, generated, tmp_path):
    # Arrange
    folder, dsn = tmp_path / "copy", new_database()
    shutil.copytree(generated, folder)
    build(folder, dsn, max_parts=1)
    write_part(folder / "0.jsonl.gz", [work("10.1/other")])
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="changed"):
        build(folder, dsn)


def test_parts_added_after_completion_are_refused(new_database, tmp_path):
    # Arrange
    dsn = new_database()
    write_part(tmp_path / "0.jsonl.gz", [work("10.1/a")])
    build(tmp_path, dsn)
    write_part(tmp_path / "1.jsonl.gz", [work("10.1/b")])
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="complete"):
        build(tmp_path, dsn)


# ---------------------------------------------------------------------------
# Free space
# ---------------------------------------------------------------------------
def test_too_little_free_space_stops_the_load(new_database, generated):
    # Arrange — a limit no disk meets.
    # Act
    # Assert
    with pytest.raises(OutOfSpaceError):
        build(generated, new_database(), min_free_gb=10**9)


def test_a_long_statement_is_cancelled_when_space_runs_out(new_database):
    # Arrange
    with contextlib.closing(connect(new_database())) as conn:
        guard = SpaceGuard(conn, min_free_gb=0)
        # Act — the limit is raised instead of the disk filled.
        # Assert
        with pytest.raises(OutOfSpaceError):
            with guard.watch(conn, every=0.1):
                guard.limit = 10**18
                conn.execute("SELECT pg_sleep(60)")


# ---------------------------------------------------------------------------
# The reading API on the result
# ---------------------------------------------------------------------------
def _items(folder):
    for path in sorted(Path(folder).glob("*.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            yield from map(json.loads, handle)


@pytest.fixture(scope="module")
def ordinary(new_database, generated):
    """The same records written one by one through the store, as updates are."""
    from scitex_dev.store import ANY_REVISION

    from crossref_local._core import ingest, stats
    from crossref_local._core.normalize import reference_dois
    from crossref_local._core.store import citations_store, works_store

    dsn = new_database()
    with serving(dsn):
        works, edges = works_store(), citations_store()
        with works.batch():
            items = list(_items(generated))
            for item in items:
                ingest.upsert_work(works, item)
        with edges.batch():
            for item in items:
                values = ingest.work_values(item)
                for cited in reference_dois(item):
                    edge = {
                        "citing_doi": values["doi"],
                        "cited_doi": cited,
                        "citing_year": values["year"],
                    }
                    edges.put(edge, expected_revision=ANY_REVISION)
        stats.refresh_stats()
    return dsn


def _most_cited(dsn):
    return query(
        dsn,
        f"SELECT cited_doi FROM {EDGES} GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1",
    )[0][0]


def _answers(dsn, name, doi, words):
    """One call of the public reading API, as plain data."""
    import crossref_local
    from crossref_local._core import citations

    with serving(dsn):
        if name == "search":
            found = crossref_local.search(words, limit=20)
            return found.total, [w.to_dict() for w in found.works]
        if name == "count":
            return crossref_local.count(words)
        if name == "get":
            return crossref_local.get(doi).to_dict()
        if name == "info":
            info = crossref_local.info()
            return {k: info[k] for k in ("works", "fts_indexed", "citations")}
        return getattr(citations, name)(doi)


@pytest.mark.parametrize(
    "name",
    ["search", "count", "get", "info", "get_citing", "get_cited", "get_citation_count"],
)
def test_the_reading_api_answers_as_on_an_ordinary_store(corpus, ordinary, name):
    # Arrange
    doi = _most_cited(corpus)
    title = query(corpus, f"SELECT title FROM {WORKS} WHERE title IS NOT NULL LIMIT 1")
    words = title[0][0].split()[0]
    # Act
    bulk = _answers(corpus, name, doi, words)
    # Assert
    assert bulk and bulk == _answers(ordinary, name, doi, words)


def test_readers_need_no_right_to_write(corpus):
    # Arrange — a read-only session fails on any DDL a store might attempt.
    dsn = f"{corpus}&options=-c%20default_transaction_read_only%3Don"
    # Act
    found = _answers(dsn, "get", _most_cited(corpus), "")
    # Assert
    assert found["doi"] == _most_cited(corpus)


@pytest.mark.parametrize("column", ["citing_doi", "cited_doi"])
def test_citations_are_looked_up_through_an_index(corpus, column):
    # Arrange
    sql = f"EXPLAIN SELECT * FROM {EDGES} WHERE {column} = '10.1/x' AND NOT _hidden"
    # Act
    plan = "\n".join(row[0] for row in query(corpus, sql))
    # Assert
    assert f"{EDGES}_{column}_idx" in plan


def test_an_exact_title_is_looked_up_through_an_index(corpus):
    # Arrange
    from crossref_local._build import schema

    collation = query(
        corpus, f"SELECT value FROM {schema.META} WHERE key = 'title_collation'"
    )[0][0]
    key, wanted = (schema.title_key(x, collation) for x in ("title", "'A title'"))
    sql = (
        f"EXPLAIN SELECT doi FROM {WORKS} WHERE title <> '' AND {key} = {wanted} "
        f"AND hashtextextended({key}, 0) = hashtextextended({wanted}, 0)"
    )
    # Act
    plan = "\n".join(row[0] for row in query(corpus, sql))
    # Assert
    assert f"{WORKS}_title_key_idx" in plan


@pytest.mark.parametrize(
    "title, key",
    [
        ("遠隔操作の品質：測定", "遠隔操作の品質 測定"),
        ("Über–Größe, naïve β-test", "über größe naïve β test"),
        ("Квантовая теория", "квантовая теория"),
        ("«Why now?»", "why now"),
    ],
)
def test_the_title_key_keeps_letters_of_every_script(corpus, title, key):
    # Arrange
    from crossref_local._build import schema

    collation = query(
        corpus, f"SELECT value FROM {schema.META} WHERE key = 'title_collation'"
    )[0][0]
    # Act
    made = query(corpus, f"SELECT {schema.title_key(repr(title), collation)}")
    # Assert
    assert made == [(key,)]


def test_an_exact_title_is_found_in_a_bulk_corpus(corpus):
    # Arrange
    from crossref_local._core.titles import find_by_title

    doi, title = query(
        corpus, f"SELECT doi, title FROM {WORKS} WHERE title <> '' ORDER BY doi"
    )[0]
    # Act
    with serving(corpus):
        works = find_by_title(f"{title.upper()}?")
    # Assert
    assert doi in [work.doi for work in works]


def test_a_bulk_corpus_answers_titles_from_its_index(corpus):
    # Arrange
    from crossref_local._core.titles import _dois_from_index

    # Act
    with serving(corpus):
        dois = _dois_from_index("a title that no generated work has", 10)
    # Assert — None would mean that the index was not used.
    assert dois == []


@pytest.fixture(scope="module")
def titled(new_database, tmp_path_factory):
    """Six works that all match "protein data bank"; two have it as title."""
    folder = tmp_path_factory.mktemp("titled")
    titles = {
        "10.1/a": "A protein data bank for teaching",
        "10.1/b": "Growth of the protein data bank",
        "10.1/c": "Protein Data Bank",
        "10.1/d": "Protein data bank formats",
        "10.1/e": "Protein data bank?",
        "10.1/f": "The next protein data bank",
    }
    write_part(folder / "0.jsonl.gz", [work(d, title=t) for d, t in titles.items()])
    dsn = new_database()
    build(folder, dsn)
    return dsn


def _found(dsn, **options):
    from crossref_local._core.fts import search

    with serving(dsn):
        results = search("protein data bank", **options)
    return "".join(w.doi[-1] for w in results.works), results.total


def test_works_with_exactly_the_searched_title_come_first(titled):
    # Arrange
    # Act
    found = _found(titled)
    # Assert
    assert found == ("ceabdf", 6)


@pytest.mark.parametrize(
    "offset, page", [(0, "c"), (1, "e"), (2, "a"), (5, "f"), (6, "")]
)
def test_pages_of_one_show_every_work_once(titled, offset, page):
    # Arrange
    # Act
    found = _found(titled, limit=1, offset=offset)
    # Assert
    assert found == (page, 6)


def test_a_page_can_hold_exact_titles_and_others(titled):
    # Arrange
    # Act
    found = _found(titled, limit=3, offset=1)
    # Assert
    assert found == ("eab", 6)


def test_an_exact_title_outside_the_years_is_not_listed(titled):
    # Arrange
    # Act
    found = _found(titled, year_to=1500)
    # Assert
    assert found == ("", 0)


def test_the_coverage_is_readable_by_a_server(corpus):
    # Arrange
    from crossref_local._core.stats import read_coverage

    # Act
    with serving(corpus):
        coverage = read_coverage()
    # Assert
    assert {
        key: coverage[key] for key in ("cutoff", "last_sync_date", "parts", "records")
    } == {
        "cutoff": CUTOFF,
        "last_sync_date": CUTOFF,
        "parts": _PARTS,
        "records": _PARTS * _PER_PART,
    }


def test_info_says_up_to_which_date_a_bulk_corpus_is_complete(corpus):
    # Arrange
    from crossref_local._core.stats import read_recency

    # Act
    with serving(corpus):
        recency = read_recency()
    # Assert
    assert recency == {"last_sync_date": CUTOFF, "complete_up_to": CUTOFF}


def test_update_db_refuses_a_bulk_corpus(corpus):
    # Arrange — it writes no citation pairs, and would move the date past them.
    from crossref_local._core import ingest

    # Act
    # Assert
    with serving(corpus), pytest.raises(ingest.NotForThisStoreError, match="db merge"):
        ingest.differential_update(since=CUTOFF, fetch_page=lambda *_: {"items": []})


def test_a_store_put_replaces_a_bulk_record(new_database, tmp_path):
    # Arrange
    from crossref_local._core import ingest
    from crossref_local._core.store import works_store

    dsn = new_database()
    write_part(tmp_path / "0.jsonl.gz", [work("10.1/a", "Before"), work("10.1/b")])
    build(tmp_path, dsn)
    # Act
    with serving(dsn):
        ingest.upsert_work(works_store(), work("10.1/a", "After"))
    # Assert
    rows = query(dsn, f"SELECT doi, title FROM {WORKS} ORDER BY doi")
    assert rows == [("10.1/a", "After"), ("10.1/b", "A Title")]


# EOF
