#!/usr/bin/env python3
"""Phase 1: validate vocabulary.md and create stub pages for entries that don't have a page yet. No LLM."""
import json, sys
from wikilib import ROOT, WIKI, LANES, parse_vocabulary, yq

if not LANES:
    sys.exit("No lanes yet: write tools/lanes-plan.json and run tools/plan_lanes.py first (Phase 1).")
vocab = parse_vocabulary()
slugs = [v["slug"] for v in vocab]
errors = []
dups = {s for s in slugs if slugs.count(s) > 1}
if dups: errors.append(f"duplicate slugs: {dups}")
talks = {t["slug"] for t in json.load(open(ROOT / "tools/talks.json"))}
others = talks | {p.stem for p in (WIKI / "people").glob("*.md")} | {p.stem for p in (WIKI / "tracks").glob("*.md")} | {"index", "overview", "log", "vocabulary", "lanes"}
for v in vocab:
    if v["home_lane"] not in LANES: errors.append(f"{v['slug']}: bad lane {v['home_lane']}")
    if v["parent"] and v["parent"] not in slugs: errors.append(f"{v['slug']}: unknown parent {v['parent']}")
    if v["slug"] in others: errors.append(f"{v['slug']}: collides with a talk/person/track slug")
seen = {}
for v in vocab:
    for a in [v["name"]] + v["aliases"]:
        k = a.lower()
        if k in seen and seen[k] != v["slug"]:
            errors.append(f"alias '{a}' on both {seen[k]} and {v['slug']}")
        seen[k] = v["slug"]
if errors:
    print("\n".join(errors)); sys.exit(1)

children = {}
for v in vocab:
    if v["parent"]: children.setdefault(v["parent"], []).append(v["slug"])
created = 0
for v in vocab:
    d = WIKI / ("concepts" if v["type"] == "concept" else "entities")
    p = d / f"{v['slug']}.md"
    if p.exists():
        continue
    aliases = [v["name"]] + [a for a in v["aliases"] if a != v["name"]]
    related = ([f"[[{v['parent']}]] (parent)"] if v["parent"] else []) + [f"[[{c}]]" for c in children.get(v["slug"], [])]
    lines = ["---", f"type: {v['type']}", f"summary: {yq(v['definition'])}", f"tags: [{v['type']}, {v['home_lane']}]",
             "aliases: [" + ", ".join(yq(a) for a in aliases) + "]", f"home_lane: {v['home_lane']}", "source_count: 0"]
    if v["parent"]: lines.append(f'parent: "[[{v["parent"]}]]"')
    lines += ["---", "", f"# {v['name']}", "", v["definition"], "", "## What the talks say", "",
              "_No sources yet._", "", "## Practical guidance", "", "_No sources yet._", "", "## Sources", "", "_None yet._", "",
              "## Related", ""] + ([f"- {r}" for r in related] or ["- [[vocabulary]]"])
    p.write_text("\n".join(lines) + "\n"); created += 1
from collections import Counter
print(f"entries={len(vocab)} created={created}")
print("by type:", dict(Counter(v['type'] for v in vocab)))
print("by lane:", dict(Counter(v['home_lane'] for v in vocab)))
print("by lane x type:", dict(Counter((v['home_lane'], v['type']) for v in vocab)))
