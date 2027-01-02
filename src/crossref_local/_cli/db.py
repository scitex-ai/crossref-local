#!/usr/bin/env python3
# File: src/crossref_local/_cli/db.py
"""``crossref-local db build | build-index | status | fetch | merge``.

Thin Click wrappers over :mod:`crossref_local._build`, named after
``openalex-local db``. There is no ``promote``: the new corpus is a database of
its own, and serving it means pointing ``SCITEX_STORE_DSN`` at it.

Exit status: 0 done as asked, 1 stopped or damaged parts (run it again), 2
refused before anything was written.
"""

from __future__ import annotations

import json
import signal
import sys

import click

__all__ = ["db_group"]

_EXIT_STOPPED = 1
_EXIT_REFUSED = 2

_dsn = click.option(
    "--dsn",
    default=None,
    help="postgresql://USER@HOST:PORT/DATABASE of the new corpus. No default. "
    "Keep a password in ~/.pgpass, not here.",
)
_allow = click.option(
    "--allow-store-server",
    is_flag=True,
    help="Accept a database on the server of the shared store.",
)
_free = click.option(
    "--min-free-gb",
    type=click.FloatRange(min=0),
    default=None,
    help="Stop before free disk space falls below this. Required to write.",
)
_disk = click.option(
    "--disk-path",
    type=click.Path(exists=True),
    default=None,
    help="A folder on the database's disk (default: the server's data directory).",
)
_jobs = click.option(
    "-j",
    "--jobs",
    type=click.IntRange(min=1),
    default=2,
    show_default=True,
    help="Processes that load, or that build one index.",
)
_memory = click.option(
    "--memory",
    default="1GB",
    show_default=True,
    help="maintenance_work_mem for the index builds.",
)
_yes = click.option("-y", "--yes", is_flag=True, help="Required to write.")


def _say(line: str) -> None:
    click.echo(line, err=True)


def _run(action, *args, **kwargs) -> dict:
    """Run a build step; turn its outcome into the documented exit status."""
    import psycopg

    from .._build import BuildRefusedError, OutOfSpaceError
    from .._core.store import public_database_error

    def stop(_signal, _frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        return action(*args, **kwargs)
    except BuildRefusedError as exc:
        click.secho(f"Refused: {exc}", fg="red", err=True)
        sys.exit(_EXIT_REFUSED)
    except OutOfSpaceError as exc:
        click.secho(str(exc), fg="red", err=True)
        sys.exit(_EXIT_STOPPED)
    except KeyboardInterrupt:
        click.secho("Stopped. Run the same command to continue.", fg="red", err=True)
        sys.exit(_EXIT_STOPPED)
    except (psycopg.Error, OSError, RuntimeError) as exc:
        message = public_database_error(exc)
        click.secho(f"Error: {type(exc).__name__}: {message}", fg="red", err=True)
        sys.exit(_EXIT_STOPPED)
    finally:
        signal.signal(signal.SIGTERM, previous)


def _confirm(
    yes: bool,
    min_free_gb: float | None,
    what: str = "this writes around a terabyte for the full file",
) -> None:
    if not yes:
        click.secho(
            f"Refused: {what}. Re-run with -y/--yes, or preview with --dry-run.",
            fg="red",
            err=True,
        )
        sys.exit(_EXIT_REFUSED)
    if min_free_gb is None:
        click.secho(
            "Refused: pass --min-free-gb, the disk space that must stay free.",
            fg="red",
            err=True,
        )
        sys.exit(_EXIT_REFUSED)


def _finish(summary: dict) -> None:
    click.echo(json.dumps(summary, indent=2, ensure_ascii=False))
    if summary["state"] == "failed":
        _say(
            "Damaged parts: replace the files and run the same command again. No "
            "sync date is recorded and no index is built until every part is in."
        )
        sys.exit(_EXIT_STOPPED)


@click.group("db")
def db_group() -> None:
    """Build a corpus from CrossRef's public data file and keep it current.

    \b
    Example (the yearly file, then the months since):
      $ createdb --template=template0 --encoding=UTF8 --locale=C.UTF-8 crossref_2026
      $ crossref-local db build /data/crossref-2026 --cutoff 2026-03-01 \\
          --dsn postgresql://loader@db-host:5433/crossref_2026 \\
          --min-free-gb 800 --yes
      $ crossref-local db fetch /data/crossref-days --since 2026-03-01
      $ crossref-local db merge /data/crossref-days \\
          --dsn postgresql://loader@db-host:5433/crossref_2026 \\
          --min-free-gb 800 --yes
      $ export SCITEX_STORE_DSN=postgresql://reader@db-host:5433/crossref_2026
    """


@db_group.command("build")
@click.argument("folder", type=click.Path(exists=True, file_okay=False))
@_dsn
@click.option(
    "--cutoff",
    required=True,
    help="YYYY-MM-DD up to which the file is complete; updates continue from it.",
)
@click.option("--source", default=None, help="Name of the source, as recorded.")
@click.option(
    "--expect-parts",
    type=click.IntRange(min=1),
    default=None,
    help="Refuse unless the folder holds exactly this many parts.",
)
@_free
@_disk
@_jobs
@click.option(
    "--pause",
    type=click.FloatRange(min=0),
    default=0.0,
    help="Seconds each worker rests after a part, to spare the server.",
)
@click.option(
    "--max-parts",
    type=click.IntRange(min=1),
    default=None,
    help="Stop after this many parts (a trial, or a time window).",
)
@click.option("--no-citations", is_flag=True, help="Leave the citation table empty.")
@click.option("--no-index", is_flag=True, help="Only load; run `db build-index` later.")
@_memory
@_allow
@click.option("--dry-run", is_flag=True, help="Show the plan; connect to nothing.")
@_yes
def build_cmd(
    folder,
    dsn,
    cutoff,
    source,
    expect_parts,
    min_free_gb,
    disk_path,
    jobs,
    pause,
    max_parts,
    no_citations,
    no_index,
    memory,
    allow_store_server,
    dry_run,
    yes,
):
    """Load the *.jsonl.gz parts in FOLDER into a new, empty database.

    Run the same command again after any interruption: finished parts are
    skipped, and no record is loaded twice. When every part is in, the indexes
    are built and the cut-off date is recorded.

    \b
    Example:
      $ crossref-local db build /data/crossref-2026 --cutoff 2026-03-01 \\
          --dsn postgresql://loader@db-host:5433/crossref_2026 --dry-run
    """
    from .._build import build_corpus, plan_build
    from .._build.loader import DEFAULT_SOURCE

    if dry_run:
        plan = _run(
            plan_build,
            folder,
            dsn,
            cutoff=cutoff,
            expect_parts=expect_parts,
            allow_store_server=allow_store_server,
        )
        click.echo(json.dumps(plan, indent=2, ensure_ascii=False))
        return
    _confirm(yes, min_free_gb)
    _finish(
        _run(
            build_corpus,
            folder,
            dsn,
            cutoff=cutoff,
            source=source or DEFAULT_SOURCE,
            min_free_gb=min_free_gb,
            disk_path=disk_path,
            citations=not no_citations,
            workers=jobs,
            pause=pause,
            max_parts=max_parts,
            expect_parts=expect_parts,
            index=not no_index,
            memory=memory,
            allow_store_server=allow_store_server,
            progress=_say,
        )
    )


@db_group.command("build-index")
@_dsn
@_free
@_disk
@_jobs
@_memory
@_allow
@click.option("--dry-run", is_flag=True, help="Show the state; write nothing.")
@_yes
def index_cmd(
    dsn, min_free_gb, disk_path, jobs, memory, allow_store_server, dry_run, yes
):
    """Build the indexes of a loaded corpus, continuing after the last one.

    \b
    Example:
      $ crossref-local db build-index --min-free-gb 800 --yes \\
          --dsn postgresql://loader@db-host:5433/crossref_2026
    """
    from .._build import corpus_status, finish_corpus

    if dry_run:
        status = _run(corpus_status, dsn)
        click.echo(json.dumps(status, indent=2, ensure_ascii=False))
        return
    _confirm(yes, min_free_gb)
    _finish(
        _run(
            finish_corpus,
            dsn,
            min_free_gb=min_free_gb,
            disk_path=disk_path,
            workers=jobs,
            memory=memory,
            allow_store_server=allow_store_server,
            progress=_say,
        )
    )


@db_group.command("fetch")
@click.argument("folder", type=click.Path(file_okay=False))
@click.option(
    "--since",
    required=True,
    help="First day, YYYY-MM-DD: the corpus's cut-off or last sync date.",
)
@click.option(
    "--until",
    default=None,
    help="Last day (default: the day before yesterday, UTC). Never today.",
)
@click.option(
    "--pause",
    type=click.FloatRange(min=0),
    default=1.0,
    show_default=True,
    help="Seconds between two requests. They are made one at a time.",
)
@click.option(
    "--tries",
    type=click.IntRange(min=1),
    default=8,
    show_default=True,
    help="Attempts for one request before stopping.",
)
@click.option(
    "--max-days",
    type=click.IntRange(min=1),
    default=None,
    help="Stop after this many days.",
)
@click.option(
    "--min-free-gb",
    type=click.FloatRange(min=0),
    default=10.0,
    show_default=True,
    help="Stop before the disk of FOLDER has less than this free.",
)
@click.option("--dry-run", is_flag=True, help="List the missing days; ask nothing.")
def fetch_cmd(folder, since, until, pause, tries, max_days, min_free_gb, dry_run):
    """Download the works CrossRef changed, one file per day, into FOLDER.

    A day gets its file only when it is whole; run the same command again for
    the missing days. Set CROSSREF_LOCAL_CONTACT_EMAIL to name a contact address
    in the requests (optional; CrossRef then serves you from a faster pool).

    Citation counts of works CrossRef did not otherwise change are not refreshed.

    \b
    Example:
      $ crossref-local db fetch /data/crossref-days --since 2026-03-01
    """
    from .._build import fetch_days

    summary = _run(
        fetch_days,
        folder,
        since=since,
        until=until,
        pause=pause,
        tries=tries,
        max_days=max_days,
        min_free_gb=min_free_gb,
        dry_run=dry_run,
        progress=_say,
    )
    click.echo(json.dumps(summary, indent=2, ensure_ascii=False))


@db_group.command("merge")
@click.argument("folder", type=click.Path(exists=True, file_okay=False))
@_dsn
@_free
@_disk
@click.option(
    "--max-files",
    type=click.IntRange(min=1),
    default=None,
    help="Stop after this many files (a time window).",
)
@click.option("--no-vacuum", is_flag=True, help="Leave the space of old rows unused.")
@_memory
@_allow
@click.option("--dry-run", is_flag=True, help="List files and gaps; write nothing.")
@_yes
def merge_cmd(
    folder,
    dsn,
    min_free_gb,
    disk_path,
    max_files,
    no_vacuum,
    memory,
    allow_store_server,
    dry_run,
    yes,
):
    """Merge the day files in FOLDER into a bulk-loaded corpus.

    Works and their citation pairs are replaced where the file has a newer copy.
    Files already merged are skipped. The sync date moves only when no day is
    missing between it and the last file.

    \b
    Example:
      $ crossref-local db merge /data/crossref-days --min-free-gb 800 --yes \\
          --dsn postgresql://loader@db-host:5433/crossref_2026
    """
    from .._build import merge_days, plan_merge

    if dry_run:
        plan = _run(plan_merge, folder, dsn, allow_store_server=allow_store_server)
        click.echo(json.dumps(plan, indent=2, ensure_ascii=False))
        return
    _confirm(yes, min_free_gb, "this changes the corpus")
    summary = _run(
        merge_days,
        folder,
        dsn,
        min_free_gb=min_free_gb,
        disk_path=disk_path,
        max_files=max_files,
        vacuum=not no_vacuum,
        memory=memory,
        allow_store_server=allow_store_server,
        progress=_say,
    )
    click.echo(json.dumps(summary, indent=2, ensure_ascii=False))
    if summary["state"] in ("failed", "gap"):
        reason = (
            "Damaged files: delete them, fetch those days again, and merge again."
            if summary["state"] == "failed"
            else "Days are missing: " + ", ".join(summary["missing_days"]) + "."
        )
        _say(f"{reason} The sync date stays {summary['last_sync_date']}.")
        sys.exit(_EXIT_STOPPED)


@db_group.command("status")
@_dsn
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def status_cmd(dsn, as_json):
    """Show progress, skipped records, and bytes per table and index.

    \b
    Example:
      $ crossref-local db status \\
          --dsn postgresql://reader@db-host:5433/crossref_2026
    """
    from .._build import corpus_status

    status = _run(corpus_status, dsn)
    if as_json:
        click.echo(json.dumps(status, indent=2, ensure_ascii=False))
        return
    parts = status["parts"]
    click.echo(f"{status['target']}: {status['state']}")
    click.echo(f"source   {status['source']}, complete up to {status['cutoff']}")
    click.echo(
        f"parts    {parts['done']:,} done, {parts['pending']:,} to do, "
        f"{parts['failed']:,} damaged"
    )
    click.echo(
        f"works    {status['works']:,} of {status['records_read']:,} records read"
    )
    for title in ("skipped", "changed_or_missing_values"):
        for reason, count in status[title].items():
            click.echo(f"  {title.split('_')[0]}: {reason} {count:,}")
    for failed in status["failed_parts"]:
        click.echo(f"  damaged: {failed['part']}: {failed['error']}")
    click.echo(f"citations {status['citations']:,}")
    updates = status["updates"]
    if updates["days"]:
        click.echo(
            f"updates  {updates['days']:,} days merged, the last {updates['last_day']}: "
            f"{updates['new_works']:,} new works, {updates['updated_works']:,} updated"
        )
    for failed in updates.get("failed_days", ()):
        click.echo(f"  damaged: {failed['day']}: {failed['error']}")
    click.echo(f"  {'size':<62} {'GB':>10} {'per row':>9} {'per work':>9}  (bytes)")
    for row in status["sizes"]:
        each, work = row["bytes_per_row"] or 0, row["bytes_per_work"] or 0
        click.echo(
            f"  {row['name']:<41} {row['kind']:<20} {row['bytes'] / 1e9:>10,.3f} "
            f"{each:>9,.1f} {work:>9,.1f}"
        )


# EOF
