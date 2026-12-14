#!/bin/sh
# make-demo.sh: build a throwaway GIT_ROOT with made-up projects, so Master view can run locally
# without real repos. Usage: sh tools/make-demo.sh /tmp/mv-demo
# Creates <dir>/git (bare repos: notes.git plus two app repos) and <dir>/data (empty DATA_DIR).
# Commit dates are spread out so the board shows Active, Warm and Parked projects. Each repo's
# commits go oldest first: git log --since stops at the first commit older than the cutoff.
set -eu
dir=${1:?usage: sh tools/make-demo.sh <empty folder>}
[ ! -e "$dir/git" ] || { echo "$dir/git already exists; pick an empty folder" >&2; exit 1; }
mkdir -p "$dir/git" "$dir/data"
root=$(cd "$dir" && pwd)
work=$(mktemp -d)
export GIT_AUTHOR_NAME=demo GIT_AUTHOR_EMAIL=demo@example.com GIT_COMMITTER_NAME=demo GIT_COMMITTER_EMAIL=demo@example.com

ago() { date -u -d "$1 days ago" +%Y-%m-%dT12:00:00Z 2>/dev/null || date -u -v-"$1"d +%Y-%m-%dT12:00:00Z; }

# commit_status <bare repo name> <path in repo> <days ago> <file content>
commit_status() {
  repo="$root/git/$1.git"
  [ -d "$repo" ] || git init -q --bare -b main "$repo"
  rm -rf "$work/c" && git clone -q "$repo" "$work/c" 2>/dev/null
  git -C "$work/c" checkout -q -B main
  mkdir -p "$work/c/$(dirname "$2")"
  printf '%s\n' "$4" > "$work/c/$2"
  git -C "$work/c" add -A
  GIT_AUTHOR_DATE=$(ago "$3") GIT_COMMITTER_DATE=$(ago "$3") git -C "$work/c" commit -q -m "Update $2"
  git -C "$work/c" push -q origin main
}

commit_status notes projects/nas/STATUS.md 90 '# NAS backups
Line: Home lab

## Current goal
Nightly backups of the photo library to the NAS work. Offsite copy not set up yet.

## Open items
- None.'

commit_status notes projects.json 60 '{
  "lines": ["Client work", "Portfolio", "Home lab"],
  "projects": [
    {"id": "shop-site", "name": "Bakery shop site", "line": "Client work", "chats": "chats (Bakery project)"},
    {"id": "invoice-bot", "name": "Invoice bot", "line": "Client work", "repo": "invoice-bot"},
    {"id": "trail-app", "name": "Trail finder app", "line": "Portfolio", "repo": "trail-app"},
    {"id": "blog", "name": "Tech blog", "line": "Portfolio", "chats": "chats (Blog drafts)"},
    {"id": "nas", "name": "NAS backups", "line": "Home lab", "chats": "notes only"}
  ]}'

commit_status notes projects/blog/STATUS.md 30 '# Tech blog
Line: Portfolio

## Current goal
Two posts drafted about running small language models at home.

## Open items
- pick a cover image for the first post'

commit_status notes projects/shop-site/STATUS.md 2 '# Bakery shop site
Line: Client work

## Current goal
Rebuilding the menu and order pages for a local bakery on a fixed-price contract. The client
signed off on the new layout last week and wants the order form live before the holidays.

## Need from CG
- send the invoice for the second milestone (due 2026-12-20)
- confirm opening hours with the owner

## Next up
- move the order form to the new payment page'

commit_status invoice-bot STATUS.md 20 '# Invoice bot
Line: Client work

## Current goal
Reads invoice emails and fills a spreadsheet for the client.

## Blocked
- waiting on API access from the accounting tool'

commit_status trail-app STATUS.md 5 '# Trail finder app
Line: Portfolio

## Current goal
Map of nearby hiking trails with difficulty filters. Search works; the map view still loads slowly
on phones, so the next step is to cache the tile requests.

## Open items
- cache map tiles
- write the README demo section'

rm -rf "$work"
echo "Demo data ready. Run Master view with:"
echo "  GIT_ROOT=$root/git DATA_DIR=$root/data REQUIRE_ACCESS=0 python3 server.py"
