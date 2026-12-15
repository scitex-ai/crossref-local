"""crossref-local's CLI output transports (scitex-logging, PS-220).

Rich's ``Console.print`` writes to a stream with no level and no searchable
record, so PS-220 forbids it in package source. ``render_rich`` renders a Rich
renderable (``Table``, ``Panel``, markup ``str``) to text with Rich's own
renderer -- the console stream is never written to -- and emits that text as
ONE levelled record on scitex-logging's stdout console. The reader sees the
same content; the record gains the level. Same transport as scitex-dev's
``_core/streams.py`` and figrecipe's ``_utils/_console.py``.
"""

from __future__ import annotations

from typing import Any

import scitex_logging as slogging

__all__ = ["render_rich"]


def render_rich(renderable: Any, name: str, *, level: str = "info") -> None:
    """Render ``renderable`` with Rich and emit it on the stdout console.

    Parameters
    ----------
    renderable : Any
        Any Rich renderable: ``rich.table.Table``, ``rich.panel.Panel``,
        a markup ``str`` ...
    name : str
        Console name; pass ``__name__`` from the call site.
    level : str
        One of ``info`` / ``success`` / ``warning`` / ``error``.
    """
    from rich.console import Console

    console = Console()
    lines = console.render_lines(renderable, console.options, pad=False)
    text = "\n".join("".join(segment.text for segment in line) for line in lines)
    getattr(slogging.getConsole(name), level)(text.rstrip("\n"))
