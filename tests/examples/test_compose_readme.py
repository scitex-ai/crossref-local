"""Compile-only smoke for examples/compose_readme.py (PS303)."""

import subprocess
import sys
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "compose_readme.py"


def test_compose_readme_example_file_exists_on_disk():
    # Arrange
    target = EXAMPLE
    # Act
    present = target.exists()
    # Assert
    assert present, f"missing example: {target}"


def test_compose_readme_example_compiles_with_py_compile_cleanly():
    # Arrange
    cmd = [sys.executable, "-m", "py_compile", str(EXAMPLE)]
    # Act
    completed = subprocess.run(cmd, check=False, capture_output=True)
    # Assert
    assert completed.returncode == 0, completed.stderr.decode()


def test_compose_readme_renders_the_synthetic_comparison(tmp_path):
    # Arrange
    demo = EXAMPLE.parent / "03_impact_factor"
    data = tmp_path / "impact_factors.json"
    plot = tmp_path / "impact_factors.png"
    figure = tmp_path / "demo.png"

    # Act
    subprocess.run(
        [sys.executable, str(demo / "01_synthetic_impact_factors.py"), str(data)],
        check=True,
    )
    subprocess.run(
        [
            sys.executable,
            str(demo / "02_plot_synthetic_impact_factors.py"),
            str(data),
            str(plot),
        ],
        check=True,
    )
    subprocess.run([sys.executable, str(EXAMPLE), str(plot), str(figure)], check=True)

    # Assert
    assert figure.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
