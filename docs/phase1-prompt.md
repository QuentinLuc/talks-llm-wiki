# Phase 1 prompt: vocabulary and lanes

Phase 1 is a planning step done once per wiki, after the first event is added and before any ingest. It decides
**the canonical names** every page will use and **the lanes** (topics) the build runs in. It reads the schedule
data only (titles, abstracts, tracks, keywords), not the transcripts, so it is cheap.

Run it with a strong model in an agent that can read and write files (e.g. Claude Code with Opus, in the wiki
folder). Paste the prompt below, then review its output before the build: everything after depends on it.

---

```text
You are setting up an LLM wiki of conference talks (Karpathy's LLM Wiki pattern). Read CLAUDE.md (the schema),
tools/events.json (wiki name and audience) and tools/talks.json (one entry per talk: slug, title, track,
session_type, keywords, speakers, summary). Use the schedule data only; do not read the transcripts.

1. Lanes → write tools/lanes-plan.json
   A lane is a topic; the build ingests each lane's talks in order, and every concept/entity page is owned by
   one lane. Aim for lanes of roughly 8–25 talks:
   - usually one lane per track; split a large track into sub-lanes by theme (from keywords and abstracts),
     merge small related tracks;
   - every talk in exactly one lane, except keynotes (the `keynotes` of each event in tools/events.json), which
     are ingested last, with the overview;
   - order the talks within a lane from broad (deep dives, overviews, talks whose keywords overlap most with
     the lane) to specific, so the early talks set the frame.
   Format: a JSON list, in lane order:
     [{"id": "short-kebab-id", "name": "Readable name", "track": "Main track(s)",
       "scope": "One or two sentences: what belongs in this lane", "talks": ["talk-slug", ...]}]
   Then run: python3 tools/plan_lanes.py   (validates the plan, writes tools/lanes.json and wiki/_meta/lanes.md)

2. Vocabulary → write wiki/_meta/vocabulary.md
   The canonical concepts (ideas, practices, patterns) and entities (tools, frameworks, products, standards,
   companies) the talks are about. Aim for about 80–150 entries for ~150 talks. Merge synonyms aggressively
   ("MCP" = "Model Context Protocol"); prefer a broad concept with children over many near-duplicates.
   Format (the build parses these table rows; keep the columns exactly):

   ---
   type: meta
   summary: "Canonical concepts and entities: slug, aliases, parent, home lane and one-line definition"
   tags: [meta, vocabulary]
   ---
   # Vocabulary

   ## Concepts

   | slug | type | name | aliases | parent | home_lane | definition |
   |---|---|---|---|---|---|---|
   | ai-agent | concept | AI agent | AI agents; agents; LLM agent | | <lane-id> | One-sentence definition. |

   ## Entities

   | slug | type | name | aliases | parent | home_lane | definition |
   |---|---|---|---|---|---|---|
   | mcp | entity | Model Context Protocol | MCP | | <lane-id> | One-sentence definition. |

   - slug: kebab-case, unique, must not collide with a talk, person or track slug;
   - aliases separated by ";"; parent is another entry's slug or empty;
   - home_lane: the lane id whose talks discuss it most (that lane owns the page).
   Then run: python3 tools/gen_stubs.py   (validates the vocabulary and creates a stub page per entry)

3. Commit (git add -A && git commit -m "phase1: vocabulary and lanes"), then stop and report: the lanes with
   their talk counts and scope, the number of entries per type and per lane, and the 30 most central concepts.
```

---

## Review checklist

- Lanes match how you'd explain the conference to a colleague; no lane is a catch-all.
- The vocabulary uses the names your audience uses; obvious synonyms are merged.
- Concepts the audience cares most about have an entry, even if few talks cover them.

Then build: `python3 tools/build.py ingest --batch --wait` and the next steps in the README.
