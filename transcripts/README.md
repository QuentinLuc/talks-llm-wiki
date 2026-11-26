# transcripts

Turn a conference's YouTube talks into clean, timestamped Markdown transcripts, and (for Devoxx / Voxxed Days
events) enrich them with the official schedule: speakers, track, and which videos are real talks.

The output is plain Markdown, ready for notes apps (Obsidian…), full-text search, or an LLM pipeline such as
[Karpathy's LLM Wiki pattern](https://gist.github.com/karpathy) (an LLM-maintained knowledge base built from sources).

No video is downloaded: only the captions and the video metadata.

Run the commands below from this folder. The outputs (transcripts, schedule, manifest) are the inputs of
`tools/add_event.py add` (see the [main README](../README.md)).

## Requirements

- Python 3.9+ (standard library only)
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)

## 1. Download the captions (any conference)

```sh
yt-dlp --skip-download --write-subs --write-auto-subs --sub-langs "en.*" --sub-format json3 \
       --write-info-json --download-archive raw/archive.txt -o "raw/%(title)s [%(id)s].%(ext)s" \
       "<playlist or channel URL>"
```

`--download-archive` lets you stop and resume. Add other caption languages to `--sub-langs` if some talks are not
in English (e.g. `"en.*,fr.*"`).

## 2. Convert to Markdown (any conference)

```sh
python3 -I to_md.py raw transcripts "My Conference 2026"
python3 -I to_md.py raw transcripts "My Conference 2026" --langs en,en-US,en-GB,en-orig,fr,fr-orig
```

One `.md` per video:

```markdown
# Talk title

- **URL:** https://www.youtube.com/watch?v=…
- **Event:** My Conference 2026
- **Published:** 2026-10-10 · **Duration:** 48:12
- **Transcript source:** YouTube captions (auto-generated)

## Transcript

**[0:00]** Good morning everyone…

**[1:02]** …
```

Paragraphs are about a minute long, so a quote can be cited with its timestamp.

## 3. Devoxx / Voxxed Days only: join with the schedule

Devoxx events publish their schedule on a [cfp.dev](https://cfp.dev) instance (e.g. `https://dvbe26.cfp.dev`).
These scripts rely on that format and do not work for other conferences.

```sh
# Public schedule (only the unauthenticated /api/public/talks endpoint is called)
python3 -I devoxx/fetch_schedule.py https://dvbe26.cfp.dev cache/dvbe26_talks.json

# Add a **Speakers:** line to each transcript (dry run first, then --write)
python3 -I devoxx/add_speakers.py cache/dvbe26_talks.json transcripts
python3 -I devoxx/add_speakers.py cache/dvbe26_talks.json transcripts --write

# Decide which videos are talks: manifest.json with track, speakers and include/exclude + reason
python3 -I devoxx/make_manifest.py transcripts cache/dvbe26_talks.json manifest.json \
       [--exclude-track "Some Track"] [--curation examples/curation.json]
```

How the matching works: video titles are compared to schedule titles with fuzzy matching, which copes with
YouTube titles that are truncated or end with "by Speaker Name"; the speaker names confirm borderline matches.

`make_manifest.py` rules:

| Case | Result |
|---|---|
| Matched to a schedule talk | included, track from the schedule |
| Track passed with `--exclude-track` | excluded |
| Several videos for the same talk | the longest is kept, the others are marked as duplicates/teasers |
| Not matched, under 10 minutes | excluded as promo / trailer |
| Not matched, 10 minutes or more | included with track "Unscheduled" and `needs_review: true` (keynotes usually land here) |

The curation file overrides these rules; see [`examples/curation.json`](examples/curation.json).

## Other conferences

`to_md.py` works for any YouTube channel. For the schedule join, write an adapter for the conference's schedule
source (Sessionize, Pretalx…) that produces the same fields; `add_speakers.match()` only needs a list of
`{"title", "speakers": [{"fullName"}]}`.

## Content rights

These tools only process captions you can already read on YouTube. The talks themselves belong to the conference
and their speakers: check their license before republishing transcripts or anything derived from them.
