---
description: |
  [TOPIC] Bulk load
  [DETAILS] `crossref-local db build` — a new corpus from CrossRef's yearly public data file, in a PostgreSQL database of its own; restart, damaged parts, sizes.
tags: [crossref-local-bulk-load, crossref-local]
---

# crossref-local — Bulk load

Build a **new** corpus from CrossRef's yearly public data file (a folder of
`*.jsonl.gz` parts) in a PostgreSQL 16+ database of its own.

```bash
crossref-local db build /data/crossref-2026 --cutoff 2026-03-01 \
    --dsn postgresql://loader@db-host:5433/crossref_2026 --dry-run
crossref-local db build /data/crossref-2026 --cutoff 2026-03-01 \
    --dsn postgresql://loader@db-host:5433/crossref_2026 \
    --min-free-gb 800 --yes
crossref-local db status --dsn postgresql://loader@db-host:5433/crossref_2026
```

| Option | Description |
|--------|-------------|
| `--dsn` | Target, naming host, port and database. No default; the shared store's server is refused |
| `--cutoff YYYY-MM-DD` | Date the file is complete up to; `update-db` continues from it |
| `--min-free-gb N` | Stop before free disk space falls below this (required) |
| `--expect-parts N` | Refuse unless the folder holds exactly this many parts |
| `-j N`, `--pause S` | Load politely (default: 2 processes, no pause) |
| `--max-parts N`, `--no-index` | Work in slices; `db build-index` builds the indexes later |

Run the same command again after any interruption: finished parts are skipped
and no record is loaded twice. A damaged part is recorded as failed, and the
corpus stays without a sync date until every part is in. `db status` lists the
parts, every skipped record by reason, and the bytes of each table and index.

Exit codes: `0` done as asked, `1` stopped or damaged parts (run again), `2`
refused before anything was written.
