#!/usr/bin/env python3
# File: src/crossref_local/_core/normalize.py
"""Turn one CrossRef JSON work into the fields of a works record.

Shared by the incremental updater (:mod:`.ingest`) and the bulk loader
(:mod:`crossref_local._build`), so a record reads the same whichever way it
arrived, and an update of a bulk-loaded DOI lands on the same key.

CrossRef deposits contain everything publishers send: missing titles, years
such as 0 or 20244, counts given as text, NUL characters, abstracts of
hundreds of kilobytes. PostgreSQL refuses some of these, and one refused value
would stop a run of 180 million records. So every value is made storable here,
and every change made is counted in ``notes``.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any, Optional

__all__ = [
    "DOI_MAX_BYTES",
    "TEXT_MAX_BYTES",
    "clean_item",
    "normalize_doi",
    "reference_dois",
    "work_values",
]

Notes = Optional[MutableMapping[str, int]]

#: A b-tree entry may hold about 2,700 bytes, and a citation edge is keyed by
#: two DOIs. Real DOIs are far below 1,000 bytes.
DOI_MAX_BYTES = 1_000

#: Bytes kept of each searchable field. PostgreSQL refuses to index a text
#: whose word list passes 1 MB, and it would refuse only after hours of index
#: building. The full values always stay in ``metadata``, which is what a
#: reader of the record gets; only the words past the limit are not searchable.
TEXT_MAX_BYTES = {
    "title": 20_000,
    "abstract": 100_000,
    "authors": 120_000,
    "container_title": 10_000,
}

_BIGINT_MAX = 2**63 - 1
_YEAR_KEYS = ("published", "published-print", "published-online", "issued")


def _note(notes: Notes, name: str, n: int = 1) -> None:
    if notes is not None and n:
        notes[name] = notes.get(name, 0) + n


def clean_item(value: Any, notes: Notes = None) -> Any:
    """``value`` with the characters PostgreSQL cannot store taken out.

    NUL characters are removed and halves of a surrogate pair become U+FFFD,
    in keys and values at any depth.
    """
    if isinstance(value, str):
        if "\x00" in value:
            _note(notes, "nul_removed", value.count("\x00"))
            value = value.replace("\x00", "")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            _note(notes, "broken_character_replaced")
            value = value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return value
    if isinstance(value, list):
        return [clean_item(v, notes) for v in value]
    if isinstance(value, dict):
        return {clean_item(k, notes): clean_item(v, notes) for k, v in value.items()}
    return value


def normalize_doi(value: Any) -> str:
    """The key form of a DOI: trimmed and lower-cased; ``""`` if not a DOI."""
    return value.strip().lower() if isinstance(value, str) else ""


def _dicts(value: Any) -> list:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _flatten_authors(item: dict) -> str:
    """Flatten a CrossRef ``author`` list into a searchable string."""
    names = []
    for author in _dicts(item.get("author")):
        name = f"{author.get('given') or ''} {author.get('family') or ''}".strip()
        if name:
            names.append(name)
    return " | ".join(names)


def _first(value: Any) -> str:
    """First element of a CrossRef list-valued field, or ``""``."""
    if isinstance(value, list) and value and value[0] is not None:
        return str(value[0])
    return ""


def _limited(name: str, text: str, notes: Notes) -> str:
    limit = TEXT_MAX_BYTES[name]
    if len(text) * 4 <= limit:
        return text
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    _note(notes, f"search_{name}_shortened")
    return raw[:limit].decode("utf-8", "ignore")


def _count(value: Any, notes: Notes) -> int:
    if value is None:
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        number = -1
    if 0 <= number <= _BIGINT_MAX:
        return number
    _note(notes, "odd_count")
    return 0


def _published_year(item: dict, notes: Notes) -> int | None:
    """The publication year, or ``None`` when CrossRef gave no usable one."""
    odd = False
    for key in _YEAR_KEYS:
        date = item.get(key)
        if date is None:
            continue
        try:
            parts = date["date-parts"][0]
            if isinstance(parts, str):  # its first item would be one digit
                raise TypeError("date-parts is not a list")
            first = parts[0]
            if first is None:
                continue
            year = int(first)
        except (TypeError, ValueError, KeyError, IndexError, OverflowError):
            odd = True
            continue
        if 1 <= year <= 9_999:
            return year
        odd = True
    _note(notes, "odd_date" if odd else "missing_date")
    return None


def reference_dois(item: dict, notes: Notes = None) -> list[str]:
    """The DOIs this work cites, in key form, each once, in order."""
    seen: dict[str, None] = {}
    for ref in _dicts(item.get("reference")):
        raw = ref.get("DOI")
        if not raw:
            continue
        doi = normalize_doi(raw)
        if not doi or "\x1f" in doi or len(doi.encode("utf-8")) > DOI_MAX_BYTES:
            _note(notes, "odd_reference_doi")
            continue
        seen[doi] = None
    return list(seen)


def work_values(item: dict, notes: Notes = None) -> dict | None:
    """Map one CrossRef JSON work onto the works schema.

    Returns ``None`` for an item with no DOI — there is nothing to key it
    by, and inventing a key would put a record in the collection that no
    lookup could ever find again.

    The denormalised fields are not a cache of ``metadata``; they are what
    every non-point-lookup in this package reads. Search reads ``title`` /
    ``abstract`` / ``authors``; the impact-factor calculations read
    ``issn`` / ``year`` / ``work_type`` / ``reference_count`` /
    ``referenced_by_count``.

    ``notes``, when given, counts what was missing or had to be changed.
    """
    doi = normalize_doi(item.get("DOI"))
    if not doi:
        return None

    title = _first(item.get("title"))
    if not title:
        _note(notes, "missing_title")
    abstract = item.get("abstract")
    work_type = item.get("type")
    references = item.get("reference")
    return {
        "doi": doi,
        "metadata": item,
        "title": _limited("title", title, notes),
        "abstract": _limited(
            "abstract", abstract if isinstance(abstract, str) else "", notes
        ),
        "authors": _limited("authors", _flatten_authors(item), notes),
        "container_title": _limited(
            "container_title", _first(item.get("container-title")), notes
        ),
        "issn": _first(item.get("ISSN")),
        "year": _published_year(item, notes),
        "work_type": work_type if isinstance(work_type, str) else "",
        "referenced_by_count": _count(item.get("is-referenced-by-count"), notes),
        "reference_count": len(references) if isinstance(references, list) else 0,
    }


# EOF
