#!/usr/bin/env python3
"""Combine the synthetic impact factor plot and the citation network demo."""

import argparse
from pathlib import Path

import matplotlib.pyplot as plt

NETWORK = (
    Path(__file__).resolve().parent / "02_citation_network" / "citation_network.png"
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("impact_plot", type=Path, help="Synthetic impact factor plot")
    parser.add_argument("output", type=Path, help="Path for the combined image")
    args = parser.parse_args()

    fig, axes = plt.subplots(1, 2, figsize=(12, 5), layout="constrained")
    for ax, source in zip(axes, (args.impact_plot, NETWORK)):
        ax.imshow(plt.imread(source))
        ax.set_axis_off()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(args.output, dpi=160)
    plt.close(fig)


if __name__ == "__main__":
    main()
