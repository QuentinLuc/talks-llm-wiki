"""DEVOXX-ONLY (cfp.dev). Download a Devoxx / Voxxed Days schedule from its public cfp.dev API.

Usage: python3 -I fetch_schedule.py <cfp base url> <out.json>
  e.g. python3 -I fetch_schedule.py https://dvbe26.cfp.dev cache/dvbe26_talks.json

Uses only the public, unauthenticated endpoint /api/public/talks (title, summary, description, track, session type,
keywords, speakers with company and bio). No token-protected or e-mail lookup endpoints are called.
"""
import json
import sys
import urllib.request
from pathlib import Path

base, out = sys.argv[1].rstrip("/"), Path(sys.argv[2])
if not base.startswith("https://") or not base.endswith(".cfp.dev"):
    sys.exit("expected a cfp.dev base URL such as https://dvbe26.cfp.dev (this script is for Devoxx events only)")
req = urllib.request.Request(base + "/api/public/talks", headers={"User-Agent": "wiki-schedule-fetch/1.0", "Accept": "application/json"})
with urllib.request.urlopen(req, timeout=60) as r:
    talks = json.load(r)
if not isinstance(talks, list) or not talks or not all("title" in t and "speakers" in t for t in talks[:5]):
    sys.exit("unexpected response shape: not a cfp.dev talk list")
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(talks, ensure_ascii=False, indent=1))
tracks = sorted({(t.get("track") or {}).get("name", "?") for t in talks})
print(f"{len(talks)} talks -> {out}\ntracks: {tracks}")
