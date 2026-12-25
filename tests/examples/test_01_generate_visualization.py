"""Checks for examples/02_citation_network/01_generate_visualization.py.

The example needs scitex, figrecipe and a corpus to run, so these tests read
its source instead of importing it.
"""

import ast
import subprocess
import sys
from pathlib import Path

EXAMPLE = (
    Path(__file__).resolve().parents[2]
    / "examples"
    / "02_citation_network"
    / "01_generate_visualization.py"
)


def test_generate_visualization_example_compiles_with_py_compile_cleanly():
    # Arrange
    cmd = [sys.executable, "-m", "py_compile", str(EXAMPLE)]
    # Act
    completed = subprocess.run(cmd, check=False, capture_output=True)
    # Assert
    assert completed.returncode == 0, completed.stderr.decode()


def test_generate_visualization_main_declares_the_types_of_its_cli_options():
    # Arrange
    # @stx.session converts command-line text by these annotations; without
    # them, `--depth 2` arrives as the text "2".
    tree = ast.parse(EXAMPLE.read_text(encoding="utf-8"))
    main = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    # Act
    declared = {
        arg.arg: ast.unparse(arg.annotation) if arg.annotation else None
        for arg in main.args.args
        if arg.arg != "logger"
    }
    # Assert
    assert declared == {
        "doi": "str",
        "depth": "int",
        "max_citing": "int",
        "max_cited": "int",
    }
