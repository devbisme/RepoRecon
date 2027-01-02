#!/usr/bin/env python3
"""
Scan EVERY repo in a RepoRecon topic file for traces of AI coding assistants.

Two separable steps:
  fetch     GitHub GraphQL -> <topic>_ai_usage.raw.jsonl, one line per repo holding
            the raw evidence: root file names, commit lines that name an AI tool,
            and README lines that name one. Resumable; only new/re-pushed repos are
            queried on later runs.
  classify  raw evidence -> <topic>_ai_usage.csv plus a summary. Rules can be
            changed and rerun with --no-fetch, without touching GitHub.

What counts as evidence:
  files     agent config in the repo root (CLAUDE.md, .codex/, .cursor/, ...)
  commits   AI authors, co-author trailers and "generated with" lines, among the
            default branch's commits since 2021-06 (up to --max-commits)
  readme    statements such as "written with ChatGPT". A README that only mentions
            an AI (e.g. an MCP server *for* Claude) does not count.
AGENTS.md is read by many agents, so alone it counts as "Unspecified agent", not Codex.

LIMIT: this finds AI use that left a trace. "No evidence" does not mean human-made.

Usage:  ./ai_usage_scan.py kicad.json [--no-fetch] [--limit N]
Token:  REPORECON_GITHUB_TOKEN, GITHUB_TOKEN, or `gh auth token`.
"""

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests

I = re.I
AI_ERA = "2021-06-01"  # GitHub Copilot preview: 2021-06-29

# --------------------------------------------------------------------- fetch

# Deliberately broad: selects lines worth keeping, decides nothing.
MENTION_RE = re.compile(
    r"claude|anthropic|codex|openai|chat-?gpt|\bgpt-?\d|copilot|cursor|gemini|\bjules\b|aider|devin"
    r"|windsurf|codeium|\bcline\b|\broo\b|\bkiro\b|junie|opencode|\bamp\b|ampcode|lovable|replit|\bbolt\b"
    r"|\bgrok\b|deepseek|\bqwen|\bkimi\b|\bglm-?\d|mistral|llama|antigravity|factory-droid|\bwarp\b"
    r"|openhands|\bmanus\b|perplexity|tabnine|\bv0\b|\bllms?\b|vibe[- ]?cod|\bai\b|flux\.ai|\bgoose\b|augment",
    I,
)
README_NAMES = {"rm": "README.md", "rl": "readme.md", "rc": "Readme.md"}

FRAGMENT = """
%(alias)s: repository(owner: %(owner)s, name: %(name)s) {
  root: object(expression: "HEAD:") { ... on Tree { entries { name } } }
  cop: object(expression: "HEAD:.github/copilot-instructions.md") { __typename }
  %(readmes)s
  defaultBranchRef { target { ... on Commit { history(first: 100, since: "%(since)sT00:00:00Z"%(after)s) {
    totalCount pageInfo { hasNextPage endCursor }
    nodes { message committedDate author { name email user { login } } }
  } } } }
}"""


def fragment(alias, e, after=None):
    return FRAGMENT % {
        "alias": alias, "owner": json.dumps(e["owner"]), "name": json.dumps(e["repo"]),
        "since": AI_ERA, "after": f", after: {json.dumps(after)}" if after else "",
        "readmes": "" if after else " ".join(
            f'{k}: object(expression: "HEAD:{p}") {{ ... on Blob {{ text }} }}' for k, p in README_NAMES.items()),
    }


class GitHub:
    """GraphQL client whose threads all pause together when rate limited."""

    def __init__(self, token):
        self.headers = {"Authorization": f"bearer {token}"}
        self.local = threading.local()
        self.resume_at = 0.0

    def pause(self, secs, why):
        if time.time() + secs > self.resume_at + 5:
            print(f"  {why}; pausing {secs:.0f}s", file=sys.stderr, flush=True)
        self.resume_at = max(self.resume_at, time.time() + secs)

    def post(self, query):
        """Return the response body, or None if GitHub keeps failing on this query."""
        if not hasattr(self.local, "s"):
            self.local.s = requests.Session()
            self.local.s.headers.update(self.headers)
        failures = 0
        while failures < 3:
            time.sleep(max(0, self.resume_at - time.time()))
            try:
                r = self.local.s.post("https://api.github.com/graphql", json={"query": query}, timeout=60)
                body = r.json() if r.status_code == 200 else {}
            except (requests.RequestException, ValueError):
                failures += 1
                time.sleep(3 * failures)
                continue
            if r.status_code == 401:
                raise SystemExit("GitHub rejected the token")
            limited = any(x.get("type") in ("RATE_LIMITED", "RATE_LIMIT") for x in body.get("errors") or [])
            if r.status_code in (403, 429) or limited:
                if r.headers.get("x-ratelimit-remaining") == "0":
                    wait = max(int(r.headers["x-ratelimit-reset"]) - time.time(), 0) + 5
                else:
                    wait = int(r.headers.get("retry-after", 60))
                self.pause(wait, "rate limited")
                continue  # not a failure of this query
            if r.status_code == 200:
                rl = (body.get("data") or {}).get("rateLimit")
                if rl and rl["remaining"] < 30:
                    reset = datetime.fromisoformat(rl["resetAt"].replace("Z", "+00:00")).timestamp()
                    self.pause(max(reset - time.time(), 0) + 5, "GraphQL budget spent")
                return body
            failures += 1
            time.sleep(3 * failures)
        return None


def commit_lines(nodes):
    """Lines of each commit that name an AI tool, as [date, line]; authors as 'author: ...'."""
    out = []
    for c in nodes:
        a = c.get("author") or {}
        who = f"author: {a.get('name')} <{a.get('email')}> @{(a.get('user') or {}).get('login') or ''}"
        for line in [who] + (c.get("message") or "").splitlines():
            if MENTION_RE.search(line):
                out.append([c["committedDate"][:10], line.strip()[:300]])
    return out


def extract(e, d):
    hist = ((d.get("defaultBranchRef") or {}).get("target") or {}).get("history") or {}
    nodes = hist.get("nodes") or []
    readme = next((d[k]["text"] for k in README_NAMES if (d.get(k) or {}).get("text")), "")
    page = hist.get("pageInfo") or {}
    return {
        "key": f"{e['owner']}/{e['repo']}", "pushed": e.get("pushed"), "status": "ok",
        "root": [x["name"] for x in (d.get("root") or {}).get("entries") or []],
        "copilot_md": bool(d.get("cop")),
        "commits": commit_lines(nodes), "seen": len(nodes), "total": hist.get("totalCount", 0),
        "readme": [l.strip()[:600] for l in readme.splitlines() if MENTION_RE.search(l)][:60],
        "cursor": page.get("endCursor") if page.get("hasNextPage") else None,
    }


def fetch(gh, batch):
    """Fetch a batch, splitting on failure so that one huge repo can't sink the rest."""
    q = "query {" + "".join(fragment(f"r{i}", e) for i, e in enumerate(batch)) + "\nrateLimit{remaining resetAt}}"
    body = gh.post(q) or {}
    data = body.get("data") or {}
    errs = {}
    for x in body.get("errors") or []:
        path = x.get("path") or [None]
        errs.setdefault(path[0], set()).add(x.get("type"))
    done, retry = [], []
    for i, e in enumerate(batch):
        d, err = data.get(f"r{i}"), errs.get(f"r{i}", set())
        if d and not err:
            done.append(extract(e, d))
        elif not d and "NOT_FOUND" in err:
            done.append({"key": f"{e['owner']}/{e['repo']}", "pushed": e.get("pushed"), "status": "gone"})
        elif len(batch) == 1:
            kinds = ",".join(sorted(map(str, err))) or "no response"
            done.append({"key": f"{e['owner']}/{e['repo']}", "pushed": e.get("pushed"), "status": f"error: {kinds}"})
        else:
            retry.append(e)
    if retry:
        mid = (len(retry) + 1) // 2
        for part in (retry[:mid], retry[mid:]):
            if part:
                done += fetch(gh, part)
    return done


def fetch_older(gh, e, rec, max_commits):
    """Page back through history until Claude or Codex turns up or max_commits is reached."""
    while rec.get("cursor") and rec["seen"] < max_commits and not {"Claude", "Codex"} & set(classify(rec)):
        body = gh.post("query {" + fragment("r0", e, rec["cursor"]) + "\nrateLimit{remaining resetAt}}") or {}
        try:
            hist = body["data"]["r0"]["defaultBranchRef"]["target"]["history"]
            nodes = hist["nodes"]
        except (KeyError, TypeError):
            break
        rec["commits"] += commit_lines(nodes)
        rec["seen"] += len(nodes)
        rec["cursor"] = hist["pageInfo"]["endCursor"] if hist["pageInfo"]["hasNextPage"] else None
    return rec


# ------------------------------------------------------------------ classify

FILE_TOOLS = {
    "claude.md": "Claude", "claude.local.md": "Claude", ".claude": "Claude", ".claudeignore": "Claude",
    ".claude-plugin": "Claude", ".codex": "Codex", "codex.md": "Codex",
    ".cursor": "Cursor", ".cursorrules": "Cursor", ".cursorignore": "Cursor",
    "gemini.md": "Gemini", ".gemini": "Gemini", ".windsurf": "Windsurf", ".windsurfrules": "Windsurf",
    ".clinerules": "Cline", ".roo": "Roo", ".roomodes": "Roo", ".kiro": "Kiro", ".junie": "Junie",
    ".trae": "Trae", ".qwen": "Qwen", "qwen.md": "Qwen", ".opencode": "opencode", "opencode.json": "opencode",
    ".augment": "Augment", ".aider.conf.yml": "Aider", ".aider.chat.history.md": "Aider",
    ".aiderignore": "Aider", ".goosehints": "Goose", ".antigravity": "Antigravity", ".factory": "Factory",
    "agents.md": "Unspecified agent", ".agents": "Unspecified agent", ".agent": "Unspecified agent",
}

# Tool -> what identifies it in a commit's author or co-author field.
IDENTITY = {
    # Claude, Kimi etc. are also people's names, so require the whole name, a model/product word, or the vendor.
    "Claude": r"@anthropic\.com|@claude(\[bot\])?$|(:|by|with|via|using)\W*claude\W*($|<|\(|https?:|code|ai\b|agent|bot"
              r"|opus|sonnet|haiku|fable|mythos|\d|desktop|cowork|cli\b|web\b|assistant|anthropic|for\b|in\b|and\b)",
    "Codex": r"\bcodex\b|@openai\.com",
    "Copilot": r"\bcopilot\b",
    "Cursor": r"\bcursor ?(agent|bot)?\b.*(@cursor|cursor\.(com|sh))|cursoragent|cursor\[bot\]",
    "Gemini": r"gemini[- ](cli|code|\d)|gemini\b.*@google|gemini-code-assist",
    "Jules": r"google-labs-jules",
    "Aider": r"\baider\b",
    "Devin": r"devin-ai|devin ai",
    "Windsurf": r"\bwindsurf\b|codeium",
    "opencode": r"opencode",
    "Amp": r"ampcode",
    "Lovable": r"lovable-dev|lovable\.dev|gpt-engineer-app",
    "Replit": r"replit-agent|replit agent",
    "ChatGPT": r"chat-?gpt(?!-codex)|\bgpt-?[345]",
    "Other LLM": r"\b(grok|deepseek|qwen|kimi[- ](k\d|code|ai|cli)|glm-?\d|openhands|factory-droid|antigravity|junie"
                 r"|kiro[- ]?(agent|ai)|manus[- ]?(ai|agent)|heypcb)\b",
}
IDENTITY = {k: re.compile(v, I) for k, v in IDENTITY.items()}

ATTRIB_RE = re.compile(r"^\W*(author:|co-?authored-by:|assisted-by:|generated-by:|(generated|created|made|built|written)"
                       r" (with|by|using|via)\b)", I)
# Free-text commit signals specific enough to stand without an attribution prefix.
TEXT_SIGNALS = [
    ("Claude", re.compile(r"claude\.(ai|com)/code|claude-session:|merge .*\bclaude/"
                          r"|\b(add|create|update|revise)\w*\b.{0,30}\bclaude\.md\b", I)),
    ("Codex", re.compile(r"merge .*\bcodex/|chatgpt\.com/codex", I)),
    ("Copilot", re.compile(r"merge .*\bcopilot/", I)),
    ("Cursor", re.compile(r"merge .*\bcursor/", I)),
    ("Devin", re.compile(r"merge .*\bdevin/", I)),
]

NAMES = {
    "Claude": r"claude", "Codex": r"codex", "Copilot": r"copilot", "Cursor": r"cursor", "Gemini": r"gemini",
    "ChatGPT": r"chat-?gpt|gpt-?[345][\w.]*", "Other LLM": r"grok|deepseek|qwen|windsurf|antigravity|lovable|flux\.ai",
    "Unspecified AI": r"ai|llms?|artificial intelligence",
}
MADE = (r"(?:(?:re)?written|coded|generated|created|developed|built|made|designed|implemented|authored|drafted|"
        r"programmed|assisted|vibe[- ]?coded|co-?authored|produced|translated)")
# "<made> [adverb] with [the help of] X", allowing a short list before X ("with Claude and Codex").
README_RES = {
    t: re.compile(rf"\b{MADE}\b(?: \w+){{0,3}}? (?:with|by|using|via|through)\b"
                  rf"(?: (?:the )?(?:help|assistance|aid|support|use) (?:of|from))?"
                  rf"[ *_\[`\"']*(?:[\w.'’\[\]`*/()+-]+,? ){{0,4}}?[*_\[`\"']*(?:{n})\b(?!-)", I)
    for t, n in NAMES.items()
}
# Unnamed AI needs a statement about this repo's contents; "AI-assisted workflows" alone may be a product feature.
THING = (r"(?:code|firmware|software|scripts?|program|project|repo(?:sitory)?|readme|documentation|docs|schematics?|pcb"
         r"|design|files?|plugin|images?|text|content|development|experiment)")
VIBE_RE = re.compile(
    r"\bvibe[- ]?coded\b"
    r"|\b(?:is|are|was|were|been|being|mostly|largely|entirely|fully|partly|partially|100%) (?:\w+ )?ai[- ](?:generated|assisted|written|made)\b"
    rf"|\b(?:this|the) (?:\w+ ){{0,2}}{THING} (?:\w+ ){{1,3}}(?:ai[- ](?:generated|assisted|written)|vibe[- ]?cod)"
    rf"|^\W*(?:note\W+|warning\W+|disclaimer\W+)?ai[- ](?:generated|written) {THING}\b", I)
NEGATED_RE = re.compile(r"\b(no|not|never|without|isn't|wasn't|non)\b[^.]{0,40}$", I)
# The README describes what users can make with the tool, not how the repo was made.
ABOUT_USER_RE = re.compile(r"\b(you|your|can be|could be|let|lets|allow|allows|enable|enables|if|support|supports)\b", I)


def readme_tools(line):
    found = set()
    for sentence in re.split(r"(?<=[.!?])\s+", line):
        if ABOUT_USER_RE.search(sentence):
            continue
        for tool, rx in list(README_RES.items()) + [("Unspecified AI", VIBE_RE)]:
            m = rx.search(sentence)
            if m and not NEGATED_RE.search(sentence[:m.start()]):
                found.add(tool)
    if "Unspecified AI" in found:  # "made with help from AI (Claude)": credit the named tool
        named = {t for t in ("Claude", "Codex") if re.search(rf"\b{NAMES[t]}\b", line, I)}
        found = (found - {"Unspecified AI"}) | named if named else found
    return found


def classify(rec):
    """Return {tool: [evidence, ...]} for one raw record."""
    ev = {}
    add = lambda tool, what: ev.setdefault(tool, []).append(what)
    for name in rec.get("root", []):
        if name.lower() in FILE_TOOLS:
            add(FILE_TOOLS[name.lower()], f"file {name}")
    if rec.get("copilot_md"):
        add("Copilot", "file .github/copilot-instructions.md")
    hits, first = Counter(), {}
    for date, line in rec.get("commits", []):
        if date < AI_ERA:
            continue
        if re.match(r"author: claude <(?!.*(anthropic|claude\.(ai|com)|\[bot\]|@claude$))", line, I):
            continue  # a person named Claude
        tools = {t for t, rx in TEXT_SIGNALS if rx.search(line)}
        if ATTRIB_RE.search(line):
            tools |= {t for t, rx in IDENTITY.items() if rx.search(line)}
        elif not tools:
            tools = readme_tools(line) - {"Unspecified AI"}  # e.g. "rewritten with Gemini"
        for t in tools:
            hits[t] += 1
            first[t] = min(date, first.get(t, date))
    for t, n in hits.items():
        add(t, f"{n} commit lines from {first[t]}")
    for line in rec.get("readme", []):
        for t in readme_tools(line):
            add(t, "readme: " + line[:160])
    return ev


def bucket(ev):
    c, x = "Claude" in ev, "Codex" in ev
    return "Claude+Codex" if c and x else "Claude" if c else "Codex" if x else "Other AI" if ev else "No evidence"


# ---------------------------------------------------------------------- main


def get_token():
    for var in ("REPORECON_GITHUB_TOKEN", "GITHUB_TOKEN"):
        if os.getenv(var):
            return os.environ[var]
    return subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True).stdout.strip()


def load_raw(path):
    raw = {}
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue  # line cut short by an interrupted run
                raw[r["key"]] = r
    return raw


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("json_file")
    ap.add_argument("--raw", help="raw evidence cache (default: <topic>_ai_usage.raw.jsonl)")
    ap.add_argument("-o", "--output", help="CSV (default: <topic>_ai_usage.csv)")
    ap.add_argument("--no-fetch", action="store_true", help="only reclassify the cached evidence")
    ap.add_argument("--limit", type=int, help="scan an evenly spaced sample of N repos")
    ap.add_argument("--batch", type=int, default=20, help="repos per query")
    ap.add_argument("--workers", type=int, default=20)
    ap.add_argument("--max-commits", type=int, default=1000, help="how far back to look for Claude/Codex")
    args = ap.parse_args()
    base = os.path.splitext(args.json_file)[0] + "_ai_usage"
    raw_path, out_path = args.raw or base + ".raw.jsonl", args.output or base + ".csv"

    with open(args.json_file) as f:
        entries = json.load(f)
    repos = {}
    for e in entries:  # the topic file lists some repos twice; keep the latest push
        k = f"{e['owner']}/{e['repo']}"
        if k not in repos or (e.get("pushed") or "") > (repos[k].get("pushed") or ""):
            repos[k] = e
    print(f"{len(entries)} entries, {len(repos)} distinct repos", file=sys.stderr)
    if args.limit:
        keys = list(repos)
        repos = {k: repos[k] for k in keys[:: max(1, len(keys) // args.limit)][: args.limit]}

    raw = load_raw(raw_path)
    if not args.no_fetch:
        def stale(k):
            r = raw.get(k)
            return not r or r["pushed"] != repos[k].get("pushed") or r["status"].startswith("error")

        todo = [repos[k] for k in repos if stale(k)]
        # Deep histories whose paging stopped early (interrupted, or the rules have since changed).
        deep = [] if args.limit else [
            k for k in repos if not stale(k) and raw[k].get("cursor") and raw[k]["seen"] < args.max_commits
            and not {"Claude", "Codex"} & set(classify(raw[k]))]
        print(f"querying {len(todo)} repos", file=sys.stderr, flush=True)
        gh, t0, n = GitHub(get_token()), time.time(), 0

        def work(batch):
            by_key = {f"{e['owner']}/{e['repo']}": e for e in batch}
            return [fetch_older(gh, by_key[r["key"]], r, args.max_commits) for r in fetch(gh, batch)]

        batches = [todo[i:i + args.batch] for i in range(0, len(todo), args.batch)]
        older = lambda k: [fetch_older(gh, repos[k], raw[k], args.max_commits)]
        with open(raw_path, "a") as f, ThreadPoolExecutor(args.workers) as pool:
            for j, fut in enumerate(as_completed(
                    [pool.submit(work, b) for b in batches] + [pool.submit(older, k) for k in deep]), 1):
                for r in fut.result():
                    raw[r["key"]] = r
                    f.write(json.dumps(r) + "\n")
                    n += 1
                f.flush()
                if j % 50 == 0 or j == len(batches) + len(deep):
                    print(f"  {n}/{len(todo) + len(deep)}  {time.time() - t0:.0f}s", file=sys.stderr, flush=True)

    totals, tools, by_year, other_only = Counter(), Counter(), {}, Counter()
    with open(out_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow("name category tools evidence created last_modified commits_checked commits_total stars url".split())
        for k, e in repos.items():
            r = raw.get(k)
            ok = r and r["status"] == "ok"
            ev = classify(r) if ok else {}
            cat = bucket(ev) if ok else "Unknown"
            totals[cat] += 1
            tools.update(ev.keys())
            if cat == "Other AI":
                other_only.update(ev.keys())
            by_year.setdefault((e.get("created") or "?")[:4], Counter())[cat] += 1
            w.writerow([k, cat, "+".join(sorted(ev)), " | ".join(f"{t}: {'; '.join(v[:4])}" for t, v in ev.items()),
                        (e.get("created") or "")[:10], (e.get("pushed") or "")[:10],
                        r.get("seen", "") if ok else "", r.get("total", "") if ok else "", e.get("stars", 0), e["url"]])

    print(f"\n{len(repos)} repos -> {out_path}")
    for cat, n in totals.most_common():
        print(f"  {cat:14}{n:7}  {n / len(repos):6.1%}")
    print("\nRepos showing each tool (a repo can show several):", dict(tools.most_common()))
    print("Within 'Other AI':", dict(other_only.most_common()))
    cats = ["Claude", "Codex", "Claude+Codex", "Other AI", "No evidence", "Unknown"]
    print("\ncreated " + "".join(f"{c:>14}" for c in cats))
    for y in sorted(by_year):
        print(f"{y:8}" + "".join(f"{by_year[y][c]:14}" for c in cats))


if __name__ == "__main__":
    main()
