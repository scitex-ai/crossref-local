#!/usr/bin/env python3
"""Calculate two-year citation ratios for fictional journals."""

import argparse
import json
from pathlib import Path

# Each row has a name, then article counts in the two preceding years, then
# their citation counts in each of two fictional snapshots of the same year.
JOURNALS = (
    ("Journal A", (20, 30), (40, 80), (30, 70)),
    ("Journal B", (8, 12), (60, 80), (50, 90)),
    ("Journal C", (15, 10), (45, 55), (50, 75)),
    ("Journal D", (30, 10), (35, 25), (30, 10)),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Path for the synthetic JSON data")
    output = parser.parse_args().output

    rows = [
        {
            "journal": name,
            "impact_factor": sum(citations) / sum(articles),
            "reference_impact_factor": sum(reference) / sum(articles),
        }
        for name, articles, citations, reference in JOURNALS
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
