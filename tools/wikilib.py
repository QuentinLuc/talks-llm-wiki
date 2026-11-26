"""Shared helpers for wiki scripts (no LLM)."""
import json, re, unicodedata
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
WIKI = ROOT / "wiki"
EVENTS_FILE = ROOT / "tools/events.json"
DEFAULT_EVENT = None  # every tools/talks.json entry carries its "event" id (set by add_event.py)


def load_events():
    """tools/events.json: {"wiki": {name, audience, accept_pattern, accepts}, "events": [{id, name, cfp, schedule,
    manifest, raw_dir, keynotes, added}]}. Created by `tools/add_event.py new`, events added by `add_event.py add`."""
    return json.loads(EVENTS_FILE.read_text())


def wiki_title(cfg=None):
    """The event's name while the wiki has one event; '<wiki name> (A, B)' afterwards."""
    cfg = cfg or load_events()
    names = [e["name"] for e in cfg["events"]]
    if len(names) == 1:
        return names[0]
    return f"{cfg['wiki']['name']} ({', '.join(names)})" if names else cfg["wiki"]["name"]


def slugify(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s.lower()).strip("-")
    return re.sub(r"-+", "-", s)


def safe_name(fn):  # Obsidian can't link file names with [ ] # ^ |
    return re.sub(r"\s*\[[^\]]*\]", "", fn).replace("#", "").replace("^", "").replace("|", "-")
LANES_FILE = ROOT / "tools/lanes.json"
# Lane ids in order, from tools/lanes.json (written by tools/plan_lanes.py in Phase 1; empty before that)
LANES = list(json.loads(LANES_FILE.read_text())) if LANES_FILE.exists() else []


def parse_vocabulary(path=WIKI / "_meta/vocabulary.md"):
    rows = []
    for line in path.read_text().splitlines():
        m = re.match(r"^\|\s*([a-z0-9-]+)\s*\|\s*(concept|entity)\s*\|(.*)\|\s*$", line)
        if not m:
            continue
        cells = [c.strip() for c in m.group(3).split("|")]
        name, aliases, parent, home, definition = cells[0], cells[1], cells[2], cells[3], "|".join(cells[4:])
        rows.append({"slug": m.group(1), "type": m.group(2), "name": name,
                     "aliases": [a.strip() for a in aliases.split(";") if a.strip()],
                     "parent": parent or None, "home_lane": home, "definition": definition})
    return rows

def read_frontmatter(path):
    txt = Path(path).read_text()
    if not txt.startswith("---\n"):
        return {}, txt
    end = txt.find("\n---", 4)
    fm, body = txt[4:end], txt[end + 4:]
    data = {}
    for line in fm.splitlines():
        m = re.match(r"^([A-Za-z_]+):\s*(.*)$", line)
        if m:
            k, v = m.group(1), m.group(2).strip()
            if v.startswith("[") and v.endswith("]"):
                inner = v[1:-1].strip()
                v = [x.strip().strip('"').strip("'") for x in re.findall(r'"[^"]*"|\'[^\']*\'|[^,]+', inner)] if inner else []
            elif len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            data[k] = v
    return data, body

def all_pages():
    return sorted(p for p in WIKI.rglob("*.md"))

def yq(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'
