#!/usr/bin/env python3
# File: src/crossref_local/_build/__init__.py
"""Build a NEW corpus from CrossRef's yearly public data file.

    build_corpus(folder, dsn, cutoff=..., min_free_gb=...)   # load + finish
    finish_corpus(dsn, min_free_gb=...)                      # indexes only
    corpus_status(dsn)                                       # progress, sizes
    fetch_days(folder, since=...)                            # changes, a file a day
    merge_days(folder, dsn, min_free_gb=...)                 # changes into a corpus

The target is always an explicit DSN naming a database of its own; see
:mod:`.target` for what is refused. To serve the result, point
``SCITEX_STORE_DSN`` at it; to go back, point it at the old one.
"""

from .fetch import fetch_days
from .finish import finish_corpus
from .loader import build_corpus, plan_build
from .merge import merge_days, plan_merge
from .space import OutOfSpaceError
from .status import corpus_status
from .target import BuildRefusedError

__all__ = [
    "BuildRefusedError",
    "OutOfSpaceError",
    "build_corpus",
    "corpus_status",
    "fetch_days",
    "finish_corpus",
    "merge_days",
    "plan_build",
    "plan_merge",
]

# EOF
