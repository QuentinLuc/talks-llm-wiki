#!/usr/bin/env bash
# Search the wiki. Usage: tools/search.sh <regex> [subdir] [-n max_files]
#   tools/search.sh "model context protocol|\bmcp\b"          # all of wiki/
#   tools/search.sh "prompt injection" concepts               # only wiki/concepts
# Output: per matching file -> path, title (frontmatter title or first H1), up to 3 matching lines.
# Case-insensitive. Ranked by number of matches.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ $# -ge 1 ] || { sed -n '2,6p' "$0"; exit 1; }
PAT="$1"; SUB="${2:-}"; MAX=25
[ "${3:-}" = "-n" ] && MAX="${4:-25}"
DIR="$ROOT/wiki${SUB:+/$SUB}"
if command -v rg >/dev/null 2>&1; then
  COUNTS=$(rg -i -c --glob '*.md' -e "$PAT" "$DIR" || true)
else
  COUNTS=$(grep -r -i -c -E --include='*.md' -e "$PAT" "$DIR" | grep -v ':0$' || true)
fi
[ -z "$COUNTS" ] && { echo "no matches"; exit 0; }
echo "$COUNTS" | awk -F: '{print $NF"\t"substr($0,1,length($0)-length($NF)-1)}' | sort -rn | head -n "$MAX" |
while IFS=$'\t' read -r n f; do
  title=$(grep -m1 -E '^(title:|# )' "$f" | sed -E 's/^(title: *|# )//; s/^"//; s/"$//')
  echo "== ${f#$ROOT/} ($n) — $title"
  grep -i -n -E -m3 -e "$PAT" "$f" | cut -c1-220 | sed 's/^/   /'
done
