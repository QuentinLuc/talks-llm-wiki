#!/usr/bin/env python3
"""Remove everything a (partially) ingested talk added to the wiki, so it can be re-ingested cleanly.

Usage: python3 tools/revert_talk.py <talk-slug> [<talk-slug> ...] [--dry-run]

For each slug:
- deletes wiki/sources/<slug>.md
- inbox files: removes "## [...] from <lane> | [[slug]]" blocks; deletes files left empty
- concept/entity pages: removes lines citing the talk ("[[slug]]"), drops "### Theme" sections left
  without bullets, restores stub placeholders if a section becomes empty, recomputes source_count from
  the Sources list; pages that end up citing no source at all and are tracked in git are restored to HEAD
  (the stub); untracked pages citing no other source are deleted and unregistered from new-concepts-*.md
- lane logs: removes the talk's log entry if present
Lines citing the slug together with another talk are reported and left untouched.
"""
import re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WIKI = ROOT / "wiki"
LINK = re.compile(r"\[\[([a-z0-9-]+)(?:\|[^\]]*)?\]\]")
dry = "--dry-run" in sys.argv
slugs = [a for a in sys.argv[1:] if not a.startswith("--")]
SOURCES = {p.stem for p in (WIKI / "sources").glob("*.md")}


def write(p, txt):
    print(("[dry] " if dry else "") + f"edit {p.relative_to(ROOT)}")
    if not dry:
        p.write_text(txt)


def delete(p):
    print(("[dry] " if dry else "") + f"delete {p.relative_to(ROOT)}")
    if not dry:
        p.unlink()


def tracked(p):
    return subprocess.run(["git", "ls-files", "--error-unmatch", str(p)], cwd=ROOT, capture_output=True).returncode == 0


def git_restore(p):
    print(("[dry] " if dry else "") + f"restore-from-HEAD {p.relative_to(ROOT)}")
    if not dry:
        subprocess.run(["git", "checkout", "HEAD", "--", str(p)], cwd=ROOT, check=True)


def strip_blocks(txt, slug):
    """Inbox/log: drop '## [' blocks whose header line mentions [[slug]] or '- source: [[slug]]'."""
    parts = re.split(r"(?m)^(?=## \[)", txt)
    keep = [b for b in parts if not (b.startswith("## [") and (f"[[{slug}]]" in b.splitlines()[0] or f"- source: [[{slug}]]" in b))]
    return "".join(keep)


def clean_page(p, slug):
    txt = p.read_text()
    if f"[[{slug}]]" not in txt:
        return
    end = txt.find("\n---", 4)
    fm, body = txt[: end + 4], txt[end + 4 :]
    out = []
    for line in body.splitlines(keepends=True):
        if f"[[{slug}]]" in line:
            others = {s for s in LINK.findall(line) if s in SOURCES and s != slug}
            if others:
                print(f"  ! {p.relative_to(ROOT)}: line cites {slug} and {sorted(others)}; left as is")
                out.append(line)
            continue
        out.append(line)
    body = "".join(out)
    # drop theme sections left without bullets
    body = re.sub(r"(?m)^### [^\n]*\n(?:\s*\n)*(?=^###? |\Z)", "", body)
    # restore placeholders in empty sections
    for sec, ph in (("What the talks say", "_No sources yet._"), ("Practical guidance", "_No sources yet._"), ("Sources", "_None yet._")):
        body = re.sub(rf"(?m)^(## {sec}\n)(?:\s*\n)*(?=^## )", rf"\1\n{ph}\n\n", body)
    m = re.search(r"(?ms)^## Sources\n(.*?)(?=^## |\Z)", body)
    n = len({s for s in LINK.findall(m.group(1)) if s in SOURCES and s != slug}) if m else 0
    fm = re.sub(r"(?m)^source_count: .*$", f"source_count: {n}", fm)
    cited = {s for s in LINK.findall(body) if s in SOURCES and s != slug}
    if not cited:
        if tracked(p):
            git_restore(p)
        else:
            delete(p)
            for nc in (WIKI / "_meta").glob("new-concepts-*.md"):
                t = nc.read_text()
                t2 = "".join(l for l in t.splitlines(keepends=True) if not l.startswith(f"- [[{p.stem}]]"))
                if t2 != t:
                    write(nc, t2)
        return
    write(p, fm + body)


for slug in slugs:
    print(f"== {slug}")
    src = WIKI / "sources" / f"{slug}.md"
    if src.exists():
        delete(src)
    for p in sorted((WIKI / "_inbox").glob("*.md")):
        t = p.read_text()
        if f"[[{slug}]]" in t:
            t2 = strip_blocks(t, slug)
            if not t2.strip():
                delete(p)
            elif t2 != t:
                write(p, t2)
    for p in sorted((WIKI / "_meta").glob("log-*.md")):
        t = p.read_text()
        t2 = strip_blocks(t, slug)
        if t2 != t:
            write(p, t2)
    for d in ("concepts", "entities"):
        for p in sorted((WIKI / d).glob("*.md")):
            clean_page(p, slug)
