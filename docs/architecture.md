# Master view architecture

This describes the code as it is. Paths are relative to the repo root.

## Components

| Component | Files | Runs where | Talks to |
| --- | --- | --- | --- |
| HTTP server and routes | `server.py` | `master` container | everything below |
| STATUS.md parser and editor | `status_md.py` | in process | none |
| Git store | `store.py` | in process | `git` binary on bare repos in `GIT_ROOT` |
| Write guard | `guard.py` | in process | `https://<team>.cloudflareaccess.com/cdn-cgi/access/certs` |
| Model features and plan | `smart.py` | in process | LiteLLM through `server.llm` |
| Monitor and alerts | `ops.py` | thread in process | cloudflared metrics, Ollama, `master-runner` |
| Page | `index.html` | browser | `/api/*` on the same origin |
| Host runner | `runner/runner.py`, `runner/start-session.sh`, `runner/master-runner.service`, `runner/install.sh` | host, systemd user service | Docker CLI, deploy hooks, tmux, Claude Code |

Three background threads start in `server.main`: `summary_worker` (one model call at a time from a queue), `refresher` (GitHub repo list once a day, full re-read every `REFRESH_SECONDS`) and `ops.monitor` (one sample a minute).

## Data

Read only:

- `GIT_ROOT/*.git`: `STATUS.md` or `docs/STATUS.md` on `main`, plus the last 14 days of `git log main` for the activity feed.
- `GIT_ROOT/deploy.log`: lines like `===== <time> deploy <app> <rev> =====` and `===== <time> <app> finished, exit <n> =====`, parsed by `store.deploy_events`.

Written by the server:

| Where | Format | Written by |
| --- | --- | --- |
| `notes.git` main: `projects/<id>/STATUS.md` | Markdown | loop edits, captures, `POST /api/status/<id>` |
| `notes.git` main: `board.json` | JSON `{"projects": {<id>: {state, priority, pinned, chat}}}` | `server.board_op` |
| `DATA_DIR/summaries.json` | `{<id>: {hash, summary, model, at}}` | `server.summary_worker` |
| `DATA_DIR/plan.json` | `{date, made, items: [...]}` | `server.daily_plan` |
| `DATA_DIR/alerts.json` | list of `{key, kind, level, msg, start, end}`, kept 14 days, at most 300 | `ops.apply`, `ops.scan_tunnel_log` |
| `DATA_DIR/ops.jsonl` | one JSON line per restart, deploy or session | `server.log_op` |
| `DATA_DIR/github.json` | `{at, repos}` | `server.refresh_github` |
| `DATA_DIR/csrf_secret` | 32 random bytes as hex, mode 600 | `guard.secret` |
| `DATA_DIR/access.json` | pinned Access audience | `guard.verify_access` |

Read by the server but never written: `DATA_DIR/token` (the API token) and `notes.git` main `projects.json` (the project registry: id, name, line, folder or chats, repo, optional live and github).

## Routes

| Method and path | Guard | Handler |
| --- | --- | --- |
| `GET /`, `/index.html` | none | `INDEX_HTML` |
| `GET /api/projects[?refresh]` | none | `get_data` |
| `GET /api/session` | none (sets the CSRF cookie) | `guard.session`, reports whether writes are allowed |
| `GET /api/plan`, `/api/activity`, `/api/server`, `/api/logs`, `/api/changes` | Access JWT | `PRIVATE_GETS` |
| `GET /healthz` | none | `{"ok": true}` |
| `GET /fonts/<name>.woff2` | none | `FONTS` |
| `POST /api/loops/<id>` | Origin, CSRF, Access | `loop_op`: add, edit, done, reopen, delete |
| `POST /api/board/<id>` | Origin, CSRF, Access | `board_op`: state, priority, pinned, chat |
| `POST /api/revert` | Origin, CSRF, Access | `store.revert` |
| `POST /api/capture/suggest`, `/api/capture/save` | Origin, CSRF, Access | `r_capture` |
| `POST /api/ask` | Origin, CSRF, Access | `r_ask` |
| `POST /api/ops/restart`, `/api/ops/deploy` | Origin, CSRF, Access | `r_ops` through the runner |
| `POST /api/ai/start`, `/api/ai/stop` | Origin, CSRF, Access | `r_ai` through the runner |
| `POST /api/status/<id>[?create=1]` | bearer token from `DATA_DIR/token` | `Handler.token_status` |

## Lifecycles

**Reading the board.** `get_data` returns a cache younger than 30 seconds, or calls `collect`. `collect` loads `projects.json` and `board.json` from `notes.git`, reads `STATUS.md` from every bare repo and from `notes.git/projects/`, and keeps the copy with the newest commit date per project. `parse_status` pulls the goal line, open loops, done count and next steps. Board overrides from `board.json` replace the age-based state. When the file text changed and the body has at least 450 characters, a summary job is queued.

**Changing a loop.** The page sends `{op, key, ...}` to `/api/loops/<id>`. `guard.check_write` runs first. `status_for_edit` takes the newest `STATUS.md` for the project (which may live in the code repo) and the current `notes.git` copy. `status_md` finds the bullet by its key and rewrites only those lines. `store.commit_files` commits the result to `notes.git` with `expect` set to the copy read earlier. The commit lands in `notes.git`, which is now the newest copy, so it wins on the next read. The response carries the commit sha, and the page's toast offers Undo for it.

**Undo.** `/api/revert` with a sha. `store.revert` checks that the commit is on main, has the dashboard trailer and exactly one parent, then commits the parent's version of each touched file, expecting the files to still match that commit. A later edit to the same file makes it refuse.

**Capture.** `/api/capture/suggest` ranks projects by word overlap (`smart.keyword_rank`) and asks the model for one id. An id not in the list is ignored. The page shows the pick in a dialog, and only `/api/capture/save` writes, as an open loop or a dated note.

**Daily plan.** `smart.plan` scores every open loop: state (Active 3, Warm 2, Parked 0.5), priority (P1 +4, P2 +2, P3 +1), pinned +2, overdue +6, due today +5, due in 3 days +3, due in 7 days +1.5, and +1 under a "Need from CG" or "Blocked" style heading. It keeps the top 5 with at most 2 per project, saved per local day. Loops that disappear from the board show as done.

**Server actions.** `r_ops` and `r_ai` check the name against the mirrored allowlist in `ops.py`, then `ops.runner` sends one JSON line on `RUNNER_SOCK` and reads one line back. The runner checks its own allowlist again and runs fixed argv lists without a shell. Restart and redeploy are written to `ops.jsonl` with the Access email.

**Monitor.** Every 60 seconds `ops.sample_once` reads the tunnel's ready connections, Ollama's loaded and pulled models and the runner's status (containers, disk, memory, load, tmux sessions). `evaluate` turns that into conditions (tunnel down, container stopped or unhealthy, disk at 85% or 95%, memory under 8% free), and `apply` opens and closes alerts. Every 10 minutes `scan_tunnel_log` reads up to 72 hours of cloudflared logs and groups tunnel drops less than 2 hours apart into one incident.

## Trust boundaries

| Where untrusted input enters | What checks it |
| --- | --- |
| Browser POSTs | `guard.check_origin` (Origin host in `PUBLIC_HOSTS` or the request Host, https unless localhost, `Sec-Fetch-Site` same-origin), `guard.check_csrf` (HMAC of the HttpOnly, SameSite=Strict `mv_csrf` cookie, constant-time compare), `guard.verify_access` (RS256 signature against the team's published keys, issuer team, pinned audience, `exp` and `nbf` with 30 s leeway) |
| Project ids in paths | `ID_RE` `^[a-z0-9][a-z0-9._-]{0,63}$`, then a lookup in the collected projects |
| Request bodies | `read_json`: 1 byte to 64 KB, must be a JSON object |
| Loop text and links | `status_md.one_line` (one line, at most 300 chars), `safe_chat_link` (https on `claude.ai` only, no quotes, brackets or spaces), `valid_due` (ISO date) |
| Token API | `secrets.compare_digest` against `DATA_DIR/token`; unknown ids need `?create=1` |
| Model output | Summaries keep the first line only, with `<think>` blocks removed and clipped to 220 chars; capture accepts only an id that exists |
| Runner socket | Socket file mode 660 (`runner.main`); every action re-checks its allowlist; `since` must match `^\d{1,3}[mh]$`; session prompts are limited to 8000 chars and written to a file, never to a shell |
| Page output | All data is escaped with `esc()` before it goes into HTML. The page is sent with a Content-Security-Policy (`default-src 'self'`, `frame-ancestors 'none'`), `X-Frame-Options: DENY`, `nosniff` and `no-referrer` |

Read access to `GET /api/projects` and the page is left to the proxy in front; the deployment puts the whole hostname behind Cloudflare Access.

## Configuration

See the environment variable table in the [README](../README.md#quickstart) and `.env.example`. Host-side paths for the runner (`~/ai-stack`, `~/git`, `~/work`) are fixed in `runner/runner.py`.
