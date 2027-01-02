#!/usr/bin/env python3
"""Histogram PNG: how many owners have how many repos in a RepoRecon topic file.

Usage: ./plot_repos_per_author.py [kicad.json] [kicad_repos_per_author.png]
"""

import json
import sys
from collections import Counter

import matplotlib

matplotlib.use("Agg")  # No display needed; render straight to file.
import matplotlib.pyplot as plt

src = sys.argv[1] if len(sys.argv) > 1 else "kicad.json"
out = sys.argv[2] if len(sys.argv) > 2 else "kicad_repos_per_author.png"
EDGES = [1, 5, 10, 20, 50, 100, 500, 1000]  # inclusive upper edge of each bin

with open(src) as f:
    # A set, because a deleted and recreated repo appears under two GitHub IDs.
    repos = {(e["owner"].lower(), e["repo"].lower()) for e in json.load(f)}
per_owner = Counter(owner for owner, _ in repos)

labels, counts, low = [], [], 1
for high in EDGES + [float("inf")]:
    labels.append("1" if high == 1 else f">{low - 1}" if high == float("inf") else f"{low}–{high}")
    counts.append(sum(low <= n <= high for n in per_owner.values()))
    low = high + 1
assert sum(counts) == len(per_owner)

INK, MUTED, GRID, SURFACE, BLUE = "#0b0b0b", "#52514e", "#e1e0d9", "#fcfcfb", "#2a78d6"
fig, ax = plt.subplots(figsize=(10, 6), dpi=130, facecolor=SURFACE)
ax.set_facecolor(SURFACE)
ax.bar(labels, counts, width=0.62, color=BLUE, zorder=2)
ax.set_yscale("log")
ax.set_ylim(0.8, max(counts) * 3)
ax.yaxis.set_major_formatter(lambda v, _: f"{v:,.0f}" if v >= 1 else "")
ax.minorticks_off()
for x, n in enumerate(counts):
    ax.annotate(f"{n:,}", (x, max(n, 0.8)), xytext=(0, 5), textcoords="offset points",
                ha="center", color=INK, fontsize=11)
ax.grid(axis="y", color=GRID, linewidth=0.8, zorder=0)
ax.tick_params(length=0, colors=MUTED, labelsize=10.5)
for side in ("top", "right", "left"):
    ax.spines[side].set_visible(False)
ax.spines["bottom"].set_color("#c3c2b7")
ax.set_xlabel("KiCad-related repos per author", color=MUTED, fontsize=11, labelpad=8)
ax.set_ylabel("Authors (log scale)", color=MUTED, fontsize=11)
ax.set_title(f"{counts[0] / len(per_owner):.0%} of KiCad repo authors have just one",
             loc="left", color=INK, fontsize=15, fontweight="bold", pad=28)
ax.text(0, 1.035, f"{len(per_owner):,} GitHub owners, {len(repos):,} distinct repos in {src}",
        transform=ax.transAxes, color=MUTED, fontsize=10.5)
fig.tight_layout()
fig.savefig(out, facecolor=SURFACE)
for label, n in zip(labels, counts):
    print(f"{label:>9} {n:7,}")
