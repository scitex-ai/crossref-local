---
description: |
  [TOPIC] Cli
  [DETAILS] Entry point: `crossref-local` (installs from `crossref_local.cli:main`)
tags: [crossref-local-cli, crossref-local]
package: crossref-local
skill: cli
---


# Command-Line Interface

Entry point: `crossref-local` (installs from `crossref_local.cli:main`)

## Global Options

```
crossref-local [--http] [--api-url URL] [--help-recursive] COMMAND
```

| Option | Description |
|--------|-------------|
| `--http` | Force HTTP mode (connect to relay server) |
| `--api-url URL` | API URL; also via `CROSSREF_LOCAL_API_URL` |
| `--help-recursive` | Print help for all subcommands |
| `--version` | Show version |

## Commands

### `search`

```
crossref-local search QUERY [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `-n N`, `--number N` | Number of results (default: 10) |
| `-o N`, `--offset N` | Skip first N results |
| `-a`, `--abstracts` | Show abstracts |
| `-A`, `--authors` | Show author list |
| `-if`, `--impact-factor` | Show OpenAlex impact factor |
| `--json` | Output as JSON |
| `--save FILE` | Save results to file |
| `--format {text,json,bibtex}` | Format for `--save` (default: json) |

```bash
crossref-local search "hippocampal sharp wave ripples"
crossref-local search "CRISPR" -n 20 -a -A --json
crossref-local search "machine learning" --save papers.bib --format bibtex
crossref-local search "epilepsy" -n 100 --save results.json
```

### `search-by-doi`

```
crossref-local search-by-doi DOI [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `--json` | Output as JSON |
| `--citation` | Output formatted APA citation |
| `--save FILE` | Save to file |
| `--format {text,json,bibtex}` | Format for `--save` (default: json) |

```bash
crossref-local search-by-doi 10.1038/nature12373
crossref-local search-by-doi 10.1038/nature12373 --citation
crossref-local search-by-doi 10.1038/nature12373 --json
crossref-local search-by-doi 10.1038/nature12373 --save paper.bib --format bibtex
```

### `check`

```
crossref-local check [FILE] [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `FILE` | BibTeX file (.bib) or DOI list file |
| `-d DOI` | Check specific DOI (repeatable) |
| `-f {bibtex,doi-list,auto}` | Input format (default: auto-detect) |
| `--no-validate` | Skip metadata validation |
| `--no-suggest` | Skip enrichment suggestions |
| `--json` | Output as JSON |
| `--save FILE` | Save results to file |
| `--save-format {json,text}` | Format for `--save` |

```bash
crossref-local check bibliography.bib
crossref-local check dois.txt
crossref-local check -d 10.1038/nature12373 -d 10.1126/science.aax0758
crossref-local check bibliography.bib --json
crossref-local check bibliography.bib --save report.json
# From stdin
echo "10.1038/nature12373" | crossref-local check
```

### `status`

```
crossref-local status [--json]
```

Alias for `show-status`. Shows environment variables, the resolved store,
API health, and the cached corpus counts.

### `update-db`

Refresh the corpus from the CrossRef REST API. With no recorded sync date and
no `--since` it stops (exit 1): pass the date up to which the corpus is
complete. An incomplete run never moves the recorded date.

```
crossref-local update-db [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `--since YYYY-MM-DD` | Start date (default: last recorded sync; required if none is recorded) |
| `--dry-run` | Preview only — no API calls that write, no store changes |
| `-y`, `--yes` | **Required** for a real run (non-interactive contract) |
| `--quiet` | Minimal stdout, for cron |

```bash
crossref-local update-db --yes                      # since last sync
crossref-local update-db --yes --since 2026-03-01   # explicit start date
crossref-local update-db --dry-run                  # preview, no writes
crossref-local update-db --yes --quiet              # cron / unattended
```

Exit codes: `0` success, `1` update failed, `2` refused (`--yes` missing on
a mutating run). `update` is a deprecated alias for this command.

Point `CROSSREF_LOCAL_UPDATE_FEED` at a local JSON feed file to drive the
same code path with no network (CI, air-gapped hosts).

### `db build` / `db build-index` / `db status`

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

### `sync-stats`

Count every collection exactly and write the count cache that `status` and
`info()` read. Slow by design — it reads each collection in full — so run it
from the ingest pipeline or on a schedule, never in a hot path.

```bash
crossref-local sync-stats
```

Without it, `info()` reports `counts_source: "unavailable"` rather than a
number nobody measured. `refresh-stats` is a deprecated alias.

### `relay`

Run an HTTP relay server exposing this host's shared store over REST.

```
crossref-local relay [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `--host HOST` | Bind host (default: 0.0.0.0, env: `CROSSREF_LOCAL_HOST`) |
| `--port PORT` | Port (default: 31291, env: `CROSSREF_LOCAL_PORT`) |
| `--force` | Kill existing process using the port |
| `--dry-run` | Show what would be started |

```bash
crossref-local relay
crossref-local relay --port 8080
crossref-local relay --force
```

Requires: `pip install fastapi uvicorn`

### `mcp`

MCP server subcommands. See [11_mcp.md](11_mcp.md).

```bash
crossref-local mcp start              # stdio (Claude Desktop)
crossref-local mcp start -t http      # HTTP transport
crossref-local mcp doctor             # diagnose dependencies + store
crossref-local mcp installation       # show client config
crossref-local mcp list-tools         # list MCP tools
crossref-local mcp list-tools -vvv    # with full docs
```

### `list-python-apis`

```
crossref-local list-python-apis [-v|-vv|-vvv] [-d DEPTH] [--json]
```

Lists Python API signatures (delegates to `scitex introspect api`).
