"""A private PostgreSQL server for one test module, and helpers to fill it.

Import ``server`` and ``new_database`` to use them as fixtures. Never connects to
the store ``SCITEX_STORE_DSN`` names.
"""

import contextlib
import itertools
import os

import pytest

from crossref_local._build import build_corpus
from crossref_local._build.target import connect

CUTOFF = "2026-03-01"
WORKS = "crossref_works_rows"
EDGES = "crossref_citations_rows"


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

    def create(locale="C.UTF-8"):
        name = f"corpus_{next(_numbers)}"
        with contextlib.closing(connect(server)) as conn:
            conn.execute(
                f"CREATE DATABASE {name} TEMPLATE template0 ENCODING 'UTF8' "
                f"LOCALE_PROVIDER libc LOCALE '{locale}'"
            )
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
