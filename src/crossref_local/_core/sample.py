"""A fixed sample of astronomy bibliography from the Crossref REST API."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .paths import runtime_dir

SAMPLE_DATE = "2027-01-01"
DOIS = (
    "10.1051/0004-6361/202449763",  # Discovery of Gaia BH3
    "10.1051/0004-6361/202450460",
    "10.1051/0004-6361/202243462",
    "10.1103/physrevlett.116.061102",
    "10.3847/1538-4357/adbbcd",
    "10.3847/1538-4357/ad6f96",
    "10.3847/1538-4357/ae1617",
    "10.3847/1538-3881/ae0e25",
    "10.3847/2041-8213/ae19e1",
    "10.3847/1538-3881/accf21",
)
SOURCE = "https://api.crossref.org/works"
LICENSE = "Reusable Crossref metadata. Abstracts are CC BY 3.0 or 4.0."
LICENSE_URL = (
    "https://www.crossref.org/documentation/retrieve-metadata/"
    "rest-api/rest-api-metadata-license-information/"
)
_MAX_BYTES = 1_000_000
# SHA-256 of the normalized bibliographic fields, sampled on SAMPLE_DATE.
_EXPECTED_DIGEST = "eab968905265213097a91135ed5d3b4b80e64010fa74af552a2f2fc33c9d07bd"
_FIELDS = ("DOI", "title", "author", "container-title", "published", "type", "abstract")


class SampleError(RuntimeError):
    """The sample could not be prepared."""


def sample_folder(to: str | os.PathLike | None) -> Path:
    """Resolve the destination without creating it."""
    return (
        (Path(to) if to is not None else runtime_dir() / "sample")
        .expanduser()
        .resolve()
    )


def sample_plan(folder: Path) -> str:
    return (
        f"Source: Crossref REST API ({SOURCE})\n"
        f"Sample date: {SAMPLE_DATE}. {len(DOIS)} papers. Up to 1 MB download.\n"
        f"License: {LICENSE} ({LICENSE_URL})\n"
        f"Folder: {folder}"
    )


def download(source: str = SOURCE) -> tuple[bytes, int]:
    """Fetch and validate the entire fixed DOI list in one anonymous request."""
    params = {
        "filter": ",".join(f"doi:{doi}" for doi in DOIS),
        "rows": len(DOIS),
        "select": ",".join((*_FIELDS, "reference", "license")),
    }
    url = f"{source}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url, headers={"User-Agent": "crossref-local fetch-sample"}
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            body = response.read(_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise SampleError(
            f"Crossref returned HTTP {exc.code}. Try again later."
        ) from None
    except OSError as exc:
        raise SampleError(f"Could not reach Crossref: {exc}") from None
    if len(body) > _MAX_BYTES:
        raise SampleError("Crossref returned over 1 MB for the fixed sample.")
    try:
        message = json.loads(body)["message"]
        items = message["items"]
        records = {item["DOI"].lower(): item for item in items}
    except (ValueError, TypeError, KeyError, AttributeError):
        raise SampleError("Crossref returned malformed sample metadata.") from None
    missing = sorted(set(DOIS) - records.keys())
    if missing:
        raise SampleError(f"Sample papers missing from Crossref: {', '.join(missing)}")
    if len(items) != len(DOIS) or message.get("total-results") != len(DOIS):
        raise SampleError(
            f"Crossref returned an unexpected result count. Expected {len(DOIS)}."
        )
    try:
        bibliography = [_bibliography(records[doi]) for doi in DOIS]
    except (AttributeError, IndexError, TypeError):
        raise SampleError("Crossref returned malformed sample metadata.") from None
    return (
        b"".join(
            json.dumps(record, ensure_ascii=True, sort_keys=True).encode() + b"\n"
            for record in bibliography
        ),
        len(body),
    )


def _bibliography(item: dict) -> dict:
    doi = item["DOI"].lower()
    required = (item.get("title"), item.get("container-title"), item.get("abstract"))
    if not all(required) or not item.get("published", {}).get("date-parts", [[]])[0]:
        raise SampleError(f"Crossref has incomplete metadata for {doi}.")
    licenses = [
        entry
        for entry in item.get("license", [])
        if entry.get("content-version") == "vor"
        and entry.get("URL", "")
        .removeprefix("http://")
        .removeprefix("https://")
        .rstrip("/")
        in {
            "creativecommons.org/licenses/by/3.0",
            "creativecommons.org/licenses/by/4.0",
        }
    ]
    if not licenses:
        raise SampleError(f"Crossref no longer lists a CC BY license for {doi}.")
    record = {field: item[field] for field in _FIELDS if field in item}
    record["DOI"] = doi
    record["license"] = licenses
    record["author"] = [
        {
            field: author[field]
            for field in ("given", "family", "name")
            if field in author
        }
        for author in item.get("author", ())
    ]
    record["reference"] = [
        {"DOI": doi}
        for doi in sorted(
            {ref["DOI"].lower() for ref in item.get("reference", ()) if ref.get("DOI")}
        )
    ]
    return record


def _write_part(parts: Path, source: str = SOURCE) -> tuple[str, int]:
    parts.mkdir(exist_ok=True)
    part = parts / "astronomy.jsonl.gz"
    if part.exists():
        with gzip.open(part, "rb") as stream:
            return hashlib.sha256(stream.read()).hexdigest(), 0
    data, received = download(source)
    temp = part.with_suffix(".tmp")
    temp.write_bytes(gzip.compress(data, mtime=0))
    temp.replace(part)
    return hashlib.sha256(data).hexdigest(), received


def fetch_sample(to: str | os.PathLike | None = None) -> Path:
    """Load the astronomy sample and return its folder.

    Requires PostgreSQL 16+ server tools on a Unix system. The ready folder
    contains `sample.json` with the connection string for normal queries.
    This call authorizes the download. It can resume an interrupted run.
    """
    from .sample_store import prepare_sample

    return prepare_sample(sample_folder(to))
