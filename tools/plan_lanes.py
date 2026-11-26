#!/usr/bin/env python3
"""Phase 1: turn the lane plan into tools/lanes.json and wiki/_meta/lanes.md (script, no LLM).

Usage: python3 tools/plan_lanes.py [tools/lanes-plan.json]

tools/lanes-plan.json (written in Phase 1, see docs/phase1-prompt.md) is a list of lanes in order:
  [{"id": "agentic-coding", "name": "Coding agents & developer tooling", "track": "Agentic Engineering & Tooling",
    "scope": "How developers work with coding agents ...", "talks": ["talk-slug", ...]}, ...]
- "talks" is the ingest order within the lane: broad talks first, so they set the frame.
- Every talk of tools/talks.json must be in exactly one lane, except keynotes (tools/events.json), which are
  ingested last, with the overview.
- Lane ids are short kebab-case; concept/entity pages use them as `home_lane` (owner) in wiki/_meta/vocabulary.md.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
plan_file = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "tools/lanes-plan.json"
plan = json.loads(plan_file.read_text())
talks = {t["slug"]: t for t in json.loads((ROOT / "tools/talks.json").read_text())}
cfg = json.loads((ROOT / "tools/events.json").read_text())
keynotes = {k for e in cfg["events"] for k in e.get("keynotes", [])}

errors, seen = [], {}
for lane in plan:
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", lane.get("id", "")):
        errors.append(f"bad lane id {lane.get('id')!r} (short kebab-case)")
    for s in lane.get("talks", []):
        if s not in talks:
            errors.append(f"{lane['id']}: unknown talk {s}")
        elif s in keynotes:
            errors.append(f"{lane['id']}: {s} is a keynote (keynotes are not in lanes)")
        elif s in seen:
            errors.append(f"{s} is in both {seen[s]} and {lane['id']}")
        seen[s] = lane["id"]
if len({l["id"] for l in plan}) != len(plan):
    errors.append("duplicate lane ids")
missing = set(talks) - set(seen) - keynotes
if missing:
    errors.append(f"{len(missing)} talks in no lane: {sorted(missing)}")
if errors:
    sys.exit("\n".join(errors))

out = ["---", "type: meta", f'summary: "The {len(plan)} ingest lanes, their scope and the ordered list of talks each one ingests"',
       "tags: [meta, lanes]", "---", "# Lanes", "",
       "Talks are ingested by **lane** (a topic). Within a lane, talks are ingested **in the order below** (broad talks first, "
       "so they set the frame). Each concept/entity page is owned by one lane (`home_lane` in [[vocabulary]]). "
       + (f"Keynotes ({', '.join(f'[[{k}]]' for k in sorted(keynotes))}) are ingested last, with the overview." if keynotes else ""),
       "", "| lane | name | talks |", "|---|---|---|"]
body = []
for lane in plan:
    out.append(f"| `{lane['id']}` | {lane['name']} | {len(lane['talks'])} |")
    body += ["", f"## `{lane['id']}` — {lane['name']}", "", f"**Track:** {lane.get('track', 'n/a')} · **Scope:** {lane.get('scope', '')}", "",
             f"Log: `wiki/_meta/log-{lane['id']}.md` · New concepts: `wiki/_meta/new-concepts-{lane['id']}.md`", ""]
    for i, s in enumerate(lane["talks"], 1):
        t = talks[s]
        body.append(f"{i}. [[{s}]] — {t['title']} ({t['session_type']}, {t['duration_s'] // 60} min; "
                    f"{', '.join(p['name'] for p in t['speakers'])})")
(ROOT / "wiki/_meta/lanes.md").write_text("\n".join(out + body) + "\n")
(ROOT / "tools/lanes.json").write_text(json.dumps({l["id"]: l["talks"] for l in plan}, indent=1))
print(f"{len(plan)} lanes, {len(seen)} talks: " + ", ".join(f"{l['id']}={len(l['talks'])}" for l in plan))
