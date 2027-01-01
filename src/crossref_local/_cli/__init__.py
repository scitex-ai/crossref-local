#!/usr/bin/env python3
"""Internal CLI modules."""

from .cli import cli, main
from .mcp import mcp
from .sample import fetch_sample_cmd

cli.add_command(fetch_sample_cmd)

__all__ = ["cli", "main", "mcp"]

# EOF
