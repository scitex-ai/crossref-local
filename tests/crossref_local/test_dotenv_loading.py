"""crossref-local never reads a .env file; it reads the process environment.

Each test runs ``import crossref_local`` in a fresh interpreter whose cwd and
HOME are a throw-away directory holding a real ``.env``, then reports what
reached ``os.environ``. No mocks: real files, real subprocess.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path


def _import_with_dotenv(tmp_path, dotenv_text, probe_names, process_env=None):
    """Import crossref_local with ``dotenv_text`` as the cwd/HOME .env.

    ``process_env`` adds variables to the child's process environment.
    Returns one ``repr`` line per probe: its os.environ value, or "".
    """
    work = tmp_path / "with_env"
    work.mkdir()
    (work / ".env").write_text(dotenv_text)
    script = textwrap.dedent(
        f"""
        import os
        import crossref_local
        for name in {list(probe_names)!r}:
            print(repr(os.environ.get(name, "")))
        """
    )
    import crossref_local as _local

    pkg_src_dir = str(Path(_local.__file__).resolve().parent.parent)
    child_env = {k: v for k, v in os.environ.items() if k not in probe_names}
    child_env.update(process_env or {})
    child_env["HOME"] = str(work)
    child_env["PYTHONPATH"] = (
        pkg_src_dir + os.pathsep + child_env.get("PYTHONPATH", "")
    ).rstrip(os.pathsep)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(work),
        capture_output=True,
        text=True,
        env=child_env,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def test_import_does_not_read_dotenv(tmp_path):
    """Neither an own CROSSREF_LOCAL_* key nor a foreign key leaves the .env."""
    # Arrange
    dotenv_text = (
        "CROSSREF_LOCAL_DOTENV_PROBE=hello\n"
        "UNRELATED_DOTENV_PROBE_TOKEN=should-not-leak\n"
    )
    probes = ["CROSSREF_LOCAL_DOTENV_PROBE", "UNRELATED_DOTENV_PROBE_TOKEN"]
    # Act
    lines = _import_with_dotenv(tmp_path, dotenv_text, probes)
    # Assert
    assert lines == ["''", "''"]


def test_process_env_is_left_as_set(tmp_path):
    """A setting exported in the process env is what crossref-local sees."""
    # Arrange
    dotenv_text = "CROSSREF_LOCAL_DOTENV_WIN_PROBE=from-dotenv\n"
    process_env = {"CROSSREF_LOCAL_DOTENV_WIN_PROBE": "from-process"}
    # Act
    lines = _import_with_dotenv(
        tmp_path, dotenv_text, ["CROSSREF_LOCAL_DOTENV_WIN_PROBE"], process_env
    )
    # Assert
    assert lines == ["'from-process'"]
