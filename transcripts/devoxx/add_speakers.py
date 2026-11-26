"""DEVOXX-ONLY (cfp.dev schedule format). Match YouTube transcripts to the official Devoxx schedule and add a
**Speakers:** line to each transcript .md.

Works for any Devoxx / Voxxed Days event whose schedule comes from a cfp.dev instance (see fetch_schedule.py).
Other conferences need their own matcher.

Usage: python3 -I add_speakers.py <talks.json> <md_dir> [--write]
Without --write it only prints the match report. The matching functions are also used by make_manifest.py.
"""
import difflib
import json
import re
import sys
import unicodedata
from pathlib import Path

THRESHOLD = 0.85  # minimum title similarity for a schedule match
TRUSTED = 0.97    # at or above this, trust the match even if the speaker name in the title differs


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def split_title(t):
    """Return (core title, speaker names from the title or None)."""
    parts = re.split(r"\s+(?:by|By|BY)\s+", t)
    if len(parts) > 1:  # split on the LAST " by " ("Deterministic by Design ... by Name")
        return " by ".join(parts[:-1]), parts[-1]
    m = re.search(r"\s+[–-]\s+([A-Z][^:–-]+(?:&|,| and )[^:–-]+)$", t)  # "Title – Name & Name"
    if m:
        return t[: m.start()], m.group(1)
    return t, None


def speakers_of(talk):
    out = []
    for s in talk.get("speakers") or []:
        name = s.get("fullName") or f"{s.get('firstName', '')} {s.get('lastName', '')}".strip()
        out.append(f"{name} ({s['company']})" if s.get("company") else name)
    return out


def name_overlap(by, talk):
    a = set(norm(by).split())
    b = set(norm(" ".join(s.get("fullName", "") for s in talk.get("speakers") or [])).split())
    return bool(a & b)


def best(core, talks):
    """Best schedule talk for a (core) video title -> (talk, ratio)."""
    c = norm(core)
    if len(c) < 8:
        return None, 0
    scored = []
    for t in talks:
        nt = norm(t["title"])
        if len(c) >= 25 and c in nt:  # shortened YouTube title contained in the schedule title
            return t, 1.0
        # YouTube titles are often truncated: compare against the same-length prefix too
        r = max(difflib.SequenceMatcher(None, c, nt).ratio(),
                difflib.SequenceMatcher(None, c, nt[: len(c)]).ratio() if len(c) >= 25 else 0)
        scored.append((r, t))
    if not scored:
        return None, 0
    r, t = max(scored, key=lambda x: x[0])
    return t, r


def match(title, talks):
    """Match a video title to the schedule -> (talk or None, ratio, names-from-title or None, status).
    status: matched | suspect (title names disagree with a non-certain match; talk is None) | title_only | none."""
    core, by = split_title(title)
    talk, r = best(core, talks)
    if talk and r >= THRESHOLD:
        if by and r < TRUSTED and not name_overlap(by, talk):
            return None, r, by, "suspect"
        return talk, r, by, "matched"
    return None, r, by, ("title_only" if by else "none")


def main():
    talks = json.loads(Path(sys.argv[1]).read_text())
    md_dir, write = Path(sys.argv[2]), "--write" in sys.argv
    report = {"matched": [], "title_only": [], "none": [], "suspect": []}
    for f in sorted(md_dir.glob("*.md")):
        lines = f.read_text().split("\n")
        title = lines[0][2:]
        talk, r, by, status = match(title, talks)
        spk = None
        if status == "matched":
            spk = speakers_of(talk)
            report["matched"].append(title)
        elif status == "suspect":
            report["suspect"].append(f"{r:.2f} | {title} || names in title: {by}")
            spk = [by.strip()]  # trust the video title over a doubtful match
        elif status == "title_only":
            spk = [by.strip()]
            report["title_only"].append(f"{r:.2f} | {title}")
        else:
            report["none"].append(f"{r:.2f} | {title}")
        if spk and write:
            if status in ("suspect", "title_only"):  # split "A, B & C" / "A and B" into separate names
                spk = [p.strip() for p in re.split(r",|&| and ", spk[0]) if p.strip()]
            line = f"- **Speakers:** {', '.join(spk)}"
            lines = [l for l in lines if not l.startswith("- **Speakers:**")]
            i = next(i for i, l in enumerate(lines) if l.startswith("- **Event:**"))
            lines.insert(i, line)
            f.write_text("\n".join(lines))
    for k, v in report.items():
        print(f"\n### {k}: {len(v)}")
        if k != "matched":
            print("\n".join(v))


if __name__ == "__main__":
    main()
