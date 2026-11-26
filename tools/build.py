#!/usr/bin/env python3
"""Build driver for an LLM wiki of conference talks on the Claude Messages API (one call per talk / page).
The events in the wiki, its name and its audience come from tools/events.json (create the wiki and add events with
tools/add_event.py). Talks of all events share the concept/entity pages.

Run with the key in the command environment only, e.g.:
  read -rs 'KEY?API key: '; echo
  ANTHROPIC_API_KEY=$KEY python3 tools/build.py <command> [options]

Commands
  model-test   --talks a,b,c --models opus,sonnet,haiku   quality test, no batch, no wiki changes (tools/model-test/)
  ingest       [--event ID] [--lane L] [--limit N] [--batch [--wait]]  Phase 2: one call per talk, bullets appended directly
  reconcile                                               Phase 3a: one Opus call: proposals, agent-created pages, orphan inbox
  merge                                                   Phase 3: fold leftover inbox notes + proposal bullets (script, no LLM)
  restructure  [--limit N] [--batch [--wait]]             Phase 3b: one Opus call per page with 5+ sources, and per
                                                          restructured page that gained sources since (needs_restructure)
  synthesize   [--batch [--wait]]                         Phase 4: track hubs (one call each), then overview; index + log
  lint                                                    Phase 5: lint script + one Opus review call
  status                                                  batches in flight, talks done, spend so far
Common: --model MODEL (override the phase model), --dry-run (show the plan, no API calls), --allow-dirty.

Models (override with --model): Opus 5.5 for every phase (refusals retried on Opus 4.8); default effort.
Batch mode stores batch ids in tools/build-state.json; rerunning the same command polls, applies finished results
idempotently and only resubmits what is neither done nor in flight. Every call is logged to wiki/_meta/cost.csv.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV = ROOT / "tools/.venv"
try:
    import anthropic  # noqa: F401
except ImportError:  # re-launch inside the project venv
    if (VENV / "bin/python").exists() and Path(sys.prefix).resolve() != VENV.resolve():
        os.execv(str(VENV / "bin/python"), [str(VENV / "bin/python"), *sys.argv])
    sys.exit("anthropic SDK missing: uv venv tools/.venv && uv pip install --python tools/.venv/bin/python anthropic")

import argparse
import csv
import hashlib
import html
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request

sys.path.insert(0, str(ROOT / "tools"))
from wikilib import DEFAULT_EVENT, WIKI, load_events, parse_vocabulary, read_frontmatter, wiki_title  # noqa: E402

TODAY = date.today().isoformat()
MODEL_IDS = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}
MODELS = {"ingest": "claude-opus-5-5", "reconcile": "claude-opus-5-5", "restructure": "claude-opus-5-5",
          "synthesize": "claude-opus-5-5", "lint": "claude-opus-5-5"}
# $ per million tokens: input, output, cache read. Cache writes: 1.25x input (5 min TTL), 2x input (1 h TTL).
# Sonnet/Opus from the current price list; Haiku 5.5 cache-read price is an assumption (0.1x input); Haiku prompts
# above 100K tokens are billed 0.50/2.50 (handled below). Batch = 50% of everything.
PRICES = {"claude-opus-5-5": (4.0, 20.0, 0.20), "claude-sonnet-5-5": (2.0, 10.0, 0.10), "claude-haiku-5-5": (0.10, 0.50, 0.01),
          "claude-opus-4-8": (5.0, 25.0, 0.50)}
# On a safety refusal (Opus 5.5's cyber classifiers can fire on benign security talks), the request is retried on this
# model (the recommended fallback for cyber-category refusals). Batch API requests can't use server-side fallbacks,
# so refused batch items are resubmitted in a follow-up batch on this model.
FALLBACK_MODEL = "claude-opus-4-8"
MAX_TOKENS = 64000
COST_CSV = WIKI / "_meta/cost.csv"
COST_HEADER = ["timestamp", "phase", "lane", "item", "model", "status", "turns", "duration_s", "input_tokens",
               "cache_write_tokens", "cache_read_tokens", "output_tokens", "cost_usd", "batch"]
STATE = ROOT / "tools/build-state.json"
PROPOSALS = WIKI / "_meta/proposals.jsonl"
CFG = load_events()  # tools/events.json (created by `tools/add_event.py new`)
EVENTS = {e["id"]: e for e in CFG["events"]}
WIKI_TITLE = wiki_title(CFG)  # the event name, or "<wiki name> (A, B)" once a second event is added
AUDIENCE = CFG["wiki"]["audience"]
TALKS = {t["slug"]: t for t in json.loads((ROOT / "tools/talks.json").read_text())}
for _t in TALKS.values():
    _t.setdefault("event", DEFAULT_EVENT)
if not (ROOT / "tools/lanes.json").exists() or not CFG["events"]:
    sys.exit("Set up first: tools/add_event.py new + add, then Phase 1 (tools/plan_lanes.py, tools/gen_stubs.py). See README.")
LANES = json.loads((ROOT / "tools/lanes.json").read_text())
KEYNOTES = [k for e in CFG["events"] for k in e.get("keynotes", [])]
LANES_WITH_KEYNOTE = {**LANES, "keynote": KEYNOTES}
SCHEDULE = {(e["id"], s["id"]): s for e in CFG["events"] for s in json.loads((ROOT / e["schedule"]).read_text())}


def event_name(slug):
    return EVENTS[TALKS[slug]["event"]]["name"]


def schedule_of(t):
    return SCHEDULE.get((t["event"], t["schedule_id"])) if t.get("schedule_id") else None
LINK = re.compile(r"\[\[([a-z0-9-]+)(?:\|[^\]]*)?\]\]")
TS = r"\d{1,2}:\d{2}(?::\d{2})?"
VID_TO_SLUG = {t["video_id"]: s for s, t in TALKS.items()}


# =============================================================================================== small helpers
def clean(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(s or ""))).strip()


def secs(ts):
    s = 0
    for p in ts.split(":"):
        s = s * 60 + int(p)
    return s


def git(*args, check=True):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=check)


def require_clean(allow_dirty):
    if allow_dirty:
        return
    dirty = [l for l in git("status", "--porcelain").stdout.splitlines()
             if not l.endswith(("wiki/_meta/cost.csv", "tools/build-state.json"))]
    if dirty:
        sys.exit("Git tree is not clean; commit or revert first (or pass --allow-dirty):\n" + "\n".join(dirty[:20]))


def commit(msg):
    git("add", "-A")
    r = git("commit", "-q", "-m", msg, check=False)
    print(("committed: " if r.returncode == 0 else "nothing to commit: ") + msg)


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {"batches": []}


def save_state(st):
    STATE.write_text(json.dumps(st, indent=1))


def page_path(slug):
    for d in ("concepts", "entities"):
        p = WIKI / d / f"{slug}.md"
        if p.exists():
            return p
    return None


def known_pages():
    return {p.stem for d in ("concepts", "entities") for p in (WIKI / d).glob("*.md")}


def known_slugs():
    return {p.stem for p in WIKI.rglob("*.md") if "_inbox" not in p.parts}


def lane_of(slug):
    return next((l for l, sl in LANES_WITH_KEYNOTE.items() if slug in sl), "keynote")


def talk_done(slug):
    lane = lane_of(slug)
    log = WIKI / f"_meta/log-{lane}.md"
    return log.exists() and f"- source: [[{slug}]]" in log.read_text() and (WIKI / f"sources/{slug}.md").exists()


# =============================================================================================== cost accounting
def cost_of(model, usage, batch):
    inp, out, cr = PRICES.get(model, PRICES["claude-opus-5-5"])
    u = usage if isinstance(usage, dict) else usage.model_dump()
    i, o = u.get("input_tokens") or 0, u.get("output_tokens") or 0
    r, w = u.get("cache_read_input_tokens") or 0, u.get("cache_creation_input_tokens") or 0
    cc = u.get("cache_creation") or {}
    w1h = cc.get("ephemeral_1h_input_tokens") or 0
    w5m = cc.get("ephemeral_5m_input_tokens") or (w - w1h)
    if model == "claude-haiku-5-5" and i + r + w > 100_000:
        inp, out, cr = 0.50, 2.50, 0.05
    c = (i * inp + o * out + r * cr + w5m * inp * 1.25 + w1h * inp * 2.0) / 1e6
    return c * (0.5 if batch else 1.0), dict(i=i, o=o, r=r, w=w)


def log_cost(phase, lane, item, model, status, usage, duration, batch):
    if COST_CSV.exists():
        rows = list(csv.reader(COST_CSV.open()))
        if rows and rows[0] != COST_HEADER:  # migrate the header once
            rows[0] = COST_HEADER
            with COST_CSV.open("w", newline="") as f:
                csv.writer(f).writerows(rows)
    new = not COST_CSV.exists()
    cost, t = cost_of(model, usage, batch) if usage is not None else (0.0, dict(i="", o="", r="", w=""))
    with COST_CSV.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(COST_HEADER)
        w.writerow([datetime.now().isoformat(timespec="seconds"), phase, lane, item, model, status, 1,
                    round(duration, 1), t["i"], t["w"], t["r"], t["o"], f"{cost:.4f}", "yes" if batch else "no"])
    return cost


# =============================================================================================== transcripts & citations
class Talk:
    def __init__(self, slug):
        self.slug, self.meta = slug, TALKS[slug]
        self.raw_path = ROOT / EVENTS[self.meta["event"]]["raw_dir"] / f"{self.meta['raw']}.md"
        self.text = self.raw_path.read_text()
        self.marks = [(secs(m), m) for m in re.findall(r"^\*\*\[(" + TS + r")\]\*\*", self.text, re.M)]
        self.vid = self.meta["video_id"]
        m = re.search(r"\*\*Published:\*\*\s*(\S+)", self.text)
        self.published = m.group(1) if m else ""

    def snap(self, ts):
        """Paragraph timestamp label for a cited time (exact marker, else the paragraph containing it)."""
        if not re.fullmatch(TS, ts.strip()) or not self.marks:
            return None
        parts = [int(x) for x in ts.strip().split(":")]
        if parts[-1] >= 60 or (len(parts) == 3 and parts[1] >= 60):
            return None
        s = secs(ts.strip())
        cands = [m for m in self.marks if m[0] <= s]
        if not cands or s > self.marks[-1][0] + 180:
            return None
        return cands[-1]

    def link(self, ts):
        sm = self.snap(ts)
        return None if sm is None else f"[{sm[1]}](https://www.youtube.com/watch?v={self.vid}&t={sm[0]}s)"


_TALK_CACHE = {}


def talk(slug):
    if slug not in _TALK_CACHE:
        _TALK_CACHE[slug] = Talk(slug)
    return _TALK_CACHE[slug]


def compact_citations(md):
    """Full citation links -> compact '@mm:ss' form (to send pages to the model)."""
    md = re.sub(r",\s*\[(" + TS + r")\]\(https://www\.youtube\.com/watch\?v=[\w-]+&t=\d+s\)", r" @\1", md)
    return re.sub(r"\[(" + TS + r")\]\(https://www\.youtube\.com/watch\?v=[\w-]+&t=\d+s\)", r"@\1", md)


def resolve_talk(tss, context, candidates):
    """Which candidate talk does a bare timestamp group '(@a @b)' belong to? Candidates whose transcript has every
    timestamp as an exact paragraph marker; ties broken by the speaker surname named closest before the citation,
    then by the closest preceding [[talk]] link. Returns a slug or None."""
    fits = [s for s in candidates if s in TALKS and all(any(lbl == ts for _, lbl in talk(s).marks) for ts in tss)]
    if len(fits) == 1:
        return fits[0]
    if not fits:  # no exact marker match: any candidate whose transcript covers those times
        fits = [s for s in candidates if s in TALKS and all(talk(s).snap(ts) for ts in tss)]
    if not fits:
        return None
    best, pos = None, -1
    for s in fits:
        for p in TALKS[s]["speakers"]:
            i = context.rfind(p["name"].split()[-1])
            if i > pos:
                best, pos = s, i
    links = [(m.start(), m.group(1)) for m in LINK.finditer(context) if m.group(1) in fits]
    if links and links[-1][0] > pos:  # a talk link closer than any speaker name wins
        return links[-1][1]
    return best or (fits[0] if len(fits) == 1 else None)


def expand_citations(md, default_slug=None, report=None, candidates=None):
    """Compact '@mm:ss' citations -> links. '[[talk]] @a @b' -> '[[talk]], [a](..), [b](..)'.
    A bare '@a' uses default_slug (the talk's own source page); on other pages, a bare group '(@a @b)' is resolved
    against `candidates` (the page's talks) with resolve_talk(). Unresolvable or invalid timestamps are dropped and reported."""
    report = report if report is not None else {"snapped": 0, "dropped": [], "unlinked": []}
    report.setdefault("resolved", 0)
    # "[[talk]] (schedule) @a @b" / "[[talk]] schedule, @a" -> "[[talk]] @a @b, schedule"
    md = re.sub(r"(\[\[[a-z0-9-]+\]\])[ ,]*\(?schedule\)?[ ,]*((?:[ ,]*@" + TS + r")+)", r"\1 \2, schedule", md)
    if candidates and not default_slug:
        def bare_group(m):
            tss = re.findall(TS, m.group(1))
            line_start = md.rfind("\n", 0, m.start()) + 1
            slug = resolve_talk(tss, md[max(line_start, m.start() - 600):m.start()], candidates)
            if not slug:
                return m.group(0)
            report["resolved"] += len(tss)
            return f"([[{slug}]] " + " ".join("@" + t for t in tss) + ")"
        md = re.sub(r"\(((?:\s*,?\s*@" + TS + r")+)\s*\)", bare_group, md)

    def group(m):
        slug, tss = m.group(1), re.findall(TS, m.group(2))
        if slug not in TALKS:
            return m.group(0)
        links = []
        for ts in tss:
            sm = talk(slug).snap(ts)
            if sm is None:
                report["dropped"].append(f"{slug}@{ts}")
                continue
            report["snapped"] += sm[1] != ts
            links.append(talk(slug).link(ts))
        return f"[[{slug}]]" + ("".join(", " + l for l in links))
    md = re.sub(r"\[\[([a-z0-9-]+)\]\]((?:[ ,]*@" + TS + r")+)", group, md)

    def bare(m):
        ts = m.group(1)
        if not default_slug:
            report["dropped"].append(f"?@{ts}")
            return f"unresolved citation {ts}"  # visible and greppable rather than silently removed
        sm = talk(default_slug).snap(ts)
        if sm is None:
            report["dropped"].append(f"{default_slug}@{ts}")
            return ""
        report["snapped"] += sm[1] != ts
        return talk(default_slug).link(ts)
    md = re.sub(r"(?<![\w/])@(" + TS + r")\b", bare, md)
    md = re.sub(r"\(\s*,?\s*\)", "", md)  # empty parentheses left by dropped citations
    return md


def strip_unknown_links(md, allowed, report):
    def rep(m):
        if m.group(1) in allowed:
            return m.group(0)
        report["unlinked"].append(m.group(1))
        return m.group(0)[2:-2].split("|")[-1]
    return LINK.sub(rep, md)


def cited_pairs(md):
    """{(talk_slug, seconds)} of full-form citations in a page body."""
    pairs, cur = set(), None
    for tok in re.finditer(r"\[\[([a-z0-9-]+)(?:\|[^\]]*)?\]\]|\[(" + TS + r")\]\(https://www\.youtube\.com/watch\?v=([\w-]+)&t=(\d+)s\)|[();\n]", md):
        if tok.group(1):
            cur = tok.group(1) if tok.group(1) in TALKS else cur
        elif tok.group(2):
            slug = VID_TO_SLUG.get(tok.group(3), cur)
            pairs.add((slug, int(tok.group(4))))
        elif tok.group(0) in "();\n":
            cur = None if tok.group(0) in ")\n" else cur
    return pairs


# =============================================================================================== shared prompt context
def vocab_block():
    v = parse_vocabulary()
    vs = {x["slug"] for x in v}
    extra = sorted(known_pages() - vs)  # pages created during the build but not yet in the vocabulary
    lines = [f"- {x['slug']} ({x['type']}) — {x['name']}; aliases: {', '.join(x['aliases'][:8]) or '-'}; {x['definition']}" for x in v]
    for s in extra:
        fm, _ = read_frontmatter(page_path(s))
        lines.append(f"- {s} ({fm.get('type', 'concept')}) — {fm.get('summary', '')}")
    return "\n".join(lines)


def talks_block():
    out = []
    multi = len(EVENTS) > 1
    for s, t in sorted(TALKS.items()):
        sch = schedule_of(t) or {}
        ev = f"{EVENTS[t['event']]['name']}; " if multi else ""
        out.append(f"- {s} — {t['title']} ({ev}{t['track']}; {', '.join(p['name'] for p in t['speakers'])}): {clean(sch.get('summary'))[:220]}")
    return "\n".join(out)


def themes_block():
    out = []
    for s in sorted(known_pages()):
        _, body = read_frontmatter(page_path(s))
        th = re.findall(r"^### (.+)$", body, re.M)
        if th:
            out.append(f"- {s}: " + " | ".join(t.strip() for t in th))
    return "\n".join(out) or "(no themes yet)"


INGEST_RULES = """You turn ONE conference talk (auto-caption transcript + official schedule entry) into structured content for an Obsidian "LLM wiki" (Andrej Karpathy's pattern) about __WIKI__; the talk's event is given with it. Readers: __AUDIENCE__. Always write in English, even when the transcript is in another language.

FIDELITY RULES
- The transcript is YouTube auto-captions: no punctuation guarantees, no speaker labels, misheard names and terms (e.g. "cloud code" = Claude Code). Take people, companies, products and terms from the schedule entry and from products' real names, never from misheard captions. If you cannot tell what was said, say "(captions unclear)" or leave it out.
- Never invent facts, numbers, quotes or opinions. Exact quotes (in "…") only when clearly readable in the transcript; otherwise paraphrase. Claims from the schedule (abstract, bio) are cited as (schedule).
- CITATIONS: cite every non-trivial claim with the timestamp of the transcript paragraph where it is made, written COMPACTLY as @mm:ss (or @h:mm:ss), using ONLY timestamps that appear as **[mm:ss]** paragraph markers in this transcript, exactly as written there. Group several: (@12:34, @15:02). Never write URLs; the build script turns @mm:ss into video links and rejects timestamps that are not paragraph markers.
- LINKS: link concepts/entities inline as [[slug]] using ONLY slugs from the VOCABULARY list; link other talks as [[talk-slug]] using ONLY slugs from the TALKS list. Do not invent slugs.

OUTPUT (JSON, fields described in the schema)
1. source_page: the talk's own page. KEEP THE TALK'S FULL CONTENT: no length cap; cover every substantive idea, argument, number, demo, example and Q&A point, each cited.
   - summary: one line (<= 160 chars) for the index.
   - tags: 3-8 lowercase kebab-case tags.
   - tldr: exactly 3 bullets (plain text with citations).
   - key_ideas_md: Markdown body of "Key ideas" (### subheadings allowed; paragraphs or bullets), with inline [[concept]] links and @mm:ss citations.
   - claims_md: bullets of notable claims, numbers and demos, each cited; flag "(captions unclear)" where relevant; mark speakers' own unverified figures as theirs.
   - tools_md: bullets "[[entity-slug]] — how it was used in the talk", or plain names for things too minor for a page.
   - takeaways_md: actionable takeaways for the audience (cited).
   - open_questions_md: open questions the talk raises, and tensions with OTHER talks only where evident from the TALKS list summaries (link them); otherwise "None identified yet."
   - related: slugs of the most related concept/entity pages and talks.
2. pages: the vocabulary pages this talk substantively adds to (typically 5-15). For each:
   - page: a VOCABULARY slug.
   - sources_line: one line on what this talk contributes to that page.
   - points: each {theme, speakers, text, timestamps}. theme = a short Title Case heading: REUSE an existing theme of that page from the EXISTING THEMES list when it fits, otherwise create a new one (themes are open-ended; a single-talk theme is fine). speakers = the speaker name(s) exactly as in the schedule entry who made the point. text = the point, self-contained, specific (numbers, examples, named tools), paraphrased, WITHOUT citations inside (put them in timestamps). If the point agrees with or contradicts another talk listed in TALKS, you may say so in the text and link that talk. timestamps = 1-4 paragraph timestamps (mm:ss).
   - guidance: actionable advice for the audience that the talk explicitly supports, each {text, timestamps}.
   Do not restate a page's definition; add what THIS talk says. Every point must have at least one timestamp.
3. new_concepts: only genuinely new concepts/entities NOT covered by any vocabulary slug or alias that matter beyond this one talk (at most 3, usually 0). Each with slug (kebab-case, not already used), type, name, aliases, definition (1-2 sentences), home_lane (one of the lanes listed), and points in the same shape as above.
4. issues: unclear captions, doubtful names, anything a reviewer should check; "" if none.

Lanes: __LANES__."""
INGEST_RULES = INGEST_RULES.replace("__WIKI__", WIKI_TITLE).replace("__AUDIENCE__", AUDIENCE).replace("__LANES__", ", ".join(LANES))

POINT = {"type": "object", "additionalProperties": False, "required": ["theme", "speakers", "text", "timestamps"],
         "properties": {"theme": {"type": "string"}, "speakers": {"type": "array", "items": {"type": "string"}},
                        "text": {"type": "string"}, "timestamps": {"type": "array", "items": {"type": "string"}}}}
GUIDE = {"type": "object", "additionalProperties": False, "required": ["text", "timestamps"],
         "properties": {"text": {"type": "string"}, "timestamps": {"type": "array", "items": {"type": "string"}}}}
INGEST_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["source_page", "pages", "new_concepts", "issues"],
    "properties": {
        "source_page": {"type": "object", "additionalProperties": False,
                        "required": ["summary", "tags", "tldr", "key_ideas_md", "claims_md", "tools_md", "takeaways_md", "open_questions_md", "related"],
                        "properties": {"summary": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}},
                                       "tldr": {"type": "array", "items": {"type": "string"}}, "key_ideas_md": {"type": "string"},
                                       "claims_md": {"type": "string"}, "tools_md": {"type": "string"}, "takeaways_md": {"type": "string"},
                                       "open_questions_md": {"type": "string"}, "related": {"type": "array", "items": {"type": "string"}}}},
        "pages": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                             "required": ["page", "sources_line", "points", "guidance"],
                                             "properties": {"page": {"type": "string"}, "sources_line": {"type": "string"},
                                                            "points": {"type": "array", "items": POINT},
                                                            "guidance": {"type": "array", "items": GUIDE}}}},
        "new_concepts": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                    "required": ["slug", "type", "name", "aliases", "definition", "home_lane", "points"],
                                                    "properties": {"slug": {"type": "string"}, "type": {"type": "string", "enum": ["concept", "entity"]},
                                                                   "name": {"type": "string"}, "aliases": {"type": "array", "items": {"type": "string"}},
                                                                   "definition": {"type": "string"}, "home_lane": {"type": "string"},
                                                                   "points": {"type": "array", "items": POINT}}}},
        "issues": {"type": "string"}}}


def ingest_system(ttl):
    cc = {"type": "ephemeral", "ttl": ttl} if ttl else {"type": "ephemeral"}
    return [
        {"type": "text", "text": INGEST_RULES},
        {"type": "text", "text": "VOCABULARY (concept/entity pages; link only these slugs):\n" + vocab_block()
                                  + "\n\nTALKS (all talks of the wiki; link only these slugs):\n" + talks_block(), "cache_control": cc},
        {"type": "text", "text": "EXISTING THEMES per page (reuse when they fit):\n" + themes_block(), "cache_control": cc},
    ]


def ingest_user(slug):
    t = TALKS[slug]
    sch = schedule_of(t)
    entry = {"event": event_name(slug), "title": t["title"], "track": t["track"], "session_type": t["session_type"], "keywords": t["keywords"],
             "speakers": [{"name": p["name"], "company": p["company"], "bio": p.get("bio", "")} for p in t["speakers"]]}
    if sch:
        entry.update(summary=clean(sch.get("summary")), description=clean(sch.get("description")))
    return (f"TALK SLUG: {slug}\nSCHEDULE ENTRY:\n{json.dumps(entry, ensure_ascii=False, indent=1)}\n\n"
            f"TRANSCRIPT (paragraph markers **[mm:ss]**):\n{talk(slug).text}")


def ingest_params(slug, model, ttl=None):
    p = dict(model=model, max_tokens=MAX_TOKENS, system=ingest_system(ttl),
             messages=[{"role": "user", "content": ingest_user(slug)}],
             output_config={"format": {"type": "json_schema", "schema": INGEST_SCHEMA}})
    if model == "claude-opus-4-8":
        p["thinking"] = {"type": "adaptive"}  # Opus 4.8 runs without thinking unless asked
    return p


def refusal_status(msg):
    sd = getattr(msg, "stop_details", None)
    cat = getattr(sd, "category", None) if sd else None
    return f"refusal:{cat or 'unknown'}"


# =============================================================================================== ingest: validate + render + apply
def speaker_label(slug, names):
    sp = TALKS[slug]["speakers"]
    out = []
    for n in names or []:
        m = next((p for p in sp if p["name"].lower() == n.lower().strip()), None) or \
            next((p for p in sp if p["name"].split()[-1].lower() in n.lower()), None)
        if m and m not in out:
            out.append(m)
    out = out or sp  # unknown name: attribute to the talk's speakers
    return " & ".join(f"**{p['name']}**" + (f" ({p['company']})" if p["company"] else "") for p in out)


def cite(slug, timestamps, report):
    links = []
    for ts in timestamps or []:
        l = talk(slug).link(ts)
        if l is None:
            report["dropped"].append(f"{slug}@{ts}")
        else:
            report["snapped"] += talk(slug).snap(ts)[1] != ts.strip()
            if l not in links:
                links.append(l)
    return f"([[{slug}]], " + ", ".join(links) + ")" if links else None


def render_source_page(slug, sp, report, model):
    t, tk = TALKS[slug], talk(slug)
    allowed = known_slugs() | set(TALKS)
    track_slug = "track-" + re.sub(r"[^a-z0-9]+", "-", t["track"].lower()).strip("-")

    def body(md):
        return strip_unknown_links(expand_citations(md or "", default_slug=slug, report=report), allowed, report).strip()
    dur = f"{t['duration_s'] // 3600}:{t['duration_s'] % 3600 // 60:02d}:{t['duration_s'] % 60:02d}" if t["duration_s"] >= 3600 \
        else f"{t['duration_s'] // 60}:{t['duration_s'] % 60:02d}"

    def q(s):
        return json.dumps(s, ensure_ascii=False)
    companies = sorted({p["company"] for p in t["speakers"] if p["company"]})
    fm = ["---", "type: source", f"summary: {q(sp['summary'][:200])}", "tags: [" + ", ".join(re.sub(r'[^a-z0-9-]', '', x.lower()) for x in sp["tags"] if x) + "]",
          f"title: {q(t['title'])}", f"event: {q(event_name(slug))}",
          "speakers: [" + ", ".join(q(f"[[{p['slug']}]]") for p in t["speakers"]) + "]",
          "companies: [" + ", ".join(q(c) for c in companies) + "]", f"track: {q(t['track'])}", f"lane: {lane_of(slug)}",
          f"session_type: {t['session_type']}", f"url: {q(t['url'])}", f"duration: {q(dur)}", f"published: {tk.published}",
          f"schedule_id: {t['schedule_id'] if t['schedule_id'] else 'null'}", f"raw: {q('[[' + t['raw'] + ']]')}",
          f"generated_by: {model}", "---", ""]
    head = [f"# {t['title']}", "",
            f"**Speakers:** " + ", ".join(f"[[{p['slug']}]]" + (f" ({p['company']})" if p["company"] else "") for p in t["speakers"])
            + f" · **Event:** [[event-{t['event']}|{event_name(slug)}]]"
            + f" · **Track:** [[{track_slug}]] · **Type:** {t['session_type']} · **Video:** [YouTube]({t['url']}) · **Transcript:** [[{t['raw']}]]", ""]
    rel = [r for r in sp["related"] if r in allowed and r != slug]
    secs_ = [("TL;DR", "\n".join("- " + body(x) for x in sp["tldr"][:3])), ("Key ideas", body(sp["key_ideas_md"])),
             ("Notable claims, numbers & demos", body(sp["claims_md"])), ("Tools & technologies mentioned", body(sp["tools_md"])),
             ("Practical takeaways", body(sp["takeaways_md"])),
             ("Open questions or disagreements with other talks", body(sp["open_questions_md"]) or "None identified yet."),
             ("Related pages", ", ".join(f"[[{r}]]" for r in dict.fromkeys(rel + [track_slug])))]
    out = fm + head
    for h, b in secs_:
        out += [f"## {h}", "", b, ""]
    return "\n".join(out)


def validate_ingest(slug, data):
    """Clean the model output: drop unknown pages / points without valid timestamps. Returns (data, report)."""
    report = {"snapped": 0, "dropped": [], "unlinked": [], "unknown_pages": [], "points": 0, "points_dropped": 0}
    pages, kp = [], known_pages()
    for pg in data.get("pages", []):
        if pg["page"] not in kp:
            report["unknown_pages"].append(pg["page"])
            continue
        pts = []
        for p in pg["points"]:
            c = cite(slug, p["timestamps"], report)
            report["points"] += 1
            if c is None:
                report["points_dropped"] += 1
                continue
            pts.append({**p, "cite": c})
        gd = [{**g, "cite": c} for g in pg["guidance"] if (c := cite(slug, g["timestamps"], report))]
        if pts or gd:
            pages.append({**pg, "points": pts, "guidance": gd})
    data["pages"] = pages
    for nc in data.get("new_concepts", []):
        nc["points"] = [{**p, "cite": c} for p in nc["points"] if (c := cite(slug, p["timestamps"], report))]
    return data, report


def insert_into_section(body, section, lines, theme=None):
    """Append lines at the end of '## section' (and of '### theme' inside it, created if missing)."""
    placeholder = re.compile(r"^_(No sources yet|None yet)\._\s*$\n?", re.M)
    m = re.search(rf"^## {re.escape(section)}\s*$", body, re.M)
    if not m:
        rel = re.search(r"^## (Sources|Related)\s*$", body, re.M)
        at = rel.start() if rel else len(body)
        body = body[:at] + f"## {section}\n\n" + body[at:]
        m = re.search(rf"^## {re.escape(section)}\s*$", body, re.M)
    start = m.end()
    nxt = re.search(r"^## ", body[start:], re.M)
    end = start + nxt.start() if nxt else len(body)
    sec = placeholder.sub("", body[start:end])
    if theme:
        tm = re.search(rf"^### {re.escape(theme)}\s*$", sec, re.M | re.I)
        if tm:
            tn = re.search(r"^###? ", sec[tm.end():], re.M)
            tend = tm.end() + tn.start() if tn else len(sec)
            chunk = sec[tm.end():tend].rstrip("\n") + "\n" + "\n".join(lines) + "\n\n"
            sec = sec[:tm.end()] + chunk + sec[tend:].lstrip("\n")
        else:
            sec = sec.rstrip("\n") + f"\n\n### {theme}\n" + "\n".join(lines) + "\n\n"
    else:
        sec = sec.rstrip("\n") + "\n" + "\n".join(lines) + "\n\n"
    sec = "\n" + sec.lstrip("\n")
    return body[:start] + sec + body[end:]


def fix_sources(fm_text, body):
    """source_count = Sources list length; add missing cited sources to the list."""
    srcs = {p.stem for p in (WIKI / "sources").glob("*.md")}
    cited = {s for s in LINK.findall(body) if s in srcs}
    m = re.search(r"(?ms)^## Sources\s*\n(.*?)(?=^## |\Z)", body)
    listed = {s for s in LINK.findall(m.group(1)) if s in srcs} if m else set()
    missing = sorted(cited - listed)
    if missing:
        body = insert_into_section(body, "Sources", [f"- [[{s}]]" for s in missing])
    fm_text = re.sub(r"(?m)^source_count: .*$", f"source_count: {len(cited | listed)}", fm_text)
    return fm_text, body


def mark_stale(fm_text):
    """A restructured page that receives new bullets is queued for another restructure pass."""
    if re.search(r"(?m)^restructured: ", fm_text) and not re.search(r"(?m)^needs_restructure: ", fm_text):
        fm_text = fm_text[: fm_text.rfind("\n---")] + "\nneeds_restructure: true" + fm_text[fm_text.rfind("\n---"):]
    return fm_text


def append_to_page(page_slug, talk_slug, pts, guidance, sources_line):
    p = page_path(page_slug)
    txt = p.read_text()
    end = txt.find("\n---", 4) + 4
    fm, body = txt[:end], txt[end:]
    if re.search(rf"^- \[\[{re.escape(talk_slug)}\]\]", body, re.M):
        return False  # already applied (idempotent)
    by_theme = {}
    for pt in pts:
        by_theme.setdefault(pt["theme"].strip() or "Other", []).append(
            f"- {speaker_label(talk_slug, pt['speakers'])}: {pt['text'].strip()} {pt['cite']}")
    for th, lines in by_theme.items():
        body = insert_into_section(body, "What the talks say", lines, theme=th)
    if guidance:
        body = insert_into_section(body, "Practical guidance", [f"- {g['text'].strip()} {g['cite']}" for g in guidance])
    body = insert_into_section(body, "Sources", [f"- [[{talk_slug}]] — {sources_line.strip()}"])
    fm, body = fix_sources(mark_stale(fm), body)
    p.write_text(fm + body)
    return True


def append_points(page_slug, talk_slug, pts, sources_line):
    """Append a talk's points to a page even if the talk already contributed to it (proposals folded into
    existing pages). Idempotent: a point whose text is already on the page is skipped. Returns points added."""
    p = page_path(page_slug)
    txt = p.read_text()
    end = txt.find("\n---", 4) + 4
    fm, body = txt[:end], txt[end:]
    added = 0
    for pt in pts:
        if pt["text"].strip()[:80] in body:
            continue
        line = f"- {speaker_label(talk_slug, pt['speakers'])}: {pt['text'].strip()} {pt['cite']}"
        body = insert_into_section(body, "What the talks say", [line], theme=pt["theme"].strip() or "Other")
        added += 1
    if not re.search(rf"^- \[\[{re.escape(talk_slug)}\]\]", body, re.M):
        body = insert_into_section(body, "Sources", [f"- [[{talk_slug}]] — {sources_line.strip()}"])
    fm, body = fix_sources(mark_stale(fm) if added else fm, body)
    p.write_text(fm + body)
    return added


def apply_ingest(slug, data, model, cost, batch):
    """Write the source page, append bullets, store proposals, log. Idempotent: returns False if already done."""
    if talk_done(slug):
        return False
    data, rep = validate_ingest(slug, data)
    srep = {"snapped": 0, "dropped": [], "unlinked": []}
    (WIKI / f"sources/{slug}.md").write_text(render_source_page(slug, data["source_page"], srep, model))
    touched = [slug]
    for pg in data["pages"]:
        if append_to_page(pg["page"], slug, pg["points"], pg["guidance"], pg["sources_line"]):
            touched.append(pg["page"])
    props = [nc for nc in data.get("new_concepts", []) if nc["points"]]
    if props:
        with PROPOSALS.open("a") as f:
            for nc in props:
                f.write(json.dumps({"talk": slug, "lane": lane_of(slug), **nc}, ensure_ascii=False) + "\n")
    lane = lane_of(slug)
    log = WIKI / f"_meta/log-{lane}.md"
    if not log.exists():
        log.write_text(f"# Log — {lane}\n")
    drop = rep["dropped"] + srep["dropped"]
    with log.open("a") as f:
        f.write(f"\n## [{TODAY}] ingest | {TALKS[slug]['title']}\n- source: [[{slug}]]\n- touched: " + ", ".join(f"[[{x}]]" for x in touched)
                + ("\n- proposals: " + ", ".join(nc["slug"] for nc in props) if props else "")
                + f"\n- model: {model}{' (batch)' if batch else ''}, ${cost:.2f}"
                + f"\n- validation: {rep['points'] - rep['points_dropped']}/{rep['points']} points kept, "
                  f"{rep['snapped'] + srep['snapped']} timestamps snapped, {len(drop)} citations dropped, "
                  f"unknown pages: {', '.join(rep['unknown_pages']) or 'none'}\n")
        if data.get("issues"):
            f.write(f"- issues: {data['issues'].strip()[:800]}\n")
    return True


# =============================================================================================== API calls
_CLIENT = None


def client():
    """One long-lived client: a temporary client can be garbage-collected (closing its sockets) while a
    results stream is still being read."""
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = anthropic.Anthropic(max_retries=4)
    return _CLIENT


def with_retries(fn, tries=5):
    for i in range(tries):
        try:
            return fn()
        except (anthropic.APIConnectionError, OSError) as e:
            if i == tries - 1:
                raise
            print(f"  … network error ({type(e).__name__}: {e}); retrying in {10 * (i + 1)}s")
            time.sleep(10 * (i + 1))
        except Exception as e:  # httpx2 read errors surface as their own types
            if "ReadError" not in type(e).__name__ and "RemoteProtocolError" not in type(e).__name__ or i == tries - 1:
                raise
            print(f"  … network error ({type(e).__name__}); retrying in {10 * (i + 1)}s")
            time.sleep(10 * (i + 1))


def download_results(batch_id):
    return with_retries(lambda: list(client().messages.batches.results(batch_id)))


def call(params, phase, lane, item):
    """Synchronous streamed call with structured output -> (data, model, cost, usage, error)."""
    t0 = time.time()
    try:
        with client().messages.stream(**params) as s:
            msg = s.get_final_message()
    except anthropic.APIStatusError as e:
        log_cost(phase, lane, item, params["model"], f"error {e.status_code}", None, time.time() - t0, False)
        return None, params["model"], 0.0, None, f"{e.status_code}: {e.message}"
    status = refusal_status(msg) if msg.stop_reason == "refusal" else (msg.stop_reason or "ok")
    cost = log_cost(phase, lane, item, msg.model, status, msg.usage, time.time() - t0, False)
    if msg.stop_reason == "refusal":
        return None, msg.model, cost, msg.usage, status
    if msg.stop_reason == "max_tokens":
        return None, msg.model, cost, msg.usage, "stop_reason=max_tokens"
    text = next((b.text for b in msg.content if b.type == "text"), "")
    try:
        return json.loads(text), msg.model, cost, msg.usage, None
    except json.JSONDecodeError as e:
        return None, msg.model, cost, msg.usage, f"invalid JSON: {e}"


def custom_id(kind, key):
    return f"{kind}-" + hashlib.sha1(key.encode()).hexdigest()[:16]


def batch_submit(st, kind, items, make_params):
    """items: list of keys (talk or page slugs). Submits one batch; stores ids in the state."""
    reqs, mapping = [], {}
    for k in items:
        cid = custom_id(kind, k)
        mapping[cid] = k
        reqs.append(Request(custom_id=cid, params=MessageCreateParamsNonStreaming(**make_params(k))))
    b = client().messages.batches.create(requests=reqs)
    st["batches"].append({"id": b.id, "kind": kind, "created": datetime.now().isoformat(timespec="seconds"),
                          "model": reqs[0]["params"]["model"], "items": mapping, "applied": [], "failed": [], "ended": False})
    save_state(st)
    print(f"submitted batch {b.id}: {len(reqs)} {kind} requests")


def in_flight(st, kind):
    return {k for b in st["batches"] if b["kind"] == kind and not b["ended"] for k in b["items"].values()}


def refusal_split(st, kind, keys, model):
    """Split keys into (primary, fallback, given_up) according to earlier batch refusals."""
    ref = st.get("refused", {}).get(kind, {})
    prim, fb, gone = [], [], []
    for k in keys:
        tried = ref.get(k, [])
        if FALLBACK_MODEL in tried:
            gone.append(k)
        elif model in tried:
            fb.append(k)
        else:
            prim.append(k)
    return prim, fb, gone


def call_with_fallback(make_params, model, phase, lane, item):
    """Synchronous call; on a safety refusal retry once on FALLBACK_MODEL."""
    data, served, cost, usage, err = call(make_params(model), phase, lane, item)
    if err and err.startswith("refusal") and model != FALLBACK_MODEL:
        print(f"  … {item}: {err} on {model}; retrying on {FALLBACK_MODEL}")
        data, served, cost2, usage, err = call(make_params(FALLBACK_MODEL), phase, lane, item)
        cost += cost2
    return data, served, cost, usage, err


def batch_collect(st, kind, apply_fn, wait):
    """Poll unfinished batches of this kind; apply finished results idempotently."""
    while True:
        pending = [b for b in st["batches"] if b["kind"] == kind and not b["ended"]]
        if not pending:
            return
        for b in pending:
            info = with_retries(lambda: client().messages.batches.retrieve(b["id"]))
            rc = info.request_counts
            print(f"batch {b['id']} {info.processing_status}: {rc.succeeded} ok, {rc.errored} errored, {rc.processing} processing")
            if info.processing_status != "ended":
                continue
            results = download_results(b["id"])  # fully downloaded first: slow file writes never hold the stream open
            for r in results:
                key = b["items"].get(r.custom_id)
                if key is None or r.custom_id in b["applied"]:
                    continue
                if r.result.type != "succeeded":
                    log_cost(kind, "-", key, b["model"], r.result.type, None, 0, True)
                    print(f"  ✗ {key}: {r.result.type}; will be resubmitted")
                    b["failed"].append(r.custom_id)
                    b["applied"].append(r.custom_id)
                    save_state(st)
                    continue
                msg = r.result.message
                status = refusal_status(msg) if msg.stop_reason == "refusal" else (msg.stop_reason or "ok")
                cost = log_cost(kind, lane_of(key) if kind == "ingest" else "-", key, msg.model, status, msg.usage, 0, True)
                text = next((c.text for c in msg.content if c.type == "text"), "")
                try:
                    data = json.loads(text) if msg.stop_reason not in ("refusal", "max_tokens") else None
                except json.JSONDecodeError:
                    data = None
                if data is None:
                    if msg.stop_reason == "refusal":
                        st.setdefault("refused", {}).setdefault(kind, {}).setdefault(key, []).append(b["model"])
                        print(f"  ✗ {key}: {status} on {b['model']}; will be resubmitted on {FALLBACK_MODEL}"
                              if b["model"] != FALLBACK_MODEL else f"  ✗ {key}: {status} on the fallback model too; skipped (see status)")
                    else:
                        print(f"  ✗ {key}: stop_reason={msg.stop_reason}; will be resubmitted")
                    b["failed"].append(r.custom_id)
                else:
                    apply_fn(key, data, msg.model, cost, True)
                    print(f"  ✓ {key}: ${cost:.2f}")
                b["applied"].append(r.custom_id)
                save_state(st)
            b["ended"] = True
            save_state(st)
        if not wait or not [b for b in st["batches"] if b["kind"] == kind and not b["ended"]]:
            return
        time.sleep(60)


# =============================================================================================== commands
def cmd_model_test(a):
    slugs = a.talks.split(",")
    models = [MODEL_IDS.get(m, m) for m in a.models.split(",")]
    outdir = ROOT / "tools/model-test"
    outdir.mkdir(exist_ok=True)
    jobs = [(s, m) for s in slugs for m in models]
    print("model-test:", jobs)
    if a.dry_run:
        p = ingest_params(slugs[0], models[0])
        print(f"system blocks: {[len(b['text']) for b in p['system']]} chars; user: {len(p['messages'][0]['content'])} chars")
        return
    rows = []

    def run(job):
        s, m = job
        t0 = time.time()
        data, served, cost, usage, err = call(ingest_params(s, m), "model-test", lane_of(s), s)
        d = outdir / s
        d.mkdir(exist_ok=True)
        short = next((k for k, v in MODEL_IDS.items() if v == m), m)
        if err:
            (d / f"{short}.error.txt").write_text(err)
            return (s, short, cost, time.time() - t0, err, None)
        (d / f"{short}.json").write_text(json.dumps(data, ensure_ascii=False, indent=1))
        vdata, rep = validate_ingest(s, json.loads(json.dumps(data)))
        srep = {"snapped": 0, "dropped": [], "unlinked": []}
        (d / f"{short}.source.md").write_text(render_source_page(s, data["source_page"], srep, served))
        bl = []
        for pg in vdata["pages"]:
            bl.append(f"\n## [[{pg['page']}]] — {pg['sources_line']}")
            bl += [f"- ({p['theme']}) {speaker_label(s, p['speakers'])}: {p['text']} {p['cite']}" for p in pg["points"]]
            bl += [f"- (guidance) {g['text']} {g['cite']}" for g in pg["guidance"]]
        bl += [f"\n## NEW: {nc['slug']} ({nc['type']}) — {nc['definition']}" for nc in vdata.get("new_concepts", [])]
        (d / f"{short}.bullets.md").write_text(f"# Bullets for {s} ({served})\n" + "\n".join(bl) + f"\n\nissues: {data.get('issues', '')}\n")
        u = usage.model_dump()
        stats = dict(words=len((d / f"{short}.source.md").read_text().split()), pages=len(vdata["pages"]), points=rep["points"],
                     kept=rep["points"] - rep["points_dropped"], snapped=rep["snapped"] + srep["snapped"],
                     dropped=len(rep["dropped"] + srep["dropped"]), unknown=len(rep["unknown_pages"]),
                     new=len(vdata.get("new_concepts", [])), out_tokens=u["output_tokens"],
                     in_tokens=u["input_tokens"] + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0))
        return (s, short, cost, time.time() - t0, None, stats)

    with ThreadPoolExecutor(max_workers=3) as ex:
        rows = list(ex.map(run, jobs))
    lines = ["| talk | model | cost | time | words | pages | points kept | ts snapped | cites dropped | unknown pages | new concepts | in tok | out tok |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for s, m, c, dt, err, st in rows:
        if err:
            lines.append(f"| {s[:40]} | {m} | ${c:.2f} | {dt:.0f}s | ERROR: {err[:80]} |||||||||")
        else:
            lines.append(f"| {s[:40]} | {m} | ${c:.2f} | {dt:.0f}s | {st['words']} | {st['pages']} | {st['kept']}/{st['points']} | {st['snapped']} | "
                         f"{st['dropped']} | {st['unknown']} | {st['new']} | {st['in_tokens']} | {st['out_tokens']} |")
    (outdir / "summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"\nOutputs in {outdir.relative_to(ROOT)}/<talk>/<model>.(source.md|bullets.md|json). Total ${sum(r[2] for r in rows):.2f}")


def todo_talks(a):
    if a.only:
        bad = [s for s in a.only.split(",") if s not in TALKS]
        if bad:
            sys.exit(f"unknown talk slugs: {bad}")
        return [s for s in a.only.split(",") if not talk_done(s)]
    lanes = a.lane or list(LANES_WITH_KEYNOTE)
    out = []
    for l in lanes:
        todo = [s for s in LANES_WITH_KEYNOTE[l] if (not a.event or TALKS[s]["event"] == a.event) and not talk_done(s)]
        out += todo[: a.limit] if a.limit else todo
    return out


def cmd_ingest(a):
    model = MODEL_IDS.get(a.model, a.model) if a.model else MODELS["ingest"]
    st = load_state()
    if a.batch and not a.dry_run:
        batch_collect(st, "ingest", apply_ingest, wait=False)  # apply anything that finished since last run
    todo = [s for s in todo_talks(a) if s not in in_flight(st, "ingest")]
    print(f"ingest ({model}{', batch' if a.batch else ''}): {len(todo)} talks to submit; in flight: {len(in_flight(st, 'ingest'))}")
    if a.dry_run:
        print("\n".join(todo))
        return
    if a.batch:
        for _ in range(3):  # primary batch, then a fallback batch for refused talks
            prim, fb, gone = refusal_split(st, "ingest", todo, model)
            if prim:
                batch_submit(st, "ingest", prim, lambda s: ingest_params(s, model, ttl="1h"))
            if fb:
                batch_submit(st, "ingest", fb, lambda s: ingest_params(s, FALLBACK_MODEL, ttl="1h"))
            batch_collect(st, "ingest", apply_ingest, wait=a.wait)
            if gone:
                print(f"refused on both {model} and {FALLBACK_MODEL} (not retried): {gone}")
            todo = [s for s in todo_talks(a) if s not in in_flight(st, "ingest") and s not in gone]
            if not a.wait or not todo:
                break
    else:
        def run(s):
            data, served, cost, _, err = call_with_fallback(lambda m: ingest_params(s, m), model, "ingest", lane_of(s), s)
            return s, data, served, cost, err
        with ThreadPoolExecutor(max_workers=4) as ex:
            for s, data, served, cost, err in ex.map(run, todo):
                if err:
                    print(f"  ✗ {s}: {err}")
                    continue
                apply_ingest(s, data, served, cost, False)
                print(f"  ✓ {s}: ${cost:.2f}")
    n = sum(1 for s in TALKS if talk_done(s))
    commit(f"build(ingest): {n}/{len(TALKS)} talks done")


# ---------------------------------------------------------------------------------------------- reconcile (Phase 3a)
RECONCILE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["decisions", "log"], "properties": {
    "decisions": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                             "required": ["item", "action", "target_slug", "type", "name", "aliases", "definition", "home_lane", "parent"],
                                             "properties": {"item": {"type": "string"}, "action": {"type": "string", "enum": ["create", "map"]},
                                                            "target_slug": {"type": "string"}, "type": {"type": "string", "enum": ["concept", "entity"]},
                                                            "name": {"type": "string"}, "aliases": {"type": "array", "items": {"type": "string"}},
                                                            "definition": {"type": "string"}, "home_lane": {"type": "string"}, "parent": {"type": "string"}}}},
    "log": {"type": "string"}}}


def reconcile_inputs():
    vocab = {v["slug"] for v in parse_vocabulary()}
    items = []
    for line in PROPOSALS.read_text().splitlines() if PROPOSALS.exists() else []:
        p = json.loads(line)
        items.append({"item": f"proposal:{p['slug']}", "from_talk": p["talk"], "type": p["type"], "name": p["name"],
                      "aliases": p["aliases"], "definition": p["definition"], "home_lane": p["home_lane"], "points": len(p["points"])})
    for s in sorted(known_pages() - vocab):  # pages created by agents but not yet in the vocabulary
        fm, body = read_frontmatter(page_path(s))
        items.append({"item": f"page:{s}", "type": fm.get("type"), "summary": fm.get("summary"), "home_lane": fm.get("home_lane"),
                      "aliases": fm.get("aliases"), "sources": int(fm.get("source_count", 0) or 0)})
    for p in sorted((WIKI / "_inbox").glob("*.md")):
        tgt = p.stem.split("--")[0]
        if not page_path(tgt):
            items.append({"item": f"inbox:{p.name}", "proposed_slug": tgt, "first_note": p.read_text()[:600]})
    # dedupe proposals with the same slug
    seen, out = set(), []
    for it in items:
        if it["item"] in seen:
            continue
        seen.add(it["item"])
        out.append(it)
    return out


def cmd_reconcile(a):
    items = reconcile_inputs()
    print(f"reconcile: {len(items)} items")
    if a.dry_run or not items:
        print(json.dumps(items, indent=1, ensure_ascii=False)[:3000])
        return
    model = MODEL_IDS.get(a.model, a.model) if a.model else MODELS["reconcile"]
    prompt = (f"Reconcile new concept/entity candidates for an Obsidian LLM wiki ({WIKI_TITLE}). For EACH item decide:\n"
              "- action 'map': it duplicates or belongs inside an existing vocabulary page; target_slug = that existing slug "
              "(its name becomes an alias there).\n- action 'create': it deserves its own page; target_slug = the canonical kebab-case slug "
              "(for 'page:' items keep the existing slug unless it should merge with another candidate); give type, name, aliases, a 1-2 sentence "
              "definition, home_lane (one of the lanes) and parent (an existing slug or '').\nMerge candidates that are the same idea into ONE create "
              "(the others 'map' to it). Be strict: a page must matter beyond one talk. For 'map' items, fill type/name/definition/home_lane from "
              "the target and aliases with the candidate's names.\nLanes: " + ", ".join(LANES) + "\n\nVOCABULARY:\n" + vocab_block()
              + "\n\nCANDIDATES:\n" + json.dumps(items, ensure_ascii=False, indent=1))
    data, served, cost, _, err = call(dict(model=model, max_tokens=32000, messages=[{"role": "user", "content": prompt}],
                                           output_config={"format": {"type": "json_schema", "schema": RECONCILE_SCHEMA}}),
                                      "reconcile", "orchestrator", "reconcile")
    if err:
        sys.exit(f"reconcile failed: {err}")
    (ROOT / "tools/reconcile-decisions.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
    apply_reconcile(data)
    with (WIKI / "_meta/log-orchestrator.md").open("a") as f:
        f.write(f"\n## [{TODAY}] reconcile | Phase 3a ({served}, ${cost:.2f})\n{data['log'].strip()}\n")
    commit("build(reconcile): vocabulary updated")


def add_vocab_row(d):
    vp = WIKI / "_meta/vocabulary.md"
    txt = vp.read_text()
    if re.search(rf"^\| {re.escape(d['target_slug'])} \|", txt, re.M):
        return
    row = (f"| {d['target_slug']} | {d['type']} | {d['name']} | {'; '.join(d['aliases'])} | {d['parent'] if d['parent'] in known_pages() else ''} | "
           f"{d['home_lane'] if d['home_lane'] in LANES else next(iter(LANES))} | {d['definition'].replace('|', '/')} (Added in Phase 3.) |")
    hdr = "## Entities" if d["type"] == "entity" else "## Concepts"
    i = txt.find(hdr)
    nxt = txt.find("\n## ", i + 3)
    seg_end = nxt if nxt != -1 else len(txt)
    seg = txt[i:seg_end].rstrip("\n") + "\n" + row + "\n\n"
    vp.write_text(txt[:i] + seg + txt[seg_end:].lstrip("\n"))


def add_alias(slug, names):
    p = page_path(slug)
    txt = p.read_text()
    m = re.search(r"(?m)^aliases: \[(.*)\]$", txt)
    cur = [x.strip().strip('"') for x in re.findall(r'"[^"]*"', m.group(1))] if m else []
    new = cur + [n for n in names if n and n.lower() not in {c.lower() for c in cur}]
    line = "aliases: [" + ", ".join(json.dumps(x, ensure_ascii=False) for x in new) + "]"
    p.write_text(txt.replace(m.group(0), line) if m else txt.replace("\n---", f"\n{line}\n---", 1))


def apply_reconcile(data):
    for d in data["decisions"]:
        kind, _, key = d["item"].partition(":")
        if d["action"] == "create":
            add_vocab_row(d)
            if kind == "page" and key != d["target_slug"] and page_path(key):
                d = {**d, "action": "map"}  # renamed: treat as a map from the old slug
        if d["action"] == "create":
            continue
        tgt = d["target_slug"]
        if kind == "page" and page_path(key) and tgt != key:
            fold_page_into(key, tgt)
        elif kind == "inbox":
            src = WIKI / "_inbox" / key
            if src.exists():
                src.rename(WIKI / "_inbox" / f"{tgt}--{src.stem.split('--')[-1]}-from-{src.stem.split('--')[0]}.md")
        elif kind == "proposal":
            pass  # proposal bullets are folded by 'merge' into target_slug
    subprocess.run([sys.executable, "gen_stubs.py"], cwd=ROOT / "tools", check=False)
    for d in data["decisions"]:
        if d["action"] == "map" and page_path(d["target_slug"]):
            add_alias(d["target_slug"], [d["name"]] + d["aliases"])


def fold_page_into(old, new):
    """Move an agent-created page's bullets into another page (append mode), rewrite links, delete the old page."""
    op, np_ = page_path(old), page_path(new)
    if not np_:
        return
    _, ob = read_frontmatter(op)
    m = re.search(r"(?ms)^## What the talks say\s*\n(.*?)(?=^## |\Z)", ob)
    if m:
        txt = np_.read_text()
        end = txt.find("\n---", 4) + 4
        fm, body = txt[:end], txt[end:]
        bullets = [l for l in m.group(1).splitlines() if l.startswith("- ")]
        if bullets:
            body = insert_into_section(body, "What the talks say", bullets, theme=old.replace("-", " ").title())
        fm, body = fix_sources(fm, body)
        np_.write_text(fm + body)
    for p in WIKI.rglob("*.md"):
        t = p.read_text()
        t2 = re.sub(rf"\[\[{re.escape(old)}(\|[^\]]*)?\]\]", lambda x: f"[[{new}{x.group(1) or ''}]]", t)
        if t2 != t:
            p.write_text(t2)
    op.unlink()


# ---------------------------------------------------------------------------------------------- merge (Phase 3, no LLM)
def cmd_merge(a):
    """Fold leftover inbox notes (from the agentic run) and proposal bullets into their pages, in append mode."""
    decisions = json.loads((ROOT / "tools/reconcile-decisions.json").read_text())["decisions"] if (ROOT / "tools/reconcile-decisions.json").exists() else []
    target = {d["item"].split(":", 1)[1]: d["target_slug"] for d in decisions if d["item"].startswith("proposal:")}
    n_inbox = n_prop = 0
    report = {"snapped": 0, "dropped": [], "unlinked": []}
    for p in sorted((WIKI / "_inbox").glob("*.md")):
        tgt = p.stem.split("--")[0]
        if not page_path(tgt):
            print(f"  ! no page for {p.name}; run reconcile first")
            continue
        if a.dry_run:
            print(f"  fold {p.name} -> {tgt}")
            continue
        for block in re.split(r"(?m)^(?=## \[)", p.read_text()):
            hm = re.match(r"## \[[^\]]*\] from [^|]*\| \[\[([a-z0-9-]+)\]\]", block)
            if not hm:
                continue
            tslug = hm.group(1)
            lines = [l for l in block.splitlines()[1:] if l.startswith("- ")]
            by_theme = {}
            for l in lines:
                tm = re.match(r"- theme: (.+?) — (.*)$", l)
                th, rest = (tm.group(1).strip(), tm.group(2)) if tm else ("From other tracks", l[2:])
                by_theme.setdefault(th, []).append("- " + rest)
            pp = page_path(tgt)
            txt = pp.read_text()
            end = txt.find("\n---", 4) + 4
            fm, body = txt[:end], txt[end:]
            for th, ls in by_theme.items():
                body = insert_into_section(body, "What the talks say", ls, theme=th)
            if not re.search(rf"^- \[\[{re.escape(tslug)}\]\]", body, re.M):
                body = insert_into_section(body, "Sources", [f"- [[{tslug}]] — " + ", ".join(by_theme)])
            fm, body = fix_sources(fm, body)
            pp.write_text(fm + body)
        p.unlink()
        n_inbox += 1
    if PROPOSALS.exists():
        done = WIKI / "_meta/proposals-merged.jsonl"
        remaining = []
        for line in PROPOSALS.read_text().splitlines():
            pr = json.loads(line)
            tgt = target.get(pr["slug"], pr["slug"])
            if not page_path(tgt):
                print(f"  ! proposal {pr['slug']} has no page ({tgt}); kept for a later run (reconcile first)")
                remaining.append(line)
                continue
            if a.dry_run:
                print(f"  proposal {pr['slug']} ({pr['talk']}) -> {tgt}")
                continue
            n = append_points(tgt, pr["talk"], pr["points"], pr["name"])
            print(f"  proposal {pr['slug']} -> {tgt}: {n}/{len(pr['points'])} points added")
            with done.open("a") as f:
                f.write(line + "\n")
            n_prop += 1
        if not a.dry_run:
            if remaining:
                PROPOSALS.write_text("\n".join(remaining) + "\n")
            else:
                PROPOSALS.unlink()
    if not a.dry_run:
        with (WIKI / "_meta/log-orchestrator.md").open("a") as f:
            f.write(f"\n## [{TODAY}] merge | Phase 3: {n_inbox} inbox files and {n_prop} proposals folded in append mode (script)\n")
        commit(f"build(merge): {n_inbox} inbox files, {n_prop} proposals")


# ---------------------------------------------------------------------------------------------- restructure (Phase 3b)
RESTRUCTURE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["summary", "body_md", "issues"],
                      "properties": {"summary": {"type": "string"}, "body_md": {"type": "string"}, "issues": {"type": "string"}}}
RESTRUCTURE_RULES = f"""You restructure ONE concept or entity page of an Obsidian LLM wiki about {WIKI_TITLE} (readers: {AUDIENCE}). The page was built in append mode (one bullet per point per talk, grouped by theme), or is an earlier synthesis followed by newly appended bullets. Turn it into a real synthesis using the full evidence: the page and the source pages of every talk it cites. When the talks come from several events, say which event a view comes from where it matters (e.g. how views changed between events)."""
RESTRUCTURE_RULES += """

RULES
- Keep the first line "# <Name>" and a 1-3 sentence definition under it (improve it if the talks support a better one).
- KEEP SPEAKER ATTRIBUTION inside each section ("**Name** (Company) argues…", "Both **A** and **B**…").
- KEEP EVERY CITATION. Citations are written compactly: ([[talk-slug]] @12:34 @15:02; [[other-talk]] @3:10). Keep this compact form; group a talk's timestamps after its slug. Only use timestamps that appear in the page or in that talk's source page. Do not drop any substantive claim: when two bullets say the same thing, merge them and keep both citations.
- Never invent facts or citations. Your own conclusions are marked "(wiki synthesis)" and cite what they rest on.
- Links: keep [[slug]] links; add links only to slugs that appear in the inputs.
- Practical guidance: deduplicate; each bullet cited or marked "(wiki synthesis)".
- Sources: one line per cited talk ("- [[talk-slug]] — what it contributes"); every talk cited anywhere on the page must be listed.
- End with "## Related" (keep the existing links).
- Output body_md = the whole page body WITHOUT frontmatter, starting with "# <Name>".
"""
CONCEPT_LAYOUT = """LAYOUT (concept page): "## What the talks say" organized by THEME (### per theme, merging overlapping append-mode themes, ordered from foundational to specific), as synthesis prose or tight bullets; then "## Where speakers disagree" when sources conflict (who says what, and why their contexts differ); then "## Practical guidance", "## Sources", "## Related"."""
ENTITY_LAYOUT = """LAYOUT (entity page, tool-oriented): "## What it is"; "## How speakers used it" (### per use case); "## Strengths"; "## Limitations and risks" (security findings especially); "## Alternatives and comparisons"; "## Where speakers disagree" (only when sources conflict); then "## Practical guidance", "## Sources", "## Related". Speaker attribution and citations inside every section."""


def restructure_jobs():
    jobs = []
    srcs = {p.stem for p in (WIKI / "sources").glob("*.md")}
    for d, kind in (("concepts", "concept"), ("entities", "entity")):
        for p in sorted((WIKI / d).glob("*.md")):
            fm, body = read_frontmatter(p)
            cited = sorted({s for s in LINK.findall(body) if s in srcs})
            if len(cited) >= 5 and (not fm.get("restructured") or fm.get("needs_restructure")):
                jobs.append((p.stem, kind, cited))
    return jobs


def restructure_params(slug, model, ttl=None):
    p = page_path(slug)
    kind = "entity" if p.parent.name == "entities" else "concept"
    fm, body = read_frontmatter(p)
    srcs = sorted({s for s in LINK.findall(body) if (WIKI / f"sources/{s}.md").exists()})
    if fm.get("restructured"):
        kind += (f" (RE-RESTRUCTURE: this page was already restructured on {fm['restructured']}. Since then new talks appended "
                 "attributed bullets (under '## What the talks say' and its ### themes, a section added before Sources if the layout "
                 "had none) plus Practical guidance and Sources lines. Integrate those bullets into the layout, keep every existing "
                 "citation, and output the page in the standard layout for its type)")
    docs = "\n\n".join(f"=== SOURCE PAGE [[{s}]] ===\n" + compact_citations((WIKI / f'sources/{s}.md').read_text()) for s in srcs)
    cc = {"type": "ephemeral", "ttl": ttl} if ttl else {"type": "ephemeral"}
    return dict(model=model, max_tokens=MAX_TOKENS, **({"thinking": {"type": "adaptive"}} if model == "claude-opus-4-8" else {}),
                system=[{"type": "text", "text": RESTRUCTURE_RULES + "\n" + CONCEPT_LAYOUT + "\n\n" + ENTITY_LAYOUT, "cache_control": cc}],
                messages=[{"role": "user", "content": f"PAGE TYPE: {kind}\nPAGE SLUG: {slug}\n\n=== PAGE (append mode) ===\n"
                           + compact_citations(body) + "\n\n" + docs}],
                output_config={"format": {"type": "json_schema", "schema": RESTRUCTURE_SCHEMA}})


def apply_restructure(slug, data, model, cost, batch):
    p = page_path(slug)
    txt = p.read_text()
    end = txt.find("\n---", 4) + 4
    fm, old = txt[:end], txt[end:]
    if re.search(r"(?m)^restructured: ", fm) and not re.search(r"(?m)^needs_restructure: ", fm):
        return False
    outdir = ROOT / "tools/restructure-out"
    outdir.mkdir(exist_ok=True)
    (outdir / f"{slug}.json").write_text(json.dumps({"model": model, **data}, ensure_ascii=False, indent=1))
    rep = {"snapped": 0, "dropped": [], "unlinked": []}
    page_talks = sorted({s for s in LINK.findall(old) if s in TALKS})
    new = strip_unknown_links(expand_citations(data["body_md"], report=rep, candidates=page_talks), known_slugs() | set(TALKS), rep)
    before, after = cited_pairs(old), cited_pairs(new)
    lost = before - after
    if len(lost) > 0.15 * len(before):
        print(f"  ✗ {slug}: rejected, {len(lost)}/{len(before)} citations lost; page kept as is (output in tools/restructure-out/)")
        with (WIKI / "_meta/log-orchestrator.md").open("a") as f:
            f.write(f"\n## [{TODAY}] restructure | {slug} REJECTED ({len(lost)}/{len(before)} citations lost; {model})\n")
        return False
    reattached = []
    if lost:  # re-attach, verbatim, the original bullets that carried the lost citations
        for line in old.splitlines():
            if line.lstrip().startswith("- ") and cited_pairs(line) & lost and line not in reattached:
                reattached.append(line.strip())
        if reattached:
            new = insert_into_section(new.rstrip() + "\n", "Further evidence",
                                      ["_Points from the append-mode page whose citations the synthesis above dropped; kept verbatim._", ""] + reattached)
        lost = before - cited_pairs(new)
    fm = re.sub(r"(?m)^summary: .*$", "summary: " + json.dumps(data["summary"][:200], ensure_ascii=False), fm)
    fm = re.sub(r"(?m)^(restructured|needs_restructure): .*\n", "", fm)
    fm = fm.replace("\n---", f"\nrestructured: {TODAY}\n---", 1) if fm.startswith("---\n") else fm
    fm, new = fix_sources(fm, "\n" + new.strip() + "\n")
    p.write_text(fm + new)
    with (WIKI / "_meta/log-orchestrator.md").open("a") as f:
        f.write(f"\n## [{TODAY}] restructure | [[{slug}]] ({model}{' batch' if batch else ''}, ${cost:.2f}; "
                f"{len(cited_pairs(new))} citations, {len(reattached)} bullets re-attached, {len(lost)} still lost, {len(rep['dropped'])} dropped)\n"
                + (f"- issues: {data['issues'][:500]}\n" if data["issues"] else ""))
    return True


def cmd_restructure(a):
    model = MODEL_IDS.get(a.model, a.model) if a.model else MODELS["restructure"]
    st = load_state()
    if a.batch and not a.dry_run:
        batch_collect(st, "restructure", apply_restructure, wait=False)
    jobs = [j for j in restructure_jobs() if j[0] not in in_flight(st, "restructure")]
    if a.only:
        jobs = [j for j in jobs if j[0] in a.only.split(",")]
    if a.limit:
        jobs = jobs[: a.limit]
    print(f"restructure ({model}): {len(jobs)} pages ({sum(k == 'concept' for _, k, _ in jobs)} concepts, {sum(k == 'entity' for _, k, _ in jobs)} entities)")
    if a.dry_run:
        for s, k, c in jobs:
            print(f"  {k} {s} ({len(c)} sources)")
        return
    if a.batch:
        keys = [s for s, _, _ in jobs]
        for _ in range(3):
            prim, fb, gone = refusal_split(st, "restructure", keys, model)
            if prim:
                batch_submit(st, "restructure", prim, lambda s: restructure_params(s, model, ttl="1h"))
            if fb:
                batch_submit(st, "restructure", fb, lambda s: restructure_params(s, FALLBACK_MODEL, ttl="1h"))
            batch_collect(st, "restructure", apply_restructure, wait=a.wait)
            if gone:
                print(f"refused on both models (not retried): {gone}")
            keys = [s for s, _, _ in restructure_jobs() if s not in in_flight(st, "restructure") and s not in gone]
            if not a.wait or not keys or (a.limit and _ == 0):
                break
    else:
        def run(j):
            data, served, cost, _, err = call_with_fallback(lambda m: restructure_params(j[0], m), model, "restructure", "-", j[0])
            return j[0], data, served, cost, err
        with ThreadPoolExecutor(max_workers=4) as ex:
            for s, data, served, cost, err in ex.map(run, jobs):
                if err:
                    print(f"  ✗ {s}: {err}")
                elif apply_restructure(s, data, served, cost, False):
                    print(f"  ✓ {s}: ${cost:.2f}")
    commit("build(restructure): pages restructured")


# ---------------------------------------------------------------------------------------------- synthesize (Phase 4)
TRACK_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["summary", "main_themes_md", "key_talks_md", "connections_md", "issues"],
                "properties": {k: {"type": "string"} for k in ["summary", "main_themes_md", "key_talks_md", "connections_md", "issues"]}}
OVERVIEW_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["summary", "body_md", "issues"],
                   "properties": {k: {"type": "string"} for k in ["summary", "body_md", "issues"]}}
SYNTH_RULES = f"""You write synthesis pages for an Obsidian LLM wiki about {WIKI_TITLE}, read by {AUDIENCE}. When talks come from several events, name the event where it matters.""" + """ Rules: never invent facts; every claim cited COMPACTLY as ([[talk-slug]] @mm:ss @mm:ss) using only timestamps present in the inputs; link concepts/entities/talks/track hubs only with [[slugs]] that appear in the inputs or the lists given; attribute views to speakers by name; your own conclusions are marked "(wiki synthesis)"."""


def track_params(track_file, model, ttl=None):
    tp = WIKI / "tracks" / track_file
    _, body = read_frontmatter(tp)
    slugs = re.findall(r"^- \[\[([a-z0-9-]+)\]\]", body, re.M)
    docs = "\n\n".join(f"=== SOURCE PAGE [[{s}]] ===\n" + compact_citations((WIKI / f"sources/{s}.md").read_text())
                       for s in slugs if (WIKI / f"sources/{s}.md").exists())
    others = ", ".join(f"[[{p.stem}]]" for p in (WIKI / "tracks").glob("*.md"))
    cc = {"type": "ephemeral", "ttl": ttl} if ttl else {"type": "ephemeral"}
    return dict(model=model, max_tokens=MAX_TOKENS,
                system=[{"type": "text", "text": SYNTH_RULES + "\n\nVOCABULARY:\n" + vocab_block(), "cache_control": cc}],
                messages=[{"role": "user", "content": f"Write the hub for this track. Track hubs: {others}\n\n=== TRACK PAGE ===\n{body}\n\n{docs}\n\n"
                           "Fields: summary (one line); main_themes_md: 4-8 themes, each a short paragraph naming talks/speakers, linking concept pages, "
                           "with citations for key claims; key_talks_md: the 5-8 most useful talks for the audience, one bullet each "
                           "with why; connections_md: how this track connects to the other tracks (link their hubs and shared concept pages), with examples."}],
                output_config={"format": {"type": "json_schema", "schema": TRACK_SCHEMA}})


def apply_track(track_file, data, model, cost, batch):
    tp = WIKI / "tracks" / track_file
    txt = tp.read_text()
    if "_To be written in Phase 4._" not in txt:
        return False
    rep = {"snapped": 0, "dropped": [], "unlinked": []}

    def x(md):
        return strip_unknown_links(expand_citations(md, report=rep), known_slugs() | set(TALKS), rep).strip()
    for sec, field in (("Main themes", "main_themes_md"), ("Key talks", "key_talks_md"), ("Connections to other tracks", "connections_md")):
        txt = re.sub(rf"(## {re.escape(sec)}\n\n)_To be written in Phase 4\._", lambda m, f=field: m.group(1) + x(data[f]), txt, count=1)
    txt = re.sub(r"(?m)^summary: .*$", "summary: " + json.dumps(data["summary"][:200], ensure_ascii=False), txt, count=1)
    tp.write_text(txt)
    return True


def overview_params(model):
    hubs = "\n\n".join(f"=== TRACK HUB [[{p.stem}]] ===\n" + compact_citations(read_frontmatter(p)[1]) for p in sorted((WIKI / "tracks").glob("*.md")))
    top = sorted(known_pages(), key=lambda s: -int(read_frontmatter(page_path(s))[0].get("source_count", 0) or 0))[:15]
    pages = "\n\n".join(f"=== PAGE [[{s}]] ===\n" + compact_citations(read_frontmatter(page_path(s))[1]) for s in top)
    keys = "\n\n".join(f"=== KEYNOTE ({event_name(k)}) [[{k}]] ===\n" + compact_citations((WIKI / f"sources/{k}.md").read_text())
                       for k in KEYNOTES if (WIKI / f"sources/{k}.md").exists())
    multi = len(EVENTS) > 1
    events = "; ".join(f"[[event-{e['id']}]] = {e['name']}" for e in CFG["events"])
    one_page = ("'## The events in one page' (one short paragraph per event, linking its event hub)" if multi
                else "'## The conference in one page'")
    compare = ("'## How the events compare' (what stayed, what changed or moved on between events, with citations), " if multi else "")
    return dict(model=model, max_tokens=MAX_TOKENS, system=SYNTH_RULES,
                messages=[{"role": "user", "content": f"Write wiki/overview.md: the big picture of {WIKI_TITLE}. Event hubs: {events}. body_md sections: "
                           f"'# {WIKI_TITLE} — overview', {one_page}, '## Main themes' (6-10 cross-track themes with the talks "
                           "and concept pages that carry them), " + compare + "'## Where speakers converge', '## Where speakers disagree', "
                           "'## 10 most actionable takeaways for the audience' (numbered; each actionable, with why and citations; "
                           f"our team: {AUDIENCE}), '## How to use this wiki' (index, event hubs, track hubs, tools/search.sh, analyses).\n\n"
                           f"{keys}\n\n{hubs}\n\n{pages}"}],
                output_config={"format": {"type": "json_schema", "schema": OVERVIEW_SCHEMA}})


def merge_logs():
    entries = []
    rank = {"setup": 0, "vocabulary": 1, "curation": 2, "schema": 3, "ingest": 5, "reconcile": 6, "merge": 7, "restructure": 8, "synthesis": 9, "lint": 10}
    for p in sorted((WIKI / "_meta").glob("log-*.md")):
        for block in re.split(r"(?m)^(?=## \[)", p.read_text()):
            m = re.match(r"## \[(\d{4}-\d{2}-\d{2})\] (\w+)", block)
            if m:
                entries.append((m.group(1), rank.get(m.group(2), 4), p.stem, len(entries), block.rstrip() + f"\n- log: {p.stem}\n"))
    entries.sort()
    head = ["---", "type: meta", 'summary: "Append-only chronological log of the wiki (ingests, merges, queries, lints)"', "tags: [meta, log]", "---", "",
            "# Log", "", "Append-only. `grep \"^## \\[\" wiki/log.md | tail -5` shows the last 5 operations. Built from the per-lane logs at the end "
            "of the initial build; append new entries here from now on.", ""]
    (WIKI / "log.md").write_text("\n".join(head) + "\n" + "\n".join(e[-1] for e in entries))
    print(f"log.md: {len(entries)} entries")


def cmd_synthesize(a):
    model = MODEL_IDS.get(a.model, a.model) if a.model else MODELS["synthesize"]
    st = load_state()
    missing = [k for k in KEYNOTES if not talk_done(k)]
    if missing:
        sys.exit(f"Keynotes not ingested yet: {missing}. Run `ingest --lane keynote` first.")
    tracks = [p.name for p in sorted((WIKI / "tracks").glob("*.md")) if "_To be written in Phase 4._" in p.read_text()]
    print(f"synthesize ({model}): {len(tracks)} track hubs, then overview")
    if a.dry_run:
        return
    if tracks:
        if a.batch:
            batch_collect(st, "tracks", apply_track, wait=False)
            todo = [t for t in tracks if t not in in_flight(st, "tracks") and "_To be written in Phase 4._" in (WIKI / "tracks" / t).read_text()]
            if todo:
                batch_submit(st, "tracks", todo, lambda t: track_params(t, model, ttl="1h"))
            batch_collect(st, "tracks", apply_track, wait=a.wait)
            if any("_To be written in Phase 4._" in (WIKI / "tracks" / t).read_text() for t in tracks):
                print("track hubs still pending; rerun the same command later")
                return
        else:
            with ThreadPoolExecutor(max_workers=4) as ex:
                for t, (data, served, cost, _, err) in zip(tracks, ex.map(lambda t: call(track_params(t, model), "synthesize", "tracks", t), tracks)):
                    print(f"  {'✗' if err else '✓'} {t}: {err or f'${cost:.2f}'}")
                    if not err:
                        apply_track(t, data, served, cost, False)
        commit("build(synthesize): track hubs")
    data, served, cost, _, err = call(overview_params(model), "synthesize", "orchestrator", "overview")
    if err:
        sys.exit(f"overview failed: {err}")
    rep = {"snapped": 0, "dropped": [], "unlinked": []}
    body = strip_unknown_links(expand_citations(data["body_md"], report=rep), known_slugs() | set(TALKS), rep)
    (WIKI / "overview.md").write_text("---\ntype: meta\nsummary: " + json.dumps(data["summary"][:200], ensure_ascii=False)
                                      + f"\ntags: [meta, overview]\ngenerated_by: {served}\n---\n\n" + body.strip() + "\n")
    subprocess.run([sys.executable, "gen_index.py"], cwd=ROOT / "tools", check=True)
    with (WIKI / "_meta/log-orchestrator.md").open("a") as f:
        f.write(f"\n## [{TODAY}] synthesis | Phase 4: track hubs, [[overview]] ({served}, ${cost:.2f}), index.md, log.md\n")
    merge_logs()
    commit("build(synthesize): overview, index, log")


# ---------------------------------------------------------------------------------------------- lint (Phase 5)
LINT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["report_md", "fixes"], "properties": {
    "report_md": {"type": "string"},
    "fixes": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["path", "old", "new", "why"],
                                         "properties": {k: {"type": "string"} for k in ["path", "old", "new", "why"]}}}}}


def cmd_lint(a):
    out = subprocess.run([sys.executable, "lint.py"], cwd=ROOT / "tools", capture_output=True, text=True).stdout
    print(out[:2500])
    ranked = sorted(((int(read_frontmatter(page_path(s))[0].get("source_count", 0) or 0), s) for s in known_pages()), reverse=True)
    sample = [s for _, s in ranked[:8]] + [s for n, s in ranked if 1 <= n <= 2][:6]
    if a.dry_run:
        print("sample:", sample)
        return
    model = MODEL_IDS.get(a.model, a.model) if a.model else MODELS["lint"]
    pages = "\n\n".join(f"=== {page_path(s).relative_to(ROOT)} ===\n{page_path(s).read_text()}" for s in sample)
    prompt = (f"Lint review of an Obsidian LLM wiki ({WIKI_TITLE}). Inputs: the structural lint output and a sample of pages. Write report_md "
              "(Markdown, no frontmatter): what the script found, contradictions between pages, concepts mentioned without their own page, missing "
              "cross-references, thin pages to merge, uncited claims or misattributions, and 5-10 questions worth investigating with the wiki. "
              "fixes: only SAFE exact-string replacements in the sample pages (add a missing [[link]], fix a broken link with an obvious target, "
              "fix a Sources entry); 'old' must occur exactly once in the file; never add new claims.\n\nLINT OUTPUT:\n" + out[:20000]
              + "\n\nVOCABULARY:\n" + vocab_block() + "\n\nPAGES:\n" + pages)
    data, served, cost, _, err = call(dict(model=model, max_tokens=MAX_TOKENS, messages=[{"role": "user", "content": prompt}],
                                           output_config={"format": {"type": "json_schema", "schema": LINT_SCHEMA}}), "lint", "orchestrator", "lint")
    if err:
        sys.exit(f"lint review failed: {err}")
    applied = []
    for fx in data["fixes"]:
        p = (ROOT / fx["path"]).resolve()
        if WIKI not in p.parents or not p.exists():
            continue
        t = p.read_text()
        if t.count(fx["old"]) == 1:
            p.write_text(t.replace(fx["old"], fx["new"]))
            applied.append(f"- {fx['path']}: {fx['why']}")
    (WIKI / "_meta/lint-report.md").write_text("---\ntype: meta\nsummary: \"Phase 5 lint report\"\ntags: [meta, lint]\n---\n\n"
                                               + data["report_md"].strip() + "\n\n## Fixes applied by the build\n\n" + ("\n".join(applied) or "- none") + "\n")
    with (WIKI / "_meta/log-orchestrator.md").open("a") as f:
        f.write(f"\n## [{TODAY}] lint | Phase 5 ({served}, ${cost:.2f}): {len(applied)} fixes applied; see [[lint-report]]\n")
    subprocess.run([sys.executable, "gen_index.py"], cwd=ROOT / "tools", check=True)
    merge_logs()
    commit("build(lint): Phase 5 review and fixes")


def cmd_reapply_restructure(a):
    """Offline (no API): re-apply saved restructure outputs (tools/restructure-out/) to pages, starting from their
    pre-restructure version in git (--from REV), with the current citation expander. Default pages: those whose
    restructure log entry reports dropped citations."""
    if a.only:
        slugs = a.only.split(",")
    else:
        log = (WIKI / "_meta/log-orchestrator.md").read_text()
        slugs = [m.group(1) for m in re.finditer(r"restructure \| \[\[([a-z0-9-]+)\]\] \([^)]*?, ([1-9]\d*) dropped\)", log)]
        slugs = list(dict.fromkeys(slugs))
    print(f"reapply-restructure from {a.from_rev}: {len(slugs)} pages")
    for slug in slugs:
        p, out = page_path(slug), ROOT / f"tools/restructure-out/{slug}.json"
        if not p or not out.exists():
            print(f"  ! {slug}: no page or no saved output")
            continue
        rel = str(p.relative_to(ROOT))
        old = git("show", f"{a.from_rev}:{rel}", check=False).stdout
        if not old.startswith("---") or re.search(r"(?m)^restructured: ", old[: old.find("\n---", 4)]):
            print(f"  ! {slug}: {a.from_rev} has no pre-restructure version")
            continue
        if a.dry_run:
            print(f"  would re-apply {slug}")
            continue
        p.write_text(old)
        saved = json.loads(out.read_text())
        model = saved.pop("model", MODELS["restructure"])
        apply_restructure(slug, saved, model + " (re-applied offline)", 0.0, True)
        print(f"  ✓ {slug}")
    if not a.dry_run:
        commit(f"fix(restructure): re-applied {len(slugs)} pages offline with the citation resolver")


def cmd_status(a):
    st = load_state()
    done = [s for s in TALKS if talk_done(s)]
    print(f"talks done: {len(done)}/{len(TALKS)}")
    for e in CFG["events"]:
        mine = [s for s, t in TALKS.items() if t["event"] == e["id"]]
        print(f"  {e['name']} ({e['id']}): {sum(s in done for s in mine)}/{len(mine)}")
    print(f"pages waiting for a restructure pass: {len(restructure_jobs())}")
    for b in st["batches"]:
        print(f"batch {b['id']} {b['kind']} {b['model']}: {len(b['items'])} items, {len(b['applied'])} applied, "
              f"{len(b['failed'])} failed, ended={b['ended']}")
    if COST_CSV.exists():
        rows = list(csv.DictReader(COST_CSV.open()))
        tot = {}
        for r in rows:
            tot[r["phase"]] = tot.get(r["phase"], 0) + float(r["cost_usd"] or 0)
        print("spend by phase (API key, via build.py):", {k: round(v, 2) for k, v in tot.items()}, "total", round(sum(tot.values()), 2))


def main():
    sys.stdout.reconfigure(line_buffering=True)  # progress shows live even when piped into tee
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["model-test", "ingest", "reconcile", "merge", "restructure", "reapply-restructure", "synthesize", "lint", "status"])
    ap.add_argument("--lane", action="append", choices=list(LANES_WITH_KEYNOTE))
    ap.add_argument("--event", choices=list(EVENTS), help="ingest: only this event's talks (ids in tools/events.json)")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--only", help="ingest: talk slugs; restructure: page slugs (comma-separated)")
    ap.add_argument("--talks", default="secure-your-coding-agent-like-its-malware,ai-security-deep-dive-securing-agents-and-ai-applications,"
                                       "ai-made-building-cheap-now-decisions-are-the-bottleneck")
    ap.add_argument("--models", default="opus,sonnet,haiku")
    ap.add_argument("--model", help="override the phase model (opus|sonnet|haiku or a model id)")
    ap.add_argument("--batch", action="store_true", help="use the Message Batches API (50%% price); rerun to collect")
    ap.add_argument("--wait", action="store_true", help="with --batch: keep polling until the batch ends")
    ap.add_argument("--from", dest="from_rev", default="9a08ff5", help="reapply-restructure: git revision before the restructure")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-dirty", action="store_true")
    a = ap.parse_args()
    needs_key = not a.dry_run and a.command not in ("merge", "status", "reapply-restructure")
    if needs_key:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            sys.exit("Set ANTHROPIC_API_KEY for this command only (see the docstring).")
        other = [k for k in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_PROFILE") if os.environ.get(k)]
        if other:
            sys.exit(f"Unset {other}: they could route or bill the calls elsewhere.")
    if not a.dry_run and a.command not in ("model-test", "status"):
        require_clean(a.allow_dirty)
    {"model-test": cmd_model_test, "ingest": cmd_ingest, "reconcile": cmd_reconcile, "merge": cmd_merge, "restructure": cmd_restructure,
     "synthesize": cmd_synthesize, "lint": cmd_lint, "status": cmd_status, "reapply-restructure": cmd_reapply_restructure}[a.command](a)


if __name__ == "__main__":
    main()
