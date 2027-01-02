"""Command-line entry point for the public astronomy sample."""

import json
import shlex
import sys
from pathlib import Path

import click

from .._core.sample import SampleError, fetch_sample, sample_folder, sample_plan

_SUMMARY = "Download a small astronomy sample into a private local store."
_DESCRIPTION = (
    "Requires the PostgreSQL 16+ server tools on Unix. Preview the source, "
    "size and destination with --dry-run. Use --yes for unattended runs."
)

try:
    from scitex_dev.ecosystem import CliHelp, Example, SpecCommand

    _HELP = {
        "cls": SpecCommand,
        "help_spec": CliHelp(
            summary=_SUMMARY,
            description=(_DESCRIPTION,),
            examples=(
                Example("{prog} fetch-sample --dry-run", "Preview."),
                Example(
                    "{prog} fetch-sample --to ./astronomy --yes", "Load the sample."
                ),
            ),
        ),
    }
except ImportError:
    _HELP = {"help": f"{_SUMMARY}\n\n{_DESCRIPTION}"}


@click.command("fetch-sample", **_HELP)
@click.option(
    "--to", type=click.Path(file_okay=False, path_type=Path), help="Destination folder."
)
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option(
    "--dry-run", is_flag=True, help="Show the plan without downloading or writing."
)
def fetch_sample_cmd(to, yes, dry_run):
    from .._build import BuildRefusedError, OutOfSpaceError

    folder = sample_folder(to)
    click.echo(sample_plan(folder))
    if dry_run:
        return
    if not yes:
        if not sys.stdin.isatty():
            raise click.UsageError("Use --yes to download without a terminal.")
        # audit-cli: interactive-ok — confirmation is only for a real terminal.
        if not click.confirm("Download and load the sample?", default=False):
            return
    try:
        fetch_sample(folder)
    except (SampleError, BuildRefusedError, OutOfSpaceError, OSError) as exc:
        raise click.ClickException(str(exc)) from None
    report = json.loads((folder / "sample.json").read_text())
    click.echo(f"Ready: {report['papers']} papers from the {report['date']} sample.")
    dsn = shlex.quote(report["dsn"])
    click.echo(
        f"Next: CROSSREF_LOCAL_MODE=db SCITEX_STORE_DSN={dsn} "
        "crossref-local search 'Gaia BH3'"
    )
