---
description: |
  [TOPIC] Bulk load
  [DETAILS] `crossref-local db build` — a new corpus from CrossRef's yearly public data file; `db fetch` and `db merge` — its monthly updates.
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
| `--cutoff YYYY-MM-DD` | Date the file is complete up to; `db merge` continues from it |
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

## Keep it current: `db fetch`, then `db merge`

```bash
crossref-local db fetch /data/crossref-days --since 2026-03-01
crossref-local db merge /data/crossref-days --min-free-gb 800 --yes \
    --dsn postgresql://loader@db-host:5433/crossref_2026
```

`db fetch` writes one file per day (`YYYY-MM-DD.jsonl.gz`), asking CrossRef for
one thing at a time. A day gets its file only when as many works arrived as were
announced; run the command again for the missing days. It ends with the day
before yesterday (UTC) unless `--until` says otherwise, and never takes today.
`--since` is the cut-off date the first time, later the last sync date.

`db merge` writes the works that are newer than the stored copy (by
`indexed.timestamp`) and replaces the citation pairs of exactly those works. Each
file is one transaction; files already merged are skipped. `last_sync_date` moves
only when no day is missing between it and the last file. With a gap or a damaged
file the command says so, exits with `1`, and leaves the date.

**Space.** A replaced work keeps its old copy on disk until the vacuum at the end
of the run, so one run needs about 5.4 kB for every changed work (measured on
300,000 generated records; WAL comes on top). For a long catch-up use
`--max-files 10` and repeat: each run frees its old copies for the next one. The
space is reused, not given back to the disk.

**What stays old.** The files hold the works whose *update date* is that day. A
work that was only cited again does not get a new update date, so its stored
`referenced_by_count` (`citation_count` of a work) stays as old as the yearly
file, or as the work's own last update. `get_citation_count()` counts the stored
citation pairs, and is current up to the last sync date.

**What other writers see.** A merge writes no operation log, so nothing that
follows the log (replicas, change feeds) sees it. The revision of an updated
record goes up by one; a later `Store.put` wins over the merged values.
