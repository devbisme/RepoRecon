"""Stacked-bar PNG of AI / partial-AI / non-AI KiCad plugins by quarter last modified (from kicad_ai_tools.csv)."""

import sys

import matplotlib

matplotlib.use("Agg")  # No display needed; render straight to file.
import matplotlib.pyplot as plt
import pandas as pd

csv_path = sys.argv[1] if len(sys.argv) > 1 else "kicad_ai_tools.csv"
out_path = sys.argv[2] if len(sys.argv) > 2 else "plugins_ai_by_quarter.png"

# keep_default_na=False so the literal "None" in ai_tool isn't turned into NaN.
df = pd.read_csv(csv_path, parse_dates=["created", "last_modified"], keep_default_na=False)
plugins = df[df["kind"] == "plugin"]

# "Unknown" means the repo was unreachable, so AI use can't be determined; drop those.
n_unknown = (plugins["ai_tool"] == "Unknown").sum()
plugins = plugins[plugins["ai_tool"] != "Unknown"]
if n_unknown:
    print(f"Warning: excluded {n_unknown} plugins with unknown AI status.", file=sys.stderr)

# Partition by when Claude/Codex use was first seen relative to the repo's creation date:
#   AI:         first seen on or before creation (AI used from the start).
#   Partial-AI: first seen after creation (AI used only for later modifications).
#   Non-AI:     no Claude/Codex use detected.
# AI-flagged plugins with no ai_first_seen date can't be placed; they count as non-AI.
first_seen = pd.to_datetime(plugins["ai_first_seen"].replace("", None), errors="coerce")
uses_ai = plugins["ai_tool"] != "None"
n_no_date = (uses_ai & first_seen.isna()).sum()
if n_no_date:
    print(f"Warning: {n_no_date} AI-flagged plugins lack ai_first_seen; counted as non-AI.", file=sys.stderr)
CATEGORIES = ["Non-AI", "Partial-AI", "AI"]
category = pd.Series("Non-AI", index=plugins.index, name="category")
category[uses_ai & (first_seen <= plugins["created"])] = "AI"
category[uses_ai & (first_seen > plugins["created"])] = "Partial-AI"
print(category.value_counts().reindex(CATEGORIES).to_string(), file=sys.stderr)

quarter = plugins["last_modified"].dt.to_period("Q").rename("quarter")
counts = pd.crosstab(quarter, category)

# Fill empty quarters with zero so the time axis has no gaps.
all_quarters = pd.period_range(counts.index.min(), counts.index.max(), freq="Q")
counts = counts.reindex(all_quarters, fill_value=0)
counts = counts.reindex(columns=CATEGORIES, fill_value=0)
labels = counts.index.strftime("%Y-Q%q")

fig, ax = plt.subplots(figsize=(10, 10), dpi=100)  # 10in x 100dpi = 1000px square.
x = range(len(counts))
styles = {
    "Non-AI": ("#4C78A8", "Non-AI (no Claude / Codex)"),
    "Partial-AI": ("#FFBF79", "Partial-AI (Claude / Codex added after creation)"),
    "AI": ("#F58518", "AI (Claude / Codex from creation)"),
}
bottom = pd.Series(0, index=counts.index)
for cat in CATEGORIES:
    color, label = styles[cat]
    ax.bar(x, counts[cat], bottom=bottom, color=color, width=0.85, label=label)
    bottom += counts[cat]

# Label only Q1 of each year to keep the x-axis readable.
q1 = [i for i, p in enumerate(counts.index) if p.quarter == 1]
ax.set_xticks(q1)
ax.set_xticklabels([labels[i] for i in q1], rotation=45, ha="right")

ax.set_xlabel("Quarter last modified")
ax.set_ylabel("Plugins")
ax.set_title(f"KiCad plugins by quarter last modified: AI, partial-AI, non-AI (n={len(plugins)})")
ax.legend(loc="upper left", frameon=False)
ax.grid(axis="y", alpha=0.3)
ax.set_axisbelow(True)
for side in ("top", "right"):
    ax.spines[side].set_visible(False)

fig.tight_layout()
fig.savefig(out_path)  # No bbox_inches="tight", which would change the pixel size.
print(f"Wrote {out_path}")
print(counts.tail(8).to_string())
