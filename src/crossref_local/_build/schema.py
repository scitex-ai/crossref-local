#!/usr/bin/env python3
# File: src/crossref_local/_build/schema.py
"""The physical shape of a bulk-loaded corpus.

Readers open the result through ``scitex_dev.store.Store``, which looks for its
own tables, columns and index names, and tries to create whatever is missing.
On 180 million rows that would never finish within its time limit. So the
result has to be complete in the store's eyes, and small on disk:

* The tables are loaded with only the columns that differ from row to row. The
  store's bookkeeping columns are added AFTER the load with one constant
  default each. PostgreSQL keeps such a default in its catalogue and stores no
  bytes for rows that already exist. (``VACUUM FULL`` or a dump and restore
  writes them out; do not run the first on this database.)
* The store asks for an index on ``_hidden``, which no query can profit from
  while nothing is hidden. It is made partial (``WHERE _hidden``), so it exists
  and is empty.
* An edge has no ``_record`` key: it would repeat both DOIs in the row and once
  more in an index. The reading code finds edges by ``citing_doi`` or
  ``cited_doi`` only, and those two get an index each. Writing single edges
  through ``Store.put`` is therefore refused by a bulk-loaded corpus.
"""

from __future__ import annotations

from typing import Any

from scitex_dev.store import FieldKind

from .._core.store import CITATIONS, WORKS

__all__ = [
    "DAYS",
    "EDGE_COLUMNS",
    "META",
    "PARTS",
    "SKIPS",
    "STEPS",
    "WORK_COLUMNS",
    "create_day_table",
    "create_load_tables",
    "edges_table",
    "index_statements",
    "read_meta",
    "store_shape_statements",
    "tables_exist",
    "title_index",
    "title_key",
    "works_table",
    "write_meta",
]

META = "crossref_load_meta"
PARTS = "crossref_load_parts"
SKIPS = "crossref_load_skips"
STEPS = "crossref_load_steps"
DAYS = "crossref_load_days"

#: Load order of the columns: fixed 8-byte ones first (no padding), the short
#: text next, the long text and the JSON last.
WORK_COLUMNS = (
    "year",
    "referenced_by_count",
    "reference_count",
    "_record",
    "doi",
    "issn",
    "work_type",
    "container_title",
    "title",
    "authors",
    "abstract",
    "metadata",
)
EDGE_COLUMNS = ("citing_year", "citing_doi", "cited_doi")

#: The store's bookkeeping columns: the same for every loaded row. An empty
#: ``_field_hlc`` means "no stamp", so any later update of a record wins.
_CONSTANTS = {
    "_owner": (FieldKind.TEXT, "'bulk'"),
    "_origin": (FieldKind.TEXT, "'bulk'"),
    "_seq": (FieldKind.INTEGER, None),
    "_revision": (FieldKind.INTEGER, "1"),
    "_hlc": (FieldKind.TEXT, "'0.0.bulk'"),
    "_hidden": (FieldKind.BOOL, "false"),
    "_field_hlc": (FieldKind.TEXT, "'{}'"),
}

_BOOKKEEPING_DDL = f"""
CREATE TABLE {META} (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE {PARTS} (
    part TEXT PRIMARY KEY,
    bytes BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'done', 'failed')),
    records BIGINT NOT NULL DEFAULT 0,
    loaded BIGINT NOT NULL DEFAULT 0,
    edges BIGINT NOT NULL DEFAULT 0,
    skipped BIGINT NOT NULL DEFAULT 0,
    notes JSONB NOT NULL DEFAULT '{{}}',
    error TEXT,
    finished_at TIMESTAMPTZ
);
CREATE TABLE {SKIPS} (
    part TEXT, line BIGINT, reason TEXT NOT NULL, doi TEXT, detail TEXT
);
CREATE TABLE {STEPS} (
    step TEXT PRIMARY KEY, seconds DOUBLE PRECISION, detail TEXT,
    finished_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
"""


#: One row per merged day file. ``new``, ``updated`` and the edge counts add up
#: over repeated merges of a day, so the totals of the corpus follow from them.
_DAYS_DDL = f"""
CREATE TABLE IF NOT EXISTS {DAYS} (
    day DATE PRIMARY KEY,
    bytes BIGINT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('done', 'failed')),
    records BIGINT NOT NULL DEFAULT 0,
    new_works BIGINT NOT NULL DEFAULT 0,
    updated_works BIGINT NOT NULL DEFAULT 0,
    kept_works BIGINT NOT NULL DEFAULT 0,
    edges_added BIGINT NOT NULL DEFAULT 0,
    edges_removed BIGINT NOT NULL DEFAULT 0,
    skipped BIGINT NOT NULL DEFAULT 0,
    notes JSONB NOT NULL DEFAULT '{{}}',
    error TEXT,
    finished_at TIMESTAMPTZ
)
"""


def _dialect() -> Any:
    from scitex_dev.store._dialect import get_dialect

    return get_dialect("postgres")


def works_table() -> str:
    return _dialect().rows_table(WORKS)


def edges_table() -> str:
    return _dialect().rows_table(CITATIONS)


def tables_exist(conn: Any, names: list[str]) -> bool:
    """Whether every table exists in the schema this session writes to."""
    found = conn.execute(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = ANY(%s)",
        (names,),
    ).fetchone()[0]
    return found == len(names)


def read_meta(conn: Any) -> dict[str, str]:
    return dict(conn.execute(f"SELECT key, value FROM {META}").fetchall())


def write_meta(conn: Any, values: dict[str, Any]) -> None:
    for key, value in values.items():
        conn.execute(
            f"INSERT INTO {META} VALUES (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (key, str(value)),
        )


def create_day_table(conn: Any) -> None:
    """Made by the first merge, not by the load, so older corpora get it too."""
    conn.execute(_DAYS_DDL)


def create_load_tables(conn: Any) -> str:
    """Create the load tables; returns the compression used for long values.

    One transaction, so an interrupted creation leaves an empty database and
    not a half-made one.
    """
    import psycopg

    dialect = _dialect()
    kinds = {name: policy.kind for name, policy in WORKS.fields.items()}
    kinds["_record"] = FieldKind.TEXT
    edge_kinds = {name: policy.kind for name, policy in CITATIONS.fields.items()}
    if set(WORK_COLUMNS) != set(kinds) or set(EDGE_COLUMNS) != set(edge_kinds):
        raise RuntimeError("the store schema changed; update _build/schema.py")

    def table(name: str, columns: tuple, types: dict) -> str:
        body = ", ".join(f"{c} {dialect.column_type(types[c])}" for c in columns)
        # Nothing to vacuum while only COPY writes; the finish step does it once.
        return f"CREATE TABLE {name} ({body}) WITH (autovacuum_enabled = off)"

    compression = "lz4"
    with conn.transaction():
        conn.execute(_BOOKKEEPING_DDL)
        conn.execute(table(works_table(), WORK_COLUMNS, kinds))
        conn.execute(table(edges_table(), EDGE_COLUMNS, edge_kinds))
        try:
            with conn.transaction():
                for column in ("authors", "abstract", "metadata"):
                    conn.execute(
                        f"ALTER TABLE {works_table()} ALTER COLUMN {column} "
                        "SET COMPRESSION lz4"
                    )
        except psycopg.errors.FeatureNotSupported:
            compression = "pglz"  # a server built without lz4
        write_meta(conn, {"compression": compression})
    return compression


def store_shape_statements() -> list[str]:
    """DDL that turns the load tables into the store's tables. Instant."""
    from scitex_dev.store._dialect import SYSTEM_COLUMNS

    dialect = _dialect()
    if set(SYSTEM_COLUMNS) != set(_CONSTANTS) | {"_record"}:
        raise RuntimeError(
            "scitex-dev changed the store's bookkeeping columns; update "
            "_CONSTANTS in _build/schema.py"
        )
    statements = [f"ALTER TABLE {edges_table()} ADD COLUMN _record TEXT"]
    for table in (works_table(), edges_table()):
        for column, (kind, default) in _CONSTANTS.items():
            rule = "" if default is None else f" NOT NULL DEFAULT {default}"
            statements.append(
                f"ALTER TABLE {table} ADD COLUMN {column} "
                f"{dialect.column_type(kind)}{rule}"
            )
    # The store's other tables (operation log, cursors, identity) stay empty.
    for schema in (WORKS, CITATIONS):
        rows = dialect.quote(dialect.rows_table(schema))
        statements.extend(
            s
            for s in dialect.create_sql(schema)
            if s.startswith("CREATE TABLE") and f"EXISTS {rows} (" not in s
        )
    return statements


def index_statements() -> list[tuple[str, str]]:
    """``(index, DDL)`` for every index, in build order."""
    dialect = _dialect()
    works, edges = works_table(), edges_table()
    # get by DOI; also the key later updates conflict on
    wanted = [
        (
            f"{works}_pkey",
            f"ALTER TABLE {works} ADD CONSTRAINT {works}_pkey PRIMARY KEY (_record)",
        )
    ]
    # get_citing and the citation count, then get_cited
    for column in ("cited_doi", "citing_doi"):
        name = f"{edges}_{column}_idx"
        wanted.append((name, f"CREATE INDEX {name} ON {edges} ({column})"))
    # search and count; the longest build, so it comes last
    text = [(name, ddl) for name, _, ddl in dialect.text_index_specs(WORKS)]
    # Whatever else this version of the store insists on.
    done = {name for name, _ in wanted}
    for schema in (WORKS, CITATIONS):
        for name, table, column in dialect.index_specs(schema):
            if name not in done:
                only = " WHERE _hidden" if column == "_hidden" else ""
                wanted.append(
                    (name, f'CREATE INDEX "{name}" ON {table} ("{column}"){only}')
                )
    return wanted + text


def title_key(column: str, collation: str) -> str:
    """SQL for a title without case and punctuation, to compare titles by.

    The collation is named because the rule for what a letter is depends on it.
    Under ``C``, the default of many containers, a Japanese or Russian title has
    no letters at all, and all of them would get the same key.
    """
    return (
        # btrim: a title that ends in a question mark would keep a space there.
        f"btrim(lower(regexp_replace({column} COLLATE \"{collation}\", "
        "'[^[:alnum:]]+', ' ', 'g')))"
    )


def title_index(conn: Any) -> tuple[str, str] | None:
    """``(collation, DDL)`` of the index for exact titles, or None.

    It holds 8 bytes per title instead of the title: some titles are longer than
    an index entry may be. A lookup therefore has to compare ``title_key`` too.
    """
    row = conn.execute(
        "SELECT collname FROM pg_collation "
        "WHERE collname IN ('pg_c_utf8', 'C.utf8', 'C.UTF-8') "
        "ORDER BY collname <> 'pg_c_utf8', collname LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    works = works_table()
    return row[0], (
        f"CREATE INDEX {works}_title_key_idx ON {works} "
        f"(hashtextextended({title_key('title', row[0])}, 0)) WHERE title <> ''"
    )


# EOF
