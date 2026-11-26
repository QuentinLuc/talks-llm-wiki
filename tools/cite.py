#!/usr/bin/env python3
"""Optional helper: write or append wiki text with timestamp citations expanded from a JSON spec.

No shell interpolation of content: the agent writes the JSON with the Write tool, then runs
    python3 tools/cite.py /tmp/<something>.json

JSON spec:
{
  "path": "wiki/_inbox/mcp.md",          # relative to the vault root (must be under wiki/)
  "mode": "append",                       # "append" or "write"
  "default_slug": "talk-slug",            # optional: used by {{@mm:ss}} markers
  "text": "markdown text with markers"    # optional free text (written first)
  "items": [                              # optional: one bullet per item
    {"slug": "talk-slug", "timestamp": "12:34", "text": "Claim paraphrased from the talk."}
  ]
}

Markers inside any text:
  {{talk-slug@12:34}}  ->  [[talk-slug]], [12:34](https://www.youtube.com/watch?v=ID&t=754s)
  {{@12:34}}           ->  [12:34](https://www.youtube.com/watch?v=ID&t=754s)   (uses default_slug)
Items become:  "- <text> ([[slug]], [mm:ss](url&t=Ns))"
Video ids come from tools/talks.json. Unknown slugs or bad timestamps abort without writing.
"""
import json, re, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TALKS = {t["slug"]: t for t in json.loads((ROOT / "tools/talks.json").read_text())}


def seconds(ts):
    parts = [int(x) for x in ts.strip().split(":")]
    if not 2 <= len(parts) <= 3:
        raise ValueError(f"bad timestamp {ts!r}")
    s = 0
    for x in parts:
        s = s * 60 + x
    return s


def link(slug, ts):
    if slug not in TALKS:
        raise ValueError(f"unknown talk slug {slug!r}")
    vid = TALKS[slug]["video_id"]
    return f"[{ts.strip()}](https://www.youtube.com/watch?v={vid}&t={seconds(ts)}s)"


def expand(text, default_slug):
    def rep(m):
        slug, ts = m.group(1), m.group(2)
        if slug:
            return f"[[{slug}]], {link(slug, ts)}"
        if not default_slug:
            raise ValueError("{{@mm:ss}} marker needs default_slug")
        return link(default_slug, ts)
    return re.sub(r"\{\{([a-z0-9-]*)@(\d{1,2}(?::\d{2}){1,2})\}\}", rep, text)


def main():
    spec = json.loads(Path(sys.argv[1]).read_text())
    path = (ROOT / spec["path"]).resolve()
    if ROOT / "wiki" not in path.parents:
        sys.exit("path must be under wiki/")
    default = spec.get("default_slug")
    chunks = []
    if spec.get("text"):
        chunks.append(expand(spec["text"], default).rstrip("\n"))
    for it in spec.get("items", []):
        chunks.append(f"- {expand(it['text'], default).rstrip()} ([[{it['slug']}]], {link(it['slug'], it['timestamp'])})")
    out = "\n".join(chunks) + "\n"
    mode = spec.get("mode", "append")
    if mode == "write":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(out)
    elif mode == "append":
        prev = path.read_text() if path.exists() else ""
        sep = "" if not prev or prev.endswith("\n\n") else ("\n" if prev.endswith("\n") else "\n\n")
        path.write_text(prev + sep + out)
    else:
        sys.exit("mode must be append or write")
    print(f"{mode} {path.relative_to(ROOT)} ({len(out)} chars)")


if __name__ == "__main__":
    main()
