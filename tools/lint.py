#!/usr/bin/env python3
"""Structural lint of the wiki (no LLM). Usage: python3 tools/lint.py [--json]
Checks: broken [[links]], orphan pages, concept/entity pages without sources, missing frontmatter fields,
vocabulary entries without a page, duplicate aliases, source_count mismatch, citations without timestamps on concept pages."""
import json, re, sys, unicodedata
from collections import defaultdict
from wikilib import ROOT, WIKI, parse_vocabulary, read_frontmatter, all_pages

REQUIRED = {"_all": ["type", "summary", "tags"],
            "source": ["title", "speakers", "companies", "track", "lane", "session_type", "url", "duration", "published", "schedule_id", "raw"],
            "concept": ["aliases", "home_lane", "source_count"], "entity": ["aliases", "home_lane", "source_count"]}
LINK = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
pages = {p.stem: p for p in all_pages()}
raw = {unicodedata.normalize("NFC", p.stem) for p in (ROOT / "raw/talks").rglob("*.md")}  # macOS file names are NFD; one subfolder per added event
SKIP_ORPHAN_DIRS = {"_meta", "_inbox"}
issues = defaultdict(list)
inbound = defaultdict(set)
meta = {}
for slug, p in pages.items():
    fm, body = read_frontmatter(p)
    meta[slug] = (fm, body, p)
    rel = p.relative_to(WIKI).parts[0]
    for target in LINK.findall(p.read_text()):
        target = target.strip()
        if target in pages:
            inbound[target].add(slug)
        elif unicodedata.normalize("NFC", target) not in raw:
            issues["broken_link"].append(f"{p.relative_to(ROOT)} -> [[{target}]]")
for slug, (fm, body, p) in meta.items():
    rel = p.relative_to(WIKI).parts[0]
    if rel in SKIP_ORPHAN_DIRS or slug in ("index", "log", "overview"):
        continue
    t = fm.get("type")
    for f in REQUIRED["_all"] + REQUIRED.get(t, []):
        if f not in fm or fm[f] in ("", []) and f not in ("tags", "companies"):
            issues["missing_frontmatter"].append(f"{p.relative_to(ROOT)}: {f}")
    if not (inbound[slug] - {slug}):
        issues["orphan"].append(str(p.relative_to(ROOT)))
    if t in ("concept", "entity"):
        cited = {s for s in LINK.findall(body) if s in pages and meta[s][0].get("type") == "source"}
        if not cited:
            issues["no_sources"].append(str(p.relative_to(ROOT)))
        try:
            sc = int(fm.get("source_count", -1))
        except ValueError:
            sc = -1
        if sc != len(cited):
            issues["source_count_mismatch"].append(f"{p.relative_to(ROOT)}: frontmatter {sc}, cites {len(cited)}")
        m = re.search(r"^## Sources\s*\n(.*?)(?=^## |\Z)", body, re.S | re.M)
        listed = {s for s in LINK.findall(m.group(1)) if s in pages and meta[s][0].get("type") == "source"} if m else set()
        missing = cited - listed
        if missing:
            issues["sources_list_incomplete"].append(f"{p.relative_to(ROOT)}: not in Sources: {', '.join(sorted(missing))}")
        if len(cited) >= 5 and (not fm.get("restructured") or fm.get("needs_restructure")):
            issues["needs_restructure"].append(f"{p.relative_to(ROOT)} ({len(cited)} sources)")
        # claims citing a source without a timestamp link
        n_plain = sum(1 for x in re.findall(r"\(\[\[([^\]|]+)(?:\|[^\]]*)?\]\]\)", body)
                      if x in meta and meta[x][0].get("type") == "source")
        if n_plain:
            issues["citation_without_timestamp"].append(f"{p.relative_to(ROOT)}: {n_plain}")
vocab = parse_vocabulary()
for v in vocab:
    if v["slug"] not in pages:
        issues["vocab_without_page"].append(v["slug"])
alias_owner = defaultdict(set)
for slug, (fm, _, p) in meta.items():
    if fm.get("type") in ("concept", "entity"):
        for a in fm.get("aliases") or []:
            alias_owner[a.lower()].add(slug)
for a, owners in alias_owner.items():
    if len(owners) > 1:
        issues["duplicate_alias"].append(f"'{a}': {', '.join(sorted(owners))}")
inbox = sorted(p.name for p in (WIKI / "_inbox").glob("*.md"))
if inbox:
    issues["pending_inbox"] = inbox
if "--json" in sys.argv:
    print(json.dumps(issues, indent=1)); sys.exit(0)
order = ["broken_link", "missing_frontmatter", "duplicate_alias", "vocab_without_page", "source_count_mismatch",
         "sources_list_incomplete", "citation_without_timestamp", "needs_restructure", "orphan", "no_sources", "pending_inbox"]
print(f"pages: {len(pages)}")
for k in order:
    v = issues.get(k, [])
    print(f"\n## {k}: {len(v)}")
    for x in v[:40]:
        print(f"  - {x}")
    if len(v) > 40:
        print(f"  … {len(v) - 40} more")
