# Master view

Master view is a self-hosted dashboard that reads the `STATUS.md` file from every git repo on a home server and shows all projects on one board, with a ranked plan for the day, open loops, an activity feed and server health. Git is its only database: every change made on the page is one commit on a notes repo that Undo can revert, and the whole server is standard-library Python with zero dependencies.

## Demo

[![Master view explainer: today's plan, a loop marked done and undone, a card opening, quick capture, the command bar, activity and the server panel](docs/media/master-view-explainer-preview.webp)](docs/media/master-view-explainer.mp4)

**One-minute explainer:** [docs/media/master-view-explainer.mp4](docs/media/master-view-explainer.mp4) (1920x1080, no sound, with captions).

**Project page:** [cg-builds.com/tools/master-view](https://cg-builds.com/tools/master-view/)

The video and screenshots use made-up projects built by `tools/make-demo.sh`. Every click in the video hit the real server and made real commits in that demo repo. Two things are not live: the local model was switched off, so capture shows its keyword fallback, and the server panel is fed a sample payload, because the demo has no host runner.

| | |
| --- | --- |
| ![Today plan and the Needs you list above the fold](docs/screenshots/today.png) | ![A project card opened in place, with its loops and controls](docs/screenshots/card-open.png) |
| ![Quick capture suggesting a project before anything is saved](docs/screenshots/capture.png) | ![Activity feed with dashboard commits and Undo](docs/screenshots/activity.png) |
| ![Server panel with tunnel, disk, memory, load and containers (sample data)](docs/screenshots/server.png) | ![Phone layout opening on the Today tab](docs/screenshots/phone.png) |

## Tech stack

- **Runtime:** Python 3.12 in the container (`FROM python:3.12-alpine` in `Dockerfile`, with `git` and `tzdata` from apk). Verified here with Python 3.14.4 on Linux as well.
- **Languages:** Python on the server and the host runner, one HTML file with inline CSS and JavaScript (`index.html`), POSIX shell (`runner/*.sh`, `tools/make-demo.sh`), PowerShell (`tools/wire-projects.ps1`).
- **Frameworks and libraries:** none. There is no `requirements.txt`. The server uses `http.server` (`ThreadingHTTPServer`), `urllib`, `subprocess`, `hmac`, `hashlib`, `socket` and `json` from the standard library. Hand-written parts: an RS256 JWT check for Cloudflare Access with plain `pow()` RSA (`guard.py`), and a STATUS.md parser and editor (`status_md.py`). Fonts: IBM Plex Sans and JetBrains Mono as `.woff2` in `fonts/`, under the OFL.
- **Storage:** bare git repos. Board edits commit to `notes.git` with git plumbing (`hash-object`, `update-index`, `write-tree`, `commit-tree`, `update-ref`) in `store.py`. Small JSON files in `DATA_DIR`: summary cache, daily plan, alerts, an ops log (`ops.jsonl`), the CSRF secret and the API token.
- **Models and providers:** an OpenAI-style `/v1/chat/completions` call to LiteLLM (`LITELLM_URL`, default `http://litellm:4000`), model `MASTER_MODEL`, default `local-fast`. In the deployed stack `local-fast` maps to `ollama/llama3.2:3b`. The model writes card summaries, suggests a project for captures and answers questions about the board. Everything still works without it.
- **Testing and tooling:** `unittest` with 7 tests (`tests/test_guard.py`, `tests/test_status_md.py`). `tools/make-demo.sh` builds a throwaway set of repos with made-up projects.

## Architecture and data flow

Each project keeps a `STATUS.md` in its own repo (or in `notes.git/projects/<id>/STATUS.md` when it has no code). The server reads the file on `main` of every bare repo under `GIT_ROOT`, keeps the newest copy per project and parses the goal, open loops, due dates and next steps out of the Markdown. How recent the last commit is decides Active (14 days), Warm (45) or Parked. The page polls `/api/projects` and draws the board. When a browser makes a change, the server checks the origin, a CSRF token and a Cloudflare Access login, edits the Markdown, and writes one commit to `notes.git` without a working tree. Undo writes a second commit that puts the files back.

Docker actions (logs, restart, redeploy, starting a Claude Code session) never run in the container. The server sends one JSON line over a Unix socket to `master-runner` on the host, which only acts on a fixed allowlist with fixed argument lists.

| Step | Component | Files | Input | Output |
| --- | --- | --- | --- | --- |
| 1 | Collector | `server.py` (`collect`), `store.py` | `STATUS.md` on `main` of each `*.git`, `notes.git/projects.json`, `board.json` | Project list with state, loops, age, links |
| 2 | Parser | `status_md.py` (`parse_status`, `loop_entries`) | Markdown text | Goal line, open loops with stable keys, due dates, next steps |
| 3 | Summaries | `server.py` (`summary_worker`) | Changed `STATUS.md` (sha256 of prompt version, model and text) | One-line summary cached in `summaries.json` |
| 4 | Daily plan | `smart.py` (`plan`) | Open loops, due dates, priority, pins, state | Top 5 loops, at most 2 per project, frozen per day in `plan.json` |
| 5 | Write guard | `guard.py` (`check_write`) | `Origin`, `X-CSRF-Token`, `Cf-Access-Jwt-Assertion` headers | The user's email, or 401/403 |
| 6 | Git writer | `store.py` (`commit_files`, `revert`) | New file contents and the contents they must replace | One commit on `notes.git` main with a `Via: master-dashboard` trailer |
| 7 | Monitor | `ops.py` (`monitor`, `evaluate`, `scan_tunnel_log`) | cloudflared metrics, runner status, Ollama `/api/ps` | Open and closed alerts in `alerts.json` |
| 8 | Host runner | `runner/runner.py` | One JSON request on a Unix socket | `docker logs`, `docker restart`, a re-run deploy hook, or a tmux session |
| 9 | Page | `index.html` | `/api/*` JSON | Board, Today plan, Needs you, tabs, dialogs |

**Patterns in the code:**

- **Git as the database:** `store.py` builds each commit in a temporary index file and moves `main` with `update-ref <new> <old>`, so a commit that raced another one fails and is retried instead of overwriting it.
- **Optimistic concurrency:** loop and board edits pass the file content they started from (`expect=`). If `notes.git` changed in between, the server answers 409 and the page asks for a refresh (`store.commit_files`).
- **Undo by revert commit:** `store.revert` only reverts commits that carry the `Via: master-dashboard` trailer, refuses when a newer commit touched the same file, and records `Reverts: <sha>` so the feed hides Undo for changes already undone (`server.activity`).
- **Stable loop keys:** each open loop is keyed by a hash of its section and text, with a counter for duplicates (`status_md.loop_entries`), so the page can edit a bullet in a hand-written Markdown file.
- **Privilege split:** the container never gets the Docker socket. `runner/runner.py` runs on the host as a systemd user service and accepts six actions, each checked against a fixed allowlist.
- **Model as a suggestion only:** capture shows the model's project pick next to a keyword ranking and saves nothing until the user confirms (`smart.suggest`). The daily plan is a fixed scoring rule, not the model.
- **Cache keyed by content:** a summary is reused while the sha256 of prompt version, model name and file text is unchanged. Files under 450 characters of body get no AI summary, so a small model cannot pad them with invented detail.

```mermaid
flowchart LR
  R[(bare repos<br/>STATUS.md on main)] --> C[collect + parse]
  N[(notes.git<br/>projects.json, board.json)] --> C
  C --> API[/api/projects/]
  API --> P[index.html]
  P -- POST + Origin + CSRF + Access JWT --> G[guard.py]
  G --> W[store.commit_files]
  W --> N
  C -. changed file .-> L[LiteLLM local-fast]
  L -. summary .-> C
  P -- logs, restart, deploy --> G
  G --> S[[Unix socket]] --> RU[master-runner on host] --> D[docker / deploy hooks / tmux]
```

## Results

No benchmark results published yet.

## Quickstart

Prerequisites: Python 3.12 or newer and git. Optional: a LiteLLM endpoint for summaries, capture suggestions and Ask (with Ollama, `ollama pull llama3.2:3b` and a LiteLLM model named `local-fast` that points at it).

Build the demo repos and run the server with the Access check off (local testing only):

```bash
sh tools/make-demo.sh /tmp/mv-demo
GIT_ROOT=/tmp/mv-demo/git DATA_DIR=/tmp/mv-demo/data REQUIRE_ACCESS=0 python3 server.py
# open http://127.0.0.1:8770
```

```powershell
# make-demo.sh needs a POSIX shell: run it in Git Bash or WSL, then:
$env:GIT_ROOT="C:\mv-demo\git"; $env:DATA_DIR="C:\mv-demo\data"; $env:REQUIRE_ACCESS="0"
python server.py
```

Without a model the board, plan, edits, Undo and activity all work. Summaries stay empty, capture falls back to the keyword pick, and Ask returns an error. Without `master-runner` the server panel says the runner is not reachable.

Run the tests (the guard test needs `openssl` on PATH):

```bash
python3 -m unittest discover -s tests
```

Run it in Docker the way it is deployed:

```bash
docker build -t master-view .
docker run --rm -p 8770:8770 -e BIND=0.0.0.0 -e REQUIRE_ACCESS=0 \
  -v /tmp/mv-demo/git:/git -v /tmp/mv-demo/data:/data master-view
```

Environment variables (a commented copy is in `.env.example`):

```bash
cp .env.example .env
```

```powershell
Copy-Item .env.example .env
```

The server reads the process environment only. It does not load `.env` itself, so pass the file to Docker (`--env-file .env`) or export the values yourself.

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `GIT_ROOT` | yes | `/git` | Folder of bare repos to read; must contain `notes.git` for edits |
| `DATA_DIR` | yes | `/data` | Writable folder for caches, alerts, the CSRF secret and the token |
| `BIND` | no | `127.0.0.1` | Address to listen on |
| `PORT` | no | `8770` | Port to listen on |
| `REQUIRE_ACCESS` | no | `1` | `0` turns off the Cloudflare Access check, for local tests only |
| `ACCESS_TEAM_DOMAIN` | when Access is on | empty | Cloudflare Access team whose JWTs are accepted |
| `ACCESS_AUD` | no | empty | Pins the Access application; when unset the first valid token pins it in `access.json` |
| `PUBLIC_HOSTS` | no | `master.cg-builds.com` | Hostnames accepted in the `Origin` header besides the request's own `Host` |
| `LITELLM_URL` | no | `http://litellm:4000` | Chat completions endpoint |
| `LITELLM_KEY` | no | empty | Bearer key for LiteLLM |
| `MASTER_MODEL` | no | `local-fast` | Model name sent to LiteLLM |
| `REFRESH_SECONDS` | no | `180` | How often the background thread re-reads every repo |
| `GITHUB_OWNER` | no | `cg-builds` | GitHub user whose public repos are linked from cards |
| `RUNNER_SOCK` | no | `/runner/runner.sock` | Unix socket of `master-runner` |
| `TUNNEL_METRICS` | no | `http://127.0.0.1:20241` | cloudflared metrics server, for tunnel health |
| `OLLAMA_URL` | no | `http://127.0.0.1:11434` | Ollama API, for loaded and pulled models |
| `SSH_TARGET` | no | empty | `user@host` shown in the AI session dialog's attach command |

Tools without git access can report in with `POST /api/status/<id>` and the token in `DATA_DIR/token`. See [docs/operations.md](docs/operations.md).

## Known limitations

- Built for one server and one person. The project lines, live app links, runner allowlist and the SSH command in the AI session dialog are constants in `server.py`, `ops.py` and `runner/runner.py`.
- Who may read the board (`GET /api/projects` and the page) is left to the proxy in front; the deployment puts it behind Cloudflare Access. Writes and the private reads (plan, activity, server, logs, changes) also check the Access JWT in code.
- `index.html` and the fonts are read once at startup, so page changes need a restart.
- Ask handles one question at a time and gives up after 5 seconds of waiting for the lock. The local model is slow on CPU.
- `git log --since` stops at the first commit older than 14 days, so a repo whose history is out of date order can hide recent commits from the activity feed.
- Tests cover the write guard and the STATUS.md parser and editor only. There are no tests for the HTTP routes, the git writer or the page.
- `GET /api/changes` is served but the page does not use it.

## Further docs

- [docs/architecture.md](docs/architecture.md): components, data, request lifecycles and trust boundaries.
- [docs/operations.md](docs/operations.md): how it runs on the home server (compose service, runner install, token API, deploy).

## License

MIT. See [LICENSE](LICENSE). The fonts in `fonts/` are under the SIL Open Font License; their license files sit next to them.
