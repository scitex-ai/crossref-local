"""Write files shaped like the parts of CrossRef's yearly public data file.

GENERATED records, not real ones. They copy the structure of a REST API work
(field names, nesting, reference lists, licence and link blocks) and three
measured figures of the real 2025 file: about 6.5 kB of JSON a record, 5 % of
records without a title, about ten citation pairs a record. Their words come
from an invented vocabulary, so sizes that depend on real language (compression,
the text index) are only an indication.
"""

import gzip
import json
import random
from pathlib import Path

PER_PART = 5000

_SYLLABLES = (
    "ka lo mi ran tes ver ul ion pra den sol gri mat hep cor nal bis tra phy "
    "len dor sta met qui fer am or in es ti on al ex per con pro re un"
).split()


class Generator:
    """Deterministic: one seed gives one sequence of records."""

    def __init__(self, seed=0, corpus=200_000):
        self.rng = random.Random(seed)
        self.corpus = corpus
        words = random.Random(1)  # the vocabulary is the same for every seed
        self.words = [
            "".join(words.choices(_SYLLABLES, k=words.randint(1, 4)))
            for _ in range(40_000)
        ]
        # Zipf-like, as in natural text: rank r is used about 1/r of the time.
        self.ranks = [1 / (r + 3) for r in range(len(self.words))]
        total = 0
        self.cumulative = [total := total + w for w in self.ranks]
        self.journals = [
            (self.text(4).title(), f"{n:04d}-{(n * 7) % 10_000:04d}") for n in range(3000)
        ]

    def text(self, n):
        return " ".join(
            self.rng.choices(self.words, cum_weights=self.cumulative, k=n)
        )

    def name(self):
        return {
            "given": self.rng.choice(self.words[2000:9000]).title(),
            "family": self.rng.choice(self.words[9000:]).title(),
            "sequence": "additional",
            "affiliation": (
                [{"name": f"Department of {self.text(5).title()}, University of {self.text(2).title()}"}]
                if self.rng.random() < 0.7
                else []
            ),
        }

    def doi(self, n):
        return f"10.{1000 + n % 4999}/j.gen.{2000 + n % 25}.{n:09d}"

    def reference(self, k):
        rng = self.rng
        ref = {"key": f"ref{k}"}
        if rng.random() < 0.65:
            # Preferential: a few works collect most citations.
            ref["DOI"] = self.doi(int(self.corpus * rng.random() ** 3))
            ref["doi-asserted-by"] = rng.choice(["publisher", "crossref"])
        if rng.random() < 0.6:
            ref["unstructured"] = f"{self.text(14)} ({rng.randint(1970, 2024)})."
        else:
            ref.update(
                {
                    "first-page": str(rng.randint(1, 3000)),
                    "article-title": self.text(9),
                    "volume": str(rng.randint(1, 400)),
                    "author": rng.choice(self.words).title(),
                    "year": str(rng.randint(1970, 2024)),
                    "journal-title": rng.choice(self.journals)[0],
                }
            )
        return ref

    def work(self, n):
        rng = self.rng
        doi, year = self.doi(n), 2000 + n % 25
        journal, issn = rng.choice(self.journals)
        date = {"date-parts": [[year, rng.randint(1, 12), rng.randint(1, 28)]]}
        stamp = {
            "date-parts": [[2024, 5, 11]],
            "date-time": "2024-05-11T04:12:33Z",
            "timestamp": 1_715_400_753_000 + n,
        }
        references = (
            [self.reference(k) for k in range(int(rng.expovariate(1 / 27)))]
            if rng.random() < 0.62
            else []
        )
        item = {
            "indexed": stamp,
            "reference-count": len(references),
            "publisher": f"{journal.split()[0]} Publishing",
            "issue": str(rng.randint(1, 12)),
            "license": [
                {
                    "start": stamp,
                    "content-version": "tdm",
                    "delay-in-days": 0,
                    "URL": "https://www.example.org/tdm/userlicense/1.0/",
                }
            ],
            "content-domain": {"domain": [], "crossmark-restriction": False},
            "short-container-title": [journal[:12]],
            "published-print": date,
            "DOI": doi.upper() if n % 50 == 0 else doi,
            "type": rng.choices(
                ["journal-article", "book-chapter", "proceedings-article"], [8, 2, 1]
            )[0],
            "created": stamp,
            "page": f"{rng.randint(1, 900)}-{rng.randint(900, 1200)}",
            "source": "Crossref",
            "is-referenced-by-count": int(rng.expovariate(1 / 12)),
            "title": [] if rng.random() < 0.05 else [self.text(12).capitalize()],
            "prefix": doi.split("/")[0],
            "volume": str(rng.randint(1, 300)),
            "author": [self.name() for _ in range(1 + int(rng.expovariate(1 / 3)))],
            "member": str(n % 9000),
            "container-title": [journal],
            "language": "en",
            "link": [
                {
                    "URL": f"https://api.example.org/content/article/{doi}",
                    "content-type": "text/xml",
                    "content-version": "vor",
                    "intended-application": "text-mining",
                }
            ],
            "deposited": stamp,
            "score": 1,
            "resource": {"primary": {"URL": f"https://www.example.org/{doi}"}},
            "issued": date,
            "references-count": len(references),
            "URL": f"http://dx.doi.org/{doi}",
            "relation": {},
            "ISSN": [issn],
            "issn-type": [{"value": issn, "type": "print"}],
            "subject": [],
            "published": date,
        }
        if references:
            item["reference"] = references
        if rng.random() < 0.25:
            item["abstract"] = f"<jats:p>{self.text(180)}</jats:p>"
        return item


def write_part(path, lines):
    """Write one part. A line is a work (dict), text, or raw bytes."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wb", compresslevel=6) as handle:
        for line in lines:
            if isinstance(line, dict):
                line = json.dumps(line, ensure_ascii=False, separators=(",", ":"))
            if isinstance(line, str):
                line = line.encode("utf-8")
            handle.write(line + b"\n")
    return path


def write_folder(folder, parts, per_part=PER_PART, first=0, seed=0):
    """``parts`` parts of generated works, numbered from ``first``."""
    generator = Generator(seed=seed + first, corpus=max(parts * per_part, 1))
    for p in range(first, first + parts):
        write_part(
            Path(folder) / f"{p}.jsonl.gz",
            (generator.work(n) for n in range(p * per_part, (p + 1) * per_part)),
        )


if __name__ == "__main__":
    import sys

    write_folder(sys.argv[1], int(sys.argv[2]), first=int(sys.argv[3]))
