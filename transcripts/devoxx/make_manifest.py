"""DEVOXX-ONLY (cfp.dev schedule format). Build manifest.json for one Devoxx event: join each transcript .md to its
schedule talk and decide which transcripts the wiki ingests.

Usage:
  python3 -I make_manifest.py <transcripts_dir> <schedule.json> <out manifest.json>
         [--exclude-track "Java Language & Platform"]... [--curation curation.json]

Rules (same as the Devoxx Belgium 2026 manifest):
- matched to the schedule (add_speakers.match)  -> included, track from the schedule;
- excluded track                                 -> include: false, "<track> track (excluded)";
- several videos for one schedule talk           -> keep the longest, others "duplicate or teaser of a longer upload of the same talk";
- not matched and shorter than 10 minutes        -> "promo / trailer, not a talk";
- not matched and 10 minutes or longer           -> included with track "Unscheduled" and needs_review: true
                                                    (keynotes usually land here: set their track in the curation file).
curation.json (optional, keys are transcript file names or video titles):
  {"exclude": {"<file or title>": "reason"}, "include": ["<file or title>"], "track": {"<file or title>": "Opening keynote"}}
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from add_speakers import match  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("transcripts")
ap.add_argument("schedule")
ap.add_argument("out")
ap.add_argument("--exclude-track", action="append", default=[])
ap.add_argument("--curation")
a = ap.parse_args()

talks = json.loads(Path(a.schedule).read_text())
cur = json.loads(Path(a.curation).read_text()) if a.curation else {}


def dur(md):
    m = re.search(r"^- \*\*Duration:\*\* ([\d:]+)", md, re.M)
    s = 0
    for p in (m.group(1) if m else "0").split(":"):
        s = s * 60 + int(p)
    return s


def curated(kind, e):
    d = cur.get(kind, {} if kind != "include" else [])
    for k in (e["file"], e["title"]):
        if k in d:
            return d[k] if isinstance(d, dict) else True
    return None


entries = []
for f in sorted(Path(a.transcripts).glob("*.md")):
    md = f.read_text()
    title = md.split("\n", 1)[0][2:].strip()
    url = re.search(r"^- \*\*URL:\*\* (\S+)", md, re.M)
    talk, r, _, status = match(title, talks)
    e = {"file": f.name, "title": title, "url": url.group(1) if url else None, "duration_s": dur(md),
         "track": (talk.get("track") or {}).get("name") if talk else None, "schedule_id": talk["id"] if talk else None,
         "schedule_title": talk["title"].strip() if talk else None, "include": True, "exclude_reason": None}
    if talk is None:
        if e["duration_s"] < 600:
            e.update(include=False, exclude_reason="promo / trailer, not a talk")
        else:
            e.update(track="Unscheduled", needs_review=True)
    elif e["track"] in a.exclude_track:
        e.update(include=False, exclude_reason=f"{e['track']} track (excluded)")
    entries.append(e)

# several uploads of one schedule talk: keep the longest
by_id = {}
for e in entries:
    if e["schedule_id"] and e["include"]:
        by_id.setdefault(e["schedule_id"], []).append(e)
for group in by_id.values():
    for e in sorted(group, key=lambda x: -x["duration_s"])[1:]:
        e.update(include=False, exclude_reason="duplicate or teaser of a longer upload of the same talk")

for e in entries:  # manual curation wins
    if (t := curated("track", e)):
        e["track"], e["needs_review"] = t, False
    if curated("include", e):
        e.update(include=True, exclude_reason=None)
    if (why := curated("exclude", e)):
        e.update(include=False, exclude_reason=why)
    if not e.get("needs_review"):
        e.pop("needs_review", None)

Path(a.out).write_text(json.dumps(entries, ensure_ascii=False, indent=1))
inc = [e for e in entries if e["include"]]
print(f"{len(entries)} transcripts, {len(inc)} included -> {a.out}")
from collections import Counter  # noqa: E402
print("excluded:", dict(Counter(e["exclude_reason"] for e in entries if not e["include"])))
print("included per track:", dict(Counter(e["track"] for e in inc)))
review = [e["title"] for e in inc if e.get("needs_review")]
if review:
    print("needs review (unmatched, 10+ min; set their track or exclude them in the curation file):\n  " + "\n  ".join(review))
