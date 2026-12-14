# Master view

One board for every project. Runs on xps-server as the `master` compose service in ~/ai-stack,
bound to 127.0.0.1:8770 inside the cloudflared network namespace. Standard library Python, no
dependencies.

## Where the data comes from

- Every bare repo `~/git/<repo>.git`: `STATUS.md` (or `docs/STATUS.md`) on `main`.
- `~/git/notes.git`: `projects.json` (registry: id, name, line, folder or chats, repo) and
  `projects/<id>/STATUS.md` for projects without code, or tools without git access.
- Per project the newer of the two wins. "Last moved" is that file's last commit date.
  Active: moved within 14 days. Warm: within 45. Parked: older.
- State line: first paragraph under Current goal / Summary / State (or a `State:` line at the top).
  Open items: bullets under Need from CG / Open items / Open questions / Blocked / TODO;
  falls back to Next up.
- When a STATUS.md changes, the local model (LiteLLM `local-fast`, set `MASTER_MODEL`) writes a
  one-line summary, cached in `~/ai-stack/data/master/summaries.json`.

## Controls (dashboard writes)

Every change made from the page is one commit on notes.git main, with a `Via: master-dashboard`
trailer. Undo (the toast after a change) makes a new commit that puts the touched files back; it
refuses when a newer commit changed the same file.

- Open loops: top-level bullets under an open heading (Open items, Need from CG, Blocked...) in
  `projects/<id>/STATUS.md`. Add, edit, delete, mark done (`- [x]`, kept in the file, hidden on the
  board). A loop can carry `(due YYYY-MM-DD)` and `[chat](https://claude.ai/...)`. When a code repo
  holds a newer STATUS.md, the edit starts from that content and lands in notes.git, which then wins.
- Project state: `board.json` in notes.git holds per-project overrides: `state` (Active, Warm, Parked;
  absent means by age), `priority` (1-3), `pinned`, `chat` (https://claude.ai/... only).
- Links: Cursor and VS Code (`cursor://file/...`, `vscode://file/...`) from the registry folder; live
  app (jobs., weather., outings.cg-builds.com, or `live` in projects.json); GitHub repo under
  github.com/cg-builds when one with a matching name exists (public list, refreshed daily; `github`
  in projects.json names it when it differs).

- Quick capture: the box under the header. `POST /api/capture/suggest` ranks projects by words and asks
  the local model to pick one; the dialog shows the pick and nothing saves until it is confirmed
  (`/api/capture/save`). Task means an open loop; note means a dated bullet under `## Notes`
  (`note:`, `idea:`, `fyi:` at the start make it a note).
- Ask the board: end the text with `?` or press Ask. `POST /api/ask` sends a compact board (state,
  loops, due dates, likely-stuck and overdue lists) to the local model, one question at a time.
- Daily plan: `GET /api/plan`, the top five open loops by a fixed score (overdue/due soon, priority,
  pin, state, "Need from CG"), at most two per project, frozen per local day in `data/master/plan.json`.
- Activity: `GET /api/activity`, last 14 days of commits on main in every ~/git repo, deploys parsed
  from ~/git/deploy.log, and dashboard ops (`data/master/ops.jsonl`). Board changes carry Undo.
- Command bar: Ctrl+K (or the Commands button): jump to a project, filter, open chat/live/editor/GitHub,
  copy prompts, pin, and Ask/Capture with whatever was typed.

- Server panel: tunnel connections (cloudflared metrics, 127.0.0.1:20241 in the shared netns), disk,
  memory, load, Ollama models loaded and pulled (via ollama-relay), and every container with Logs,
  Restart and Redeploy where allowed. A monitor samples each minute and keeps alerts in
  `data/master/alerts.json` (tunnel down, container stopped or unhealthy, restarts, disk 85/95%, low
  memory); every ten minutes it also reads the cloudflared log for tunnel drops and groups drops less
  than two hours apart into one incident.
- Deploy, restart, logs: only through master-runner (below). Restart and Redeploy ask to confirm.
- AI session: the card's AI session button shows the restart prompt, then either starts
  `claude --remote-control "MV <name>"` in tmux session `mv-<id>` on xps-server (in a clone under
  ~/work: the project's repo, or notes for projects without one) or copies the prompt and opens
  claude.ai/code. The runner marks each ~/work clone trusted in ~/.claude.json before launching (CG's call,
  2026-12-14), since the trust question would block Remote Control. Attach from a terminal with `ssh -t <user>@<server> tmux attach -t mv-<id>`.

## master-runner (host side)

`runner/` holds the only code that touches Docker. It runs on the host as a systemd user service
(`master-runner`, via `sg docker`, linger on) and listens on `~/ai-stack/data/runner/runner.sock`,
which compose mounts read-only into master at `/runner`. No TCP port, no shell, fixed argv lists.
Allowlist: logs for cloudflared, litellm, ollama-relay, jobcopilot, weather-ai, outings, master,
cg-builds-site, ai-memory, ai-memory-lan; restart for the same minus cloudflared (the apps share its
network namespace); redeploy (re-run `~/git/<app>.git/hooks/post-receive` on current main) for
jobcopilot, weather-ai, outings, cg-builds-site, master. The master container never gets the Docker
socket. The service runs an installed copy: after changing `runner/`, run `sh runner/install.sh`.
Logs: `journalctl --user -u master-runner`.

### Write protection

`guard.py`. Every browser write needs a same-origin `Origin`, a CSRF token (HMAC of an HttpOnly
SameSite=Strict cookie, from `GET /api/session`) and a Cloudflare Access JWT signed by the
`ACCESS_TEAM_DOMAIN` team. `ACCESS_AUD` pins the Access application; unset, the first valid
token pins it in `data/master/access.json`. With no Access token the page goes read only, and the private reads (plan, activity, changes,
and later logs and the server panel) answer 401.
`REQUIRE_ACCESS=0` is for local tests only. Tests: `python3 -m unittest discover tests`.

## Reporting in without git

```
curl -X POST https://master.cg-builds.com/api/status/<id> \
  -H "Authorization: Bearer $(cat ~/ai-stack/data/master/token)" \
  -H "Content-Type: text/markdown" --data-binary @STATUS.md
```

Or JSON: `{"state": "...", "open_items": ["..."], "next": ["..."], "source": "claude-chat", "message": "..."}`,
or `{"markdown": "<whole STATUS.md>"}`. Unknown ids need `?create=1`. The token lives only in
`~/ai-stack/data/master/token`, never in git. Behind Cloudflare Access, a caller outside the
browser also needs an Access service token.

## Deploy

Push main to the `master.git` bare repo on the server. The hook checks out into
~/ai-stack/master and runs `docker compose up -d --build master`.

## Look

Dark console theme in `index.html`: flat panels, quiet borders, no glows or gradients. Cyan marks
only what you can act on (links, focus, the selected tab, the main button); red and amber mark what
needs attention. Fonts are IBM Plex Sans (text) and JetBrains Mono (numbers, paths), both SIL OFL,
served from `fonts/` by the app itself (`/fonts/<name>.woff2`), so the page loads nothing from
outside. Motion is off under `prefers-reduced-motion`.

Layout: above the fold a command deck (Today: the daily plan; Needs you: active alerts, overdue
loops, and projects with open loops and no commit in 7+ days), a system readout in the top right,
and the project-line strip. Below it a sticky tab bar switches Board, Loops, Activity and Server.
Board cards are compact and expand in place (click the card); Cards/List switches the board layout.
On a phone the tab bar sits at the bottom, with a Today tab that holds the deck and the capture box.
