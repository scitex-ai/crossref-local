"""Works by their exact title, compared without case and punctuation.

A bulk-loaded corpus has an index for this (:mod:`crossref_local._build`), and
only its matching rows are read. Any other corpus is searched for the words of
the title first, and those hits are compared.
"""

from __future__ import annotations

import re as _re
from typing import TYPE_CHECKING, List

from .models import Work
from .store import private_store_open, target_for, works_store

if TYPE_CHECKING:  # pragma: no cover - typing only
    from scitex_dev.store import Store

__all__ = ["find_by_title"]

#: Give up rather than keep a server busy: through the index it is milliseconds.
_TIMEOUT = "10s"

#: How many text hits are compared where the title index is missing.
_CANDIDATES = 1000


def _key(title: str) -> str:
    """``title`` in lower case, with one space for each run of other signs."""
    return " ".join(_re.sub(r"[\W_]+", " ", title).lower().split())


def _dois_from_index(title: str, limit: int) -> "List[str] | None":
    """DOIs of the works with this title; ``None`` where there is no index."""
    import contextlib

    import psycopg

    from .._build.schema import read_meta, tables_exist, title_key, works_table
    from .._build.schema import META

    connection = private_store_open(
        psycopg.connect, target_for("works").dsn, autocommit=True
    )
    with contextlib.closing(connection) as conn, conn.transaction():
        # LOCAL: the server may be behind a pool that shares its sessions.
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(f"SET LOCAL statement_timeout = '{_TIMEOUT}'")
        if not tables_exist(conn, [META]):
            return None
        collation = read_meta(conn).get("title_collation")
        works = works_table()
        # An index still being built, or one whose build failed, is not valid.
        ready = conn.execute(
            "SELECT 1 FROM pg_index WHERE indisvalid "
            "AND indexrelid = to_regclass(%s)",
            (f"{works}_title_key_idx",),
        ).fetchone()
        if not collation or ready is None:
            return None
        stored = title_key("title", collation)
        wanted = title_key("%(title)s::text", collation)
        rows = conn.execute(
            f"SELECT doi FROM {works} WHERE title <> '' AND NOT _hidden "
            f"AND hashtextextended({stored}, 0) = hashtextextended({wanted}, 0) "
            f"AND {stored} = {wanted} ORDER BY doi LIMIT %(limit)s",
            {"title": title, "limit": limit},
        ).fetchall()
    return [row[0] for row in rows]


def find_by_title(
    title: str, limit: int = 10, store: "Store | None" = None
) -> List[Work]:
    """Works whose whole title is ``title``, ordered by DOI."""
    key = _key(title)
    if not key:
        return []
    store = store if store is not None else works_store()
    dois = _dois_from_index(title, limit)
    if dois is not None:
        rows = [store.get({"doi": doi}) for doi in dois]
    else:
        from .fts import _query_for

        hits = store.search(_query_for(f'"{key}"', limit=_CANDIDATES))
        rows = [r for r in hits if _key(r.values.get("title") or "") == key]
    return [
        Work.from_metadata(str(row.values["doi"]), row.values.get("metadata") or {})
        for row in rows[:limit]
        if row is not None
    ]


# EOF
