"""GENERIC (any YouTube channel/playlist downloaded with yt-dlp). Convert yt-dlp json3 subtitles + info.json into
one Markdown file per video, for use in notes, search or LLM pipelines: a header (title, URL, event, published,
duration, transcript source) and "## Transcript" with "**[m:ss]**" paragraphs of about a minute (citations link to
these timestamps).

Usage: python3 -I to_md.py <raw_dir> <out_dir> "<event name>" [--langs en,en-US,en-GB,en-orig]
--langs: caption languages in order of preference (default English). For an event with talks in another
language, add it after English, e.g. --langs en,en-US,en-GB,en-orig,fr,fr-orig (download those captions with yt-dlp).
"""
import argparse, json, re
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("raw_dir")
ap.add_argument("out_dir")
ap.add_argument("event")
ap.add_argument("--langs", default="en,en-US,en-GB,en-orig")  # manual/clean English before raw auto captions
a = ap.parse_args()
src, out, event = Path(a.raw_dir), Path(a.out_dir), a.event
PREF = a.langs.split(",")
out.mkdir(parents=True, exist_ok=True)


def ts(ms):
    s = int(ms // 1000)
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def paragraphs(events, every_ms=60_000):
    """Group caption text into ~1-minute paragraphs, breaking at sentence ends when possible."""
    paras, cur, start = [], [], None
    for e in events:
        text = "".join(s.get("utf8", "") for s in e.get("segs") or []).replace("\n", " ").strip()
        if not text:
            continue
        t = e.get("tStartMs", 0)
        if start is None:
            start = t
        cur.append(text)
        elapsed = t - start
        if (elapsed >= every_ms and re.search(r"[.?!]$", text)) or elapsed >= every_ms * 1.5:
            paras.append((start, " ".join(cur)))
            cur, start = [], None
    if cur:
        paras.append((start, " ".join(cur)))
    return [(s, re.sub(r"\s+", " ", p).strip()) for s, p in paras]


def safe(name):
    name = name.replace('"', "").replace(":", " -")
    name = re.sub(r'[\\/*?<>|]', "-", name)
    name = re.sub(r"\s+", " ", name).strip().lstrip("-. ")
    return name[:150].rstrip()


done, missing = 0, []
for info_path in sorted(src.glob("*.info.json")):
    info = json.loads(info_path.read_text())
    if info.get("_type") == "playlist":
        continue
    vid = info["id"]
    lang = next((l for l in PREF if (src / f"{vid}.{l}.json3").exists()), None)
    if lang is None:
        missing.append(f"{vid}\t{info.get('title')}")
        continue
    events = json.loads((src / f"{vid}.{lang}.json3").read_text()).get("events", [])
    manual = lang in (info.get("subtitles") or {})
    d = info.get("upload_date") or ""
    date = f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else "unknown"
    md = [
        f"# {info['title']}",
        "",
        f"- **URL:** https://www.youtube.com/watch?v={vid}",
        f"- **Event:** {event}",
        f"- **Published:** {date}",
        f"- **Duration:** {ts((info.get('duration') or 0) * 1000)}",
        f"- **Transcript source:** YouTube {'manual subtitles' if manual else 'auto-generated captions'}"
        + (f" (language: {lang})" if not lang.startswith("en") else ""),
        "",
    ]
    desc = (info.get("description") or "").strip()
    if desc:
        md += ["## Description", "", desc, ""]
    md += ["## Transcript", ""]
    md += [f"**[{ts(s)}]** {p}\n" for s, p in paragraphs(events)]
    target = out / f"{safe(info['title'])}.md"
    if target.exists():  # duplicate titles: disambiguate with the video id
        target = out / f"{safe(info['title'])} [{vid}].md"
    target.write_text("\n".join(md))
    done += 1

print(f"written: {done}")
print(f"no English transcript: {len(missing)}")
print("\n".join(missing))
