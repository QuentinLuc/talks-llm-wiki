# talks-llm-wiki

Turn a conference's talk transcripts into an **LLM-maintained wiki**: one page per talk, and concept and tool pages
that compare what every speaker said, with each claim cited to the second in the video. It is an implementation of
[Andrej Karpathy's LLM Wiki pattern](https://gist.github.com/karpathy) for conference talks, built on the Claude API.

The result is a folder of Markdown files with `[[wikilinks]]`, so it opens as an [Obsidian](https://obsidian.md) vault:

- **Source pages** (one per talk): TL;DR, key ideas, notable claims and demos, tools mentioned, practical takeaways,
  disagreements with other talks.
- **Concept and entity pages** (e.g. *prompt injection*, *MCP*): what the talks say by theme, who said what, where
  speakers disagree, practical guidance, and every source.
- **Speaker, track and event pages**, an **overview** of the conference(s) and an **index**.

Every claim links to its talk and timestamp, e.g. `([[talk-slug]], [12:34](https://www.youtube.com/watch?v=…&t=754s))`.
The summaries are written for an **audience you describe** (e.g. "a product team that doesn't use Java"), and several
events of the same conference family can share one wiki.

## Pipeline

```
YouTube captions ──transcripts/──▶ transcripts (.md) + schedule + manifest ──tools/──▶ wiki (Obsidian vault)
```

- [`transcripts/`](transcripts/README.md): download captions, convert them to timestamped Markdown, join them with
  the official schedule (speakers, tracks) and decide which videos are talks. No API key needed.
- `tools/`: build the wiki from those files with the Claude API (below).

## How it works

| Phase | What | How |
|---|---|---|
| Setup | Wiki skeleton, talk list, speaker / track / event pages | `tools/add_event.py` (script, no LLM) |
| 1. Plan | Shared vocabulary (canonical concept names) and lanes (topics) | One agent session, from the schedule only: [`docs/phase1-prompt.md`](docs/phase1-prompt.md) |
| 2. Ingest | One call per talk: source page + cited bullets appended to concept pages | `tools/build.py ingest` |
| 3. Reconcile, merge, restructure | New concepts proposed during ingest are merged or added; pages with 5+ sources are rewritten into a synthesis by theme | `tools/build.py reconcile / merge / restructure` |
| 4. Synthesize | Track hubs, then the overview | `tools/build.py synthesize` |
| 5. Lint | Structural checks (links, frontmatter, citations) and one review call | `tools/build.py lint` |

Design choices:
- **One structured-output call per talk or page**, on the Messages API. The model returns JSON; the script validates
  page names and timestamps, turns `@mm:ss` into links, and writes the files itself. So a talk can't corrupt pages
  it doesn't touch, and reruns are idempotent.
- **Append, then restructure**: during ingest, concept pages only gain attributed, cited bullets. Once a page has 5+
  sources, one call rewrites it into a synthesis, and the script rejects the rewrite if citations are lost.
- **Batch API and prompt caching** (`--batch`): batch ids are kept in `tools/build-state.json`, so you can stop
  and rerun any command; it collects what finished and only resubmits the rest.
- Every call is logged with its cost in `wiki/_meta/cost.csv`.

For scale: a 139-talk conference cost about **$65 in API calls** with Claude Opus for every phase and the Batch
API (restructure is the largest share).

## Requirements

- Python 3.12+ and the Anthropic SDK: `uv venv tools/.venv && uv pip install --python tools/.venv/bin/python -r requirements.txt`
  (`build.py` re-launches itself in `tools/.venv` when the SDK isn't installed globally). The other scripts use the
  standard library only.
- An Anthropic API key, for `build.py`.
- Transcripts in the expected format (below). The scripts in [`transcripts/`](transcripts/README.md) produce them
  from YouTube captions (yt-dlp), plus the schedule join and manifest for cfp.dev-based conferences (Devoxx, Voxxed Days).

### Inputs

- **Transcripts**: one Markdown file per talk with a header (`- **URL:** …`, optionally `- **Speakers:** …`) and a
  `## Transcript` section of `**[m:ss]**` paragraphs.
- **Schedule**: a JSON list of talks, cfp.dev shape: `{id, title, summary, track: {name}, sessionType: {name},
  keywords: [{name}], speakers: [{fullName, company, bio}]}`. For another source (Sessionize, Pretalx…), convert to
  this shape.
- **Manifest**: a JSON list joining transcripts to the schedule and deciding what to include:
  `{file, title, url, duration_s, schedule_id, track, include, exclude_reason, needs_review}`.

## Build a wiki

1. **Create the wiki folder from this template** (don't build inside a clone of this repo: the wiki holds the talks'
   content, which you probably can't publish):
   ```sh
   cp -R talks-llm-wiki ~/wikis/my-conf-wiki && cd ~/wikis/my-conf-wiki && rm -rf .git
   cp docs/CLAUDE.template.md CLAUDE.md     # then fill in the <…> placeholders (name, audience, scope)
   ```
2. **Create it**:
   ```sh
   python3 tools/add_event.py new --name "Devoxx conferences" \
       --audience "a product/dev team that does not use Java: summarize Java-specific material for the transferable idea" \
       [--accept-pattern "devoxx|voxxed" --accepts "Devoxx and Voxxed Days events only"]
   ```
   The audience text goes into every prompt. `--accept-pattern` keeps the wiki to one conference family; give other
   conferences their own wiki.
3. **Add the first event** (copies the inputs into `raw/`, generates speaker, track and event pages, commits):
   ```sh
   python3 tools/add_event.py add --id dvbe26 --name "Devoxx Belgium 2026" --cfp https://dvbe26.cfp.dev \
       --transcripts <dir> --manifest <manifest.json> --schedule <schedule.json> --dry-run   # check, then without --dry-run
   ```
4. **Phase 1**: run [`docs/phase1-prompt.md`](docs/phase1-prompt.md) in an agent (e.g. Claude Code) in the wiki
   folder. It writes `tools/lanes-plan.json` and `wiki/_meta/vocabulary.md`, then runs `tools/plan_lanes.py` and
   `tools/gen_stubs.py`. Review the result: every later phase builds on it.
5. **Build** (keep the API key out of your shell history and files):
   ```sh
   read -rs 'KEY?API key: '; echo          # zsh; in bash: read -rsp 'API key: ' KEY; echo
   export ANTHROPIC_API_KEY=$KEY
   python3 tools/build.py ingest --batch --wait
   python3 tools/build.py reconcile
   python3 tools/build.py merge
   python3 tools/build.py restructure --batch --wait
   python3 tools/build.py synthesize --batch --wait
   python3 tools/build.py lint
   unset ANTHROPIC_API_KEY KEY
   ```
   Start small if you like: `ingest --limit 2` (no batch) to read a couple of pages first, `--dry-run` on any
   command to see the plan, `build.py status` for progress and spend so far.

### Add another event later

`python3 tools/add_event.py add --id … --name …` again: talks are assigned to the existing lanes (same track,
closest keywords), returning speakers keep one page, and track hubs list talks by event. Then rerun the build
commands: `ingest --event <id>`, `reconcile`, `merge`, `restructure` (also redoes restructured pages that gained
sources), `synthesize` (the overview gains a "How the events compare" section), `lint`.

## Using the wiki

Open the folder in Obsidian, start from `wiki/overview.md` or `wiki/index.md`. To ask questions, run an agent
(e.g. Claude Code) in the folder: `CLAUDE.md` tells it how to search (`tools/search.sh`), answer with citations
and file good answers back as `wiki/analyses/` pages.

## Tools

| Script | Purpose |
|---|---|
| `tools/add_event.py` | `new` (create the wiki) and `add` (add an event): no LLM |
| `tools/plan_lanes.py` | validate the Phase 1 lane plan, write `tools/lanes.json` and `wiki/_meta/lanes.md` |
| `tools/gen_stubs.py` | validate the vocabulary, create a stub page per entry |
| `tools/build.py` | the LLM phases (`model-test`, `ingest`, `reconcile`, `merge`, `restructure`, `synthesize`, `lint`, `status`) |
| `tools/lint.py` | structural lint: broken links, orphans, frontmatter, citations, source counts |
| `tools/gen_index.py` | regenerate `wiki/index.md` |
| `tools/search.sh` | ranked ripgrep search over the wiki |
| `tools/revert_talk.py` | remove everything a talk added, to re-ingest it |
| `tools/cite.py` | helper for agents writing cited text without shell interpolation |

## Content rights

This repository contains code only. The talks belong to their conference and speakers: a wiki built from them
contains summaries and quotes of their content, so check the license or ask the organisers before publishing one.

## License

[MIT](LICENSE)
