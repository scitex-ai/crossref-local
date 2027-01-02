"""Load the sample into a private PostgreSQL cluster under its destination."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import urlencode

import scitex_logging as slogging

from . import sample

_READY = "sample.json"
_RESUME = f".fetch-sample-{sample.SAMPLE_DATE}-in-progress"
_PORT = 5432


def _run(*args: str | Path, check: bool = True) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            args,
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise sample.SampleError(f"Could not run {Path(args[0]).name}: {exc}") from None
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise sample.SampleError(f"{Path(args[0]).name} failed: {detail}")
    return result


@contextmanager
def _destination(folder: Path):
    try:
        import fcntl
    except ImportError:
        raise sample.SampleError(
            "The sample requires PostgreSQL on a Unix system."
        ) from None
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise sample.SampleError(
                f"Destination must be owned by you and privately writable: {folder}"
            )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise sample.SampleError(
                f"Another sample load is running in {folder}."
            ) from None
        entries = {entry.name for entry in folder.iterdir()}
        if entries and not (
            _RESUME in entries and _READY not in entries and (folder / _RESUME).is_dir()
        ):
            raise sample.SampleError(
                f"Destination is not empty: {folder}. Choose a new folder."
            )
        (folder / _RESUME).mkdir(exist_ok=True)
        yield
    finally:
        os.close(fd)


def _socket_dir(folder: Path) -> Path:
    # PostgreSQL sockets have a short OS path limit, independent of the data path.
    digest = hashlib.sha256(os.fsencode(folder)).hexdigest()[:20]
    path = folder / "run"
    if len(os.fsencode(path / f".s.PGSQL.{_PORT}")) >= 100:
        path = Path(tempfile.gettempdir()) / f"crossref-sample-{os.getuid()}-{digest}"
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise sample.SampleError(f"Unsafe PostgreSQL socket directory: {path}")
    return path


def _cluster(folder: Path) -> tuple[str, str, Path]:
    # Share the binary search used by the SciTeX local store.
    from scitex_dev.store._local import pg_bin

    initdb, pg_ctl = pg_bin("initdb"), pg_bin("pg_ctl")
    if not initdb or not pg_ctl:
        raise sample.SampleError(
            "Install PostgreSQL 16+ server tools (initdb and pg_ctl)."
        )
    version = _run(initdb, "--version").stdout.split()[-1]
    if int(version.split(".")[0]) < 16:
        raise sample.SampleError(f"PostgreSQL 16+ is required; found {version}.")
    socket = _socket_dir(folder)
    pgdata = folder / "postgres"
    if not pgdata.exists():
        stage = folder / ".initdb"
        if stage.exists():
            shutil.rmtree(stage)
        _run(
            initdb,
            "-D",
            stage,
            "-U",
            "postgres",
            "-A",
            "trust",
            "--encoding=UTF8",
            "--locale=C",
        )
        _run_config(stage, socket)
        stage.rename(pgdata)
    status = _run(pg_ctl, "-D", pgdata, "status", check=False)
    if status.returncode:
        _run(
            pg_ctl,
            "-D",
            pgdata,
            "-l",
            folder / "postgres.log",
            "-w",
            "-t",
            "30",
            "start",
        )
    query = urlencode({"host": str(socket), "port": _PORT})
    return f"postgresql://postgres@/postgres?{query}", pg_ctl, pgdata


def _run_config(stage: Path, socket: Path) -> None:
    socket_path = str(socket).replace("\\", "\\\\").replace("'", "''")
    with (stage / "postgresql.conf").open("a", encoding="utf-8") as config:
        config.write(
            "\nlisten_addresses = ''\n"
            f"unix_socket_directories = '{socket_path}'\n"
            "unix_socket_permissions = 0700\n"
            f"port = {_PORT}\n"
            "min_wal_size = '32MB'\nmax_wal_size = '64MB'\n"
        )


def prepare_sample(folder: Path) -> Path:
    import psycopg
    from psycopg import sql

    from .._build import build_corpus

    with _destination(folder):
        digest, received = sample._write_part(folder / "parts")
        if digest != sample._EXPECTED_DIGEST:
            slogging.getLogger(__name__).warning(
                "Crossref metadata changed since %s. Continuing with the current records.",
                sample.SAMPLE_DATE,
            )
        admin_dsn, pg_ctl, pgdata = _cluster(folder)
        dsn = admin_dsn.replace("/postgres?", "/crossref_sample?", 1)
        try:
            with psycopg.connect(admin_dsn, autocommit=True) as conn:
                if not conn.execute(
                    "SELECT 1 FROM pg_database WHERE datname = 'crossref_sample'"
                ).fetchone():
                    locales = _run("locale", "-a").stdout.splitlines()
                    locale = next(
                        (
                            name
                            for name in locales
                            if name.lower().replace("-", "") in {"c.utf8", "en_us.utf8"}
                        ),
                        None,
                    )
                    if locale is None:
                        raise sample.SampleError(
                            "Install the C.UTF-8 or en_US.UTF-8 system locale."
                        )
                    conn.execute(
                        sql.SQL(
                            "CREATE DATABASE crossref_sample TEMPLATE template0 LOCALE {}"
                        ).format(sql.Literal(locale))
                    )
            status = build_corpus(
                folder / "parts",
                dsn,
                cutoff=sample.SAMPLE_DATE,
                source="Crossref REST API astronomy sample",
                min_free_gb=0.1,
                workers=1,
                expect_parts=1,
                memory="64MB",
            )
            if status["state"] != "complete" or status["works"] != len(sample.DOIS):
                raise sample.SampleError("Loading did not produce the complete sample.")
            metadata = {
                "source": sample.SOURCE,
                "date": sample.SAMPLE_DATE,
                "papers": status["works"],
                "sha256": digest,
                "download_bytes": received,
                "dsn": dsn,
                "pg_ctl": pg_ctl,
            }
            tmp = folder / ".sample.json.tmp"
            tmp.write_text(json.dumps(metadata, indent=2) + "\n")
            tmp.replace(folder / _READY)
        except psycopg.Error:
            with suppress(sample.SampleError):
                _run(pg_ctl, "-D", pgdata, "-m", "fast", "stop")
            raise sample.SampleError(
                "Could not load the local PostgreSQL sample. Check that the database is running."
            ) from None
        except BaseException:
            with suppress(sample.SampleError):
                _run(pg_ctl, "-D", pgdata, "-m", "fast", "stop")
            raise
    return folder
