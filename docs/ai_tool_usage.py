#!/usr/bin/env python3
"""
Find the KiCad plugins and file-processing tools in a RepoRecon topic file and
detect whether Claude or Codex helped build them.

Steps:
1. Classify. Each repo's description is checked against keyword rules for
   software cues (plugin, script, CLI, MCP, converter...) and hardware cues
   (board, shield, buck converter...). When those disagree, the description's
   embedding decides: it is compared with a "software tool" query and with
   "hardware project" / "component library" queries using the same cached
   embeddings as rank.py (needs a local Ollama with nomic-embed-text; pass
   --no-embed to use the rules alone).

2. Detect AI assistance. For plugins/tools pushed since the AI coding agents
   appeared (--since, default 2025-02-24, the Claude Code launch), GitHub is
   queried in GraphQL batches for:
     Claude: CLAUDE.md, CLAUDE.local.md or .claude/ in the repo root; commits
             co-authored by or generated with Claude Code; commits by claude[bot].
     Codex:  AGENTS.md or .codex/ in the repo root; commits by the Codex
             connector bot; commits mentioning codex (e.g. merges of codex/
             branches).
   A description that names Claude or Codex also counts. Older repos are
   recorded as "None" without a query. Results are cached, so an interrupted
   run resumes where it stopped.

   AGENTS.md is the Codex convention, but other agents read it too, so the
   evidence column records which signal fired: filter it out if you want only
   unambiguous Codex use.

Output is a CSV, one row per plugin/tool:
    name,kind,last_modified,created,ai_tool,ai_first_seen,evidence,stars,url
ai_tool is Claude, Codex, Claude+Codex, None, or Unknown (repo unreachable).
ai_first_seen is the earliest AI-marked commit among the last 100 commits.

Example plot:
    df = pd.read_csv("kicad_ai_tools.csv", parse_dates=["last_modified"])
    df = df[df.ai_tool != "Unknown"]
    m = df.groupby([df.last_modified.dt.to_period("Q"), "ai_tool"]).size().unstack(fill_value=0)
    m.plot(kind="bar", stacked=True)

Usage:
    ./ai_tool_usage.py kicad.json -o kicad_ai_tools.csv
    (GitHub token from REPORECON_GITHUB_TOKEN or GITHUB_TOKEN.)
"""

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import Counter

import requests

I = re.I

# ---------------------------------------------------------------------------
# Step 1: classification
# ---------------------------------------------------------------------------

PLUGIN_RE = re.compile(r"\b(plug-?ins?|add-?ons?)\b", I)
PLUGIN_HW_RE = re.compile(r"\bplug-?in (board|module|card)s?\b", I)

SW_RE = re.compile(
    r"\b(scripts?|scripting|python (package|library|module|tool)s?|cli|command[- ]line|mcp"
    r"|software (utility|tool)|utilit(y|ies)|parsers?|exporters?|importers?|toolkit|toolchain"
    r"|api|github actions?|ci/cd|docker|automat(e|es|ed|ion|ing)"
    r"|(file|format|netlist|bom|gerber|footprint|symbol|schematic|library|pcb|step|3d model|svg|image)"
    r" (generator|converter|exporter|parser|viewer|tool)s?"
    r"|converts?|generates?|parses?|tools?|application|app|software|agent|program|service"
    r"|checker|linter|validator|renderer|viewer|pipeline|framework|sdk)\b",
    I,
)

HW_RE = re.compile(
    r"\b(boards?|shields?|breakouts?|keyboards?|hats?|modules?|power suppl(y|ies)"
    r"|(buck|boost|flyback|dc-?dc|ac-?dc|usb[- ]to[- ]\w+|level|voltage|serial) converters?"
    r"|(function|signal|clock|pulse|waveform|tone) generators?|amplifiers?|synth\w*|eurorack"
    r"|robots?|drones?|firmware|hardware|pcbs? (for|of)|kicad (project|files|design)"
    r"|schematics? and pcb|controller|sensor)\b",
    I,
)

LIB_RE = re.compile(
    r"\b(symbols?|footprints?|components?|parts?|3d models?)\b.{0,30}\blibrar(y|ies)\b"
    r"|\blibrar(y|ies) of (symbols|footprints|components|parts)",
    I,
)
LIB_TOOL_RE = re.compile(r"\b(generat|script|tool|utilit|convert|manag)", I)

SW_QUERY = (
    "A KiCad plugin, script, or software tool that reads, generates, converts "
    "or processes KiCad schematic, PCB, footprint or symbol files"
)
HW_QUERY = (
    "A hardware project: printed circuit board design files, schematics and "
    "PCB layout for an electronic device or board"
)
LIB_QUERY = "A collection of KiCad symbol and footprint component libraries"


def main_sentence(desc):
    """The description minus the trailing '(tag, tag, tag)' list."""
    first = (desc or "").split("\n")[0]
    return re.sub(r"\([^()]*\)\s*$", "", first)


def classify(desc, margin):
    """Return 'plugin', 'tool' or None. margin > 0 leans software, < 0 hardware."""
    text = main_sentence(desc)
    if PLUGIN_RE.search(text) and not PLUGIN_HW_RE.search(text):
        return "plugin"
    sw = len(SW_RE.findall(text))
    if sw == 0:
        return None
    hw = len(HW_RE.findall(text))
    if LIB_RE.search(text) and margin < 0.06 and not LIB_TOOL_RE.search(text):
        return None  # a symbol/footprint library, not a tool
    if hw == 0 and margin > -0.02:
        return "tool"
    if sw > hw and margin > 0.02:
        return "tool"
    if sw >= hw and margin > 0.06:
        return "tool"
    return None


def embedding_margins(repos, json_path):
    """Software-vs-hardware similarity margin for each repo, via rank.py's cache."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import numpy as np
    import rank

    cache = os.path.splitext(json_path)[0] + ".vec.npz"
    mat = rank.normalize(rank.embed_repos(repos, "description", rank.DEFAULT_MODEL, cache))
    q = lambda s: rank.normalize(rank.ollama_embed([s], rank.DEFAULT_MODEL))[0]
    sw = mat @ q(SW_QUERY)
    other = np.maximum(mat @ q(HW_QUERY), mat @ q(LIB_QUERY))
    return list(sw - other)


# ---------------------------------------------------------------------------
# Step 2: AI-assistance detection
# ---------------------------------------------------------------------------

CLAUDE_MSG_RE = re.compile(
    r"co-authored-by:\s*claude|generated with \[?claude code|claude\.(ai|com)/code", I
)
CODEX_MSG_RE = re.compile(r"\bcodex\b", I)
CLAUDE_LOGINS = {"claude", "claude[bot]"}
CODEX_LOGINS = {"chatgpt-codex-connector", "chatgpt-codex-connector[bot]"}
ROOT_FILES = {
    "claudeMd": ("CLAUDE.md", "Claude"),
    "claudeLocal": ("CLAUDE.local.md", "Claude"),
    "claudeDir": (".claude", "Claude"),
    "agentsMd": ("AGENTS.md", "Codex"),
    "codexDir": (".codex", "Codex"),
}

REPO_FRAGMENT = """
  {alias}: repository(owner: {owner}, name: {name}) {{
    {files}
    defaultBranchRef {{ target {{ ... on Commit {{ history(first: 100) {{ nodes {{
      message committedDate author {{ name user {{ login }} }}
    }} }} }} }} }}
  }}"""


def build_query(batch):
    parts = []
    for n, e in enumerate(batch):
        files = " ".join(
            f'{k}: object(expression: "HEAD:{path}") {{ __typename }}'
            for k, (path, _) in ROOT_FILES.items()
        )
        parts.append(
            REPO_FRAGMENT.format(
                alias=f"r{n}",
                owner=json.dumps(e["owner"]),
                name=json.dumps(e["repo"]),
                files=files,
            )
        )
    return "query {" + "".join(parts) + "\n  rateLimit { remaining resetAt }\n}"


def analyze_repo(data):
    """Turn one repository's GraphQL result into {'claude': [...], 'codex': [...], 'first': date}."""
    ev = {"Claude": [], "Codex": []}
    for key, (path, tool) in ROOT_FILES.items():
        if data.get(key):
            ev[tool].append(path)
    dates = []
    try:
        commits = data["defaultBranchRef"]["target"]["history"]["nodes"]
    except (TypeError, KeyError):
        commits = []
    hits = Counter()
    for c in commits:
        msg = c.get("message") or ""
        author = c.get("author") or {}
        login = ((author.get("user") or {}).get("login") or "").lower()
        name = (author.get("name") or "").lower()
        hit = None
        if CLAUDE_MSG_RE.search(msg) or login in CLAUDE_LOGINS or name == "claude":
            hit = "Claude"
            hits["Claude commits"] += 1
        if CODEX_MSG_RE.search(msg) or login in CODEX_LOGINS or name == "codex":
            hit = hit or "Codex"
            hits["Codex commits"] += 1
        if hit:
            dates.append(c.get("committedDate", "")[:10])
    for label, n in hits.items():
        ev[label.split()[0]].append(f"{n} {label}")
    return {"ev": ev, "first": min(dates) if dates else ""}


def graphql(session, query):
    """POST a GraphQL query, waiting out rate limits. Returns the JSON body."""
    for attempt in range(8):
        try:
            r = session.post("https://api.github.com/graphql", json={"query": query}, timeout=120)
        except requests.RequestException as err:
            print(f"  network error ({err}); retrying", file=sys.stderr)
            time.sleep(10 * (attempt + 1))
            continue
        if r.status_code == 200:
            body = r.json()
            rl = (body.get("data") or {}).get("rateLimit")
            if rl and rl["remaining"] < 50:
                wait_until_reset(rl["resetAt"])
            return body
        if r.status_code in (403, 429):
            reset = r.headers.get("x-ratelimit-reset")
            wait = max(int(reset) - time.time(), 0) + 5 if reset else int(r.headers.get("retry-after", 60))
            print(f"  rate limited; sleeping {wait:.0f}s", file=sys.stderr)
            time.sleep(wait)
            continue
        if r.status_code in (502, 503, 504):
            time.sleep(10 * (attempt + 1))
            continue
        r.raise_for_status()
    raise RuntimeError("GitHub GraphQL request kept failing")


def wait_until_reset(reset_at):
    from datetime import datetime

    reset = datetime.fromisoformat(reset_at.replace("Z", "+00:00")).timestamp()
    wait = max(reset - time.time(), 0) + 5
    print(f"  GraphQL budget low; sleeping {wait:.0f}s", file=sys.stderr)
    time.sleep(wait)


def fetch_batch(session, batch):
    """Query a batch of repos. On a failed batch, split it so one bad repo can't sink the rest."""
    body = graphql(session, build_query(batch))
    data = body.get("data") or {}
    if not data and len(batch) > 1:
        mid = len(batch) // 2
        return fetch_batch(session, batch[:mid]) + fetch_batch(session, batch[mid:])
    results = []
    for n, e in enumerate(batch):
        repo_data = data.get(f"r{n}")
        results.append(analyze_repo(repo_data) if repo_data else None)
    return results


def ai_label(ev):
    tools = [t for t in ("Claude", "Codex") if ev[t]]
    return "+".join(tools) if tools else "None"


# ---------------------------------------------------------------------------


def load_cache(path):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def save_cache(path, cache):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cache, f)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("json_file", help="RepoRecon topic file, e.g. kicad.json")
    ap.add_argument("-o", "--output", default="kicad_ai_tools.csv", help="CSV to write")
    ap.add_argument("--cache", help="GitHub results cache (default: <output>.cache.json)")
    ap.add_argument("--since", default="2025-02-24",
                    help="only query GitHub for repos pushed on/after this date (default: Claude Code launch)")
    ap.add_argument("--batch", type=int, default=10, help="repos per GraphQL query")
    ap.add_argument("--no-embed", action="store_true", help="classify with keyword rules only (no Ollama)")
    ap.add_argument("--no-github", action="store_true", help="skip GitHub; use descriptions and cache only")
    args = ap.parse_args()

    with open(args.json_file) as f:
        repos = json.load(f)
    print(f"{len(repos)} repos in {args.json_file}", file=sys.stderr)

    margins = [0.0] * len(repos) if args.no_embed else embedding_margins(repos, args.json_file)
    picked = []
    for e, m in zip(repos, margins):
        kind = classify(e.get("description"), m)
        if kind:
            picked.append((kind, e))
    print(f"{len(picked)} plugins/tools "
          f"({sum(k == 'plugin' for k, _ in picked)} plugins)", file=sys.stderr)

    cache_path = args.cache or os.path.splitext(args.output)[0] + ".cache.json"
    cache = load_cache(cache_path)

    def key(e):
        return f"{e['owner']}/{e['repo']}"

    todo = [
        e for _, e in picked
        if (e.get("pushed") or "") >= args.since
        and cache.get(key(e), {}).get("pushed") != e.get("pushed")
    ]
    if todo and not args.no_github:
        token = os.getenv("REPORECON_GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN")
        if not token:
            sys.exit("GraphQL needs a token: set REPORECON_GITHUB_TOKEN or GITHUB_TOKEN")
        session = requests.Session()
        session.headers["Authorization"] = f"bearer {token}"
        print(f"Querying GitHub for {len(todo)} repos...", file=sys.stderr)
        for i in range(0, len(todo), args.batch):
            batch = todo[i:i + args.batch]
            for e, res in zip(batch, fetch_batch(session, batch)):
                cache[key(e)] = {"pushed": e.get("pushed"), "result": res}
            save_cache(cache_path, cache)
            print(f"  {min(i + args.batch, len(todo))}/{len(todo)}", file=sys.stderr)

    rows = []
    for kind, e in picked:
        desc_ev = {
            "Claude": ["description"] if re.search(r"\bclaude\b", e.get("description") or "", I) else [],
            "Codex": ["description"] if re.search(r"\bcodex\b", e.get("description") or "", I) else [],
        }
        first = ""
        ai = None
        if (e.get("pushed") or "") >= args.since:
            entry = cache.get(key(e))
            if entry and entry["result"] is None:
                ai = "Unknown"
            elif entry:
                for t in ("Claude", "Codex"):
                    desc_ev[t] += entry["result"]["ev"][t]
                first = entry["result"]["first"]
            elif not any(desc_ev.values()):
                ai = "Unknown"  # not queried yet (--no-github)
        if any(desc_ev.values()) or ai is None:
            ai = ai_label(desc_ev)
        evidence = "; ".join(f"{t}: {', '.join(v)}" for t, v in desc_ev.items() if v)
        rows.append({
            "name": key(e),
            "kind": kind,
            "last_modified": (e.get("pushed") or "")[:10],
            "created": (e.get("created") or "")[:10],
            "ai_tool": ai,
            "ai_first_seen": first,
            "evidence": evidence,
            "stars": e.get("stars", 0),
            "url": e.get("url", ""),
        })
    rows.sort(key=lambda r: r["last_modified"])

    with open(args.output, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    print(f"Wrote {len(rows)} rows to {args.output}", file=sys.stderr)
    by_year = Counter((r["last_modified"][:4], r["ai_tool"]) for r in rows)
    tools = sorted({t for _, t in by_year})
    print("year  " + "  ".join(f"{t:>12}" for t in tools), file=sys.stderr)
    for y in sorted({y for y, _ in by_year}):
        print(f"{y}  " + "  ".join(f"{by_year[(y, t)]:>12}" for t in tools), file=sys.stderr)


if __name__ == "__main__":
    main()
