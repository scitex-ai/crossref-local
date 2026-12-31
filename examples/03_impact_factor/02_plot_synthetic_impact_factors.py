#!/usr/bin/env python3
"""Plot a comparison of two fictional citation snapshots."""

import argparse
import json
from pathlib import Path

import matplotlib.pyplot as plt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "input", type=Path, help="JSON from 01_synthetic_impact_factors.py"
    )
    parser.add_argument("output", type=Path, help="Path for the comparison image")
    args = parser.parse_args()

    rows = json.loads(args.input.read_text(encoding="utf-8"))
    reference = [row["reference_impact_factor"] for row in rows]
    calculated = [row["impact_factor"] for row in rows]
    limit = max(*reference, *calculated) * 1.15

    fig, ax = plt.subplots(figsize=(6, 5), layout="constrained")
    ax.scatter(reference, calculated)
    for row, x, y in zip(rows, reference, calculated):
        ax.annotate(row["journal"], (x, y), xytext=(5, 5), textcoords="offset points")
    ax.plot([0, limit], [0, limit], "--", color="gray", linewidth=1)
    ax.set(
        xlim=(0, limit),
        ylim=(0, limit),
        xlabel="Reference citations per article",
        ylabel="Calculated citations per article",
        title="Impact factor comparison (synthetic data)",
        aspect="equal",
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(args.output, dpi=160)
    plt.close(fig)


if __name__ == "__main__":
    main()
