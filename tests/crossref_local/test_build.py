#!/usr/bin/env python3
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
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent))

from _public_data_file import write_folder, write_part  # noqa: E402

from crossref_local._build import (  # noqa: E402
    BuildRefusedError,
    OutOfSpaceError,
    build_corpus,
    corpus_status,
    finish_corpus,
)
from crossref_local._build.space import SpaceGuard  # noqa: E402
from crossref_local._build.target import check_dsn, connect  # noqa: E402
from crossref_local._core.normalize import TEXT_MAX_BYTES  # noqa: E402
from crossref_local.cli import cli  # noqa: E402

CUTOFF = "2026-03-01"
WORKS = "crossref_works_rows"
EDGES = "crossref_citations_rows"


# ---------------------------------------------------------------------------
# A private server, one database per corpus
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def server():
    """The DSN of a private server; skips where PostgreSQL is not installed."""
    testing = pytest.importorskip("scitex_dev.store.testing")
    with contextlib.ExitStack() as stack:
        try:
            dsn = stack.enter_context(testing.ephemeral_cluster_dsn())
        except Exception as exc:  # noqa: BLE001 - a probe, not the subject
            pytest.skip(f"no private PostgreSQL server: {exc!r}")
        yield f"{dsn}&port=5432"


_numbers = itertools.count()


@pytest.fixture(scope="module")
def new_database(server):
    """A function that creates an empty database and returns its DSN."""

    def create():
        name = f"corpus_{next(_numbers)}"
        with contextlib.closing(connect(server)) as conn:
            conn.execute(f"CREATE DATABASE {name} TEMPLATE template0")
        return server.replace("/postgres?", f"/{name}?")

    yield create


def query(dsn, sql, *args):
    with contextlib.closing(connect(dsn)) as conn:
        return conn.execute(sql, args).fetchall()


def execute(dsn, *statements):
    with contextlib.closing(connect(dsn)) as conn:
        for statement in statements:
            conn.execute(statement)


def build(folder, dsn, **options):
    options = {"cutoff": CUTOFF, "min_free_gb": 0, "memory": "64MB", **options}
    return build_corpus(folder, dsn, **options)


def work(doi, title="A Title", stamp=1, **fields):
    return {
        "DOI": doi,
        "title": [title],
        "type": "journal-article",
        "indexed": {"timestamp": stamp},
        **fields,
    }


def contents(dsn):
    """Everything loaded, in an order that does not depend on the load."""
    return (
        query(dsn, f"SELECT _record, md5(w::text) FROM {WORKS} w ORDER BY _record"),
        query(
            dsn,
            f"SELECT citing_doi, cited_doi, citing_year, count(*) FROM {EDGES} "
            "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3",
        ),
    )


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


def test_a_refusal_does_not_show_the_password():
    # Arrange
    dsn = "postgresql://me:hunter2@db:55432/corpus"
    message = "not refused: hunter2"
    # Act
    try:
        check_dsn(dsn)
    except BuildRefusedError as refusal:
        message = str(refusal)
    # Assert
    assert "hunter2" not in message


def test_a_database_with_other_tables_is_refused(new_database, tmp_path):
    # Arrange
    dsn = new_database()
    execute(dsn, "CREATE TABLE somebody (id int)")
    write_part(tmp_path / "0.jsonl.gz", [work("10.1/a")])
    # Act
    # Assert
    with pytest.raises(BuildRefusedError, match="somebody"):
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
        lambda: query(
            dsn,
            "SELECT count(*) FROM pg_stat_activity WHERE datname = "
            "current_database() AND application_name LIKE '%% worker'",
        )
        == [(0,)]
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
@contextlib.contextmanager
def serving(dsn):
    """Point the package at ``dsn``, the way a server is pointed at it."""
    from crossref_local._core.store import close_stores

    before = os.environ.get("SCITEX_STORE_DSN")
    close_stores()
    os.environ["SCITEX_STORE_DSN"] = dsn
    try:
        yield
    finally:
        close_stores()
        if before is None:
            del os.environ["SCITEX_STORE_DSN"]
        else:
            os.environ["SCITEX_STORE_DSN"] = before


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
        dsn, f"SELECT cited_doi FROM {EDGES} GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1"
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


@pytest.fixture
def updated(new_database, tmp_path):
    """A bulk corpus after ``update-db`` changed one work and added another."""
    from crossref_local._core import ingest

    dsn = new_database()
    write_part(tmp_path / "0.jsonl.gz", [work("10.1/a", "Before"), work("10.1/b")])
    build(tmp_path, dsn)
    asked = []

    def fetch(since, cursor, rows, mailto):
        asked.append(since)
        return {"items": [work("10.1/a", "After"), work("10.1/c", "New")]}

    with serving(dsn):
        ingest.differential_update(fetch_page=fetch)
    return dsn, asked


def test_updates_continue_from_the_cutoff(updated):
    # Arrange
    _, asked = updated
    # Act
    # Assert
    assert asked == [CUTOFF]


def test_updates_replace_bulk_records_and_add_new_ones(updated):
    # Arrange
    dsn, _ = updated
    # Act
    rows = query(dsn, f"SELECT doi, title FROM {WORKS} ORDER BY doi")
    # Assert
    assert rows == [("10.1/a", "After"), ("10.1/b", "A Title"), ("10.1/c", "New")]


# EOF
