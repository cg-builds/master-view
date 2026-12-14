"""Master view: one board for every project, fed by STATUS.md files in ~/git, with controls.

Reads STATUS.md (or docs/STATUS.md) from main of every bare repo under GIT_ROOT and
projects/<id>/STATUS.md from notes.git, keeps the newest per project, and serves a board.
Dashboard edits (open loops, project state, captures) are commits to notes.git, one per change,
each revertable. POST /api/status/<id> commits a STATUS.md for tools without git access (token).
Standard library only.
"""

import hashlib
import json
import os
import queue
import re
import secrets
import threading
import time
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen

import guard
import ops
import smart
import status_md as smd
import store
from status_md import clean, clip, parse_status
from store import GIT_ROOT, NOTES, NOTES_GIT, git

DATA = store.DATA
BIND = os.environ.get("BIND", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8770"))
LITELLM_URL = os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/")
LITELLM_KEY = os.environ.get("LITELLM_KEY", "")
MODEL = os.environ.get("MASTER_MODEL", "local-fast")
REFRESH_SECONDS = int(os.environ.get("REFRESH_SECONDS", "180"))
STALE_SECONDS = 30
PROMPT_VERSION = "3"
MIN_SUMMARY_CHARS = 450  # thinner files: the parsed state line is the summary; small models invent details
SKIP_REPOS = {NOTES, "master"}
LINES = ["Imacra and clients", "Career and portfolio", "AI setup", "Games and bots", "Products and ideas"]
STATUSES = ("Active", "Warm", "Parked")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
STATUS_PATHS = ("STATUS.md", "docs/STATUS.md")
GITHUB_OWNER = os.environ.get("GITHUB_OWNER", "cg-builds")
SSH_TARGET = os.environ.get("SSH_TARGET", "")  # user@host for the tmux attach hint; empty shows a local command
# Live apps and GitHub names that the registry does not spell out. projects.json "live" / "github" win.
LIVE = {"jobcopilot": "https://jobs.cg-builds.com", "weather-ai": "https://weather.cg-builds.com",
        "outings": "https://outings.cg-builds.com"}
GITHUB_ALIASES = {"weather-ai": "weather-wardrobe"}
APP_DIR = Path(__file__).parent
INDEX_HTML = (APP_DIR / "index.html").read_bytes()
FONTS = {f.name: f.read_bytes() for f in (APP_DIR / "fonts").glob("*.woff2")}


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path: Path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False), "utf-8")
    tmp.replace(path)


# ---------- LLM ----------

def llm(prompt: str, max_tokens=80, temperature=0.2, timeout=120, system=None) -> str:
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    body = json.dumps({"model": MODEL, "temperature": temperature, "max_tokens": max_tokens,
                       "messages": msgs}).encode()
    req = Request(LITELLM_URL + "/v1/chat/completions", data=body, method="POST",
                  headers={"Content-Type": "application/json", "Authorization": "Bearer " + LITELLM_KEY})
    with urlopen(req, timeout=timeout) as r:
        out = json.load(r)["choices"][0]["message"]["content"] or ""
    return re.sub(r"<think>.*?</think>", "", out, flags=re.S).strip()


summary_lock = threading.Lock()
summary_queue: "queue.Queue[tuple]" = queue.Queue()
queued: set = set()
SUMMARY_FILE = DATA / "summaries.json"
summaries = load_json(SUMMARY_FILE, {})


def ask_summary(name: str, md: str) -> str:
    prompt = ("You write the one-line summary on a dashboard card for the project \"" + name + "\". "
              "From the STATUS.md below, write ONE plain sentence, at most 20 words: what the project is doing now, "
              "then the next concrete step if the file names one. Start with a verb or noun, not the project name. "
              "Do not judge progress (never say on track, stalled, complete, on hold, stable). "
              "Do not mention open items when there are none. If the file says little, restate its goal. "
              "Never invent a next step or detail that is not written in the file. No preamble, quotes or markdown.\n\n" + md[:6000])
    out = llm(prompt)
    out = clean(out.splitlines()[0] if out else "").strip("\"' ").replace("—", ",")
    out = re.sub(r"^(summary|status)\s*:\s*", "", out, flags=re.I)
    return clip(out, 220)


def summary_worker():
    while True:
        pid, digest, (name, md) = summary_queue.get()
        try:
            text = ask_summary(name, md)
            if text:
                with summary_lock:
                    summaries[pid] = {"hash": digest, "summary": text, "model": MODEL,
                                      "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                    save_json(SUMMARY_FILE, summaries)
        except Exception as e:  # LiteLLM down or slow: keep the old summary, try again next change or restart
            print(f"summary {pid} failed: {e}", flush=True)
        finally:
            with summary_lock:
                queued.discard((pid, digest))


# ---------- GitHub repo list (public repos, refreshed daily) ----------

GITHUB_FILE = DATA / "github.json"


def github_repos() -> dict:
    g = load_json(GITHUB_FILE, {})
    return {norm(r): r for r in g.get("repos", [])}


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def refresh_github():
    g = load_json(GITHUB_FILE, {})
    if time.time() - g.get("at", 0) < 86400:
        return
    try:
        req = Request(f"https://api.github.com/users/{GITHUB_OWNER}/repos?per_page=100",
                      headers={"Accept": "application/vnd.github+json", "User-Agent": "master-view"})
        with urlopen(req, timeout=15) as r:
            repos = [x["name"] for x in json.load(r) if not x.get("fork")]
        save_json(GITHUB_FILE, {"at": time.time(), "repos": repos})
    except Exception as e:
        print(f"github list failed: {e}", flush=True)
        save_json(GITHUB_FILE, {**g, "at": time.time() - 86400 + 3600})  # retry in an hour


# ---------- collection ----------

cache = {"at": 0.0, "data": None}
cache_lock = threading.Lock()


def status_of(days: float) -> str:
    return "Active" if days <= 14 else "Warm" if days <= 45 else "Parked"


def editor_links(folder: str) -> dict:
    """cursor:// and vscode:// links for a Windows folder like C:\\Projects\\job-copilot."""
    f = (folder or "").strip()
    if not re.match(r"^[A-Za-z]:[\\/]", f) or any(c in f for c in '<>"|?*\n'):
        return {}
    path = quote(f.replace("\\", "/").rstrip("/"), safe=":/")
    return {"cursor": f"cursor://file/{path}/", "vscode": f"vscode://file/{path}/"}


def links_for(p: dict, gh: dict) -> dict:
    out = editor_links(p.get("folder", ""))
    live = p.get("live") or LIVE.get(p["id"])
    if isinstance(live, str) and re.match(r"^https://[a-z0-9.-]+\.cg-builds\.com/?$", live):
        out["live"] = live
    name = p.get("github") or GITHUB_ALIASES.get(p["id"])
    repo = gh.get(norm(name)) if name else None
    if not repo:
        folder_base = re.split(r"[\\/]", p.get("folder") or "")[-1]
        for cand in (p["id"], p.get("repo"), folder_base):
            if cand and norm(cand) in gh:
                repo = gh[norm(cand)]
                break
    if repo:
        out["github"] = f"https://github.com/{GITHUB_OWNER}/{quote(repo)}"
    return out


def newest_status(pid: str, repo_name: str = ""):
    """(md, date, author, subject, source) of the newest STATUS.md for a project, or None."""
    cands = []
    if repo_name:
        repo = GIT_ROOT / f"{repo_name}.git"
        if repo.is_dir() and store.has_main(repo):
            for path in STATUS_PATHS:
                got = store.file_at_main(repo, path)
                if got:
                    cands.append((*got, f"{repo_name}.git:{path}"))
                    break
    got = store.file_at_main(NOTES_GIT, f"projects/{pid}/STATUS.md")
    if got:
        cands.append((*got, f"notes.git:projects/{pid}/STATUS.md"))
    return max(cands, key=lambda c: c[1], default=None)


def collect() -> dict:
    reg = store.registry(LINES)
    projects = {p["id"]: dict(p) for p in reg.get("projects", []) if ID_RE.match(p.get("id", ""))}
    repo_to_id = {p.get("repo"): p["id"] for p in projects.values() if p.get("repo")}
    candidates: dict[str, list] = {}
    bd = store.board()["projects"]
    gh = github_repos()

    repos = sorted(p for p in GIT_ROOT.glob("*.git") if p.is_dir())
    repo_names = {}
    for repo in repos:
        name = repo.name[:-4]
        if name in SKIP_REPOS:
            continue
        pid = repo_to_id.get(name, name)
        repo_names[pid] = name
        if not store.has_main(repo):
            continue
        for path in STATUS_PATHS:
            got = store.file_at_main(repo, path)
            if got:
                candidates.setdefault(pid, []).append((*got, f"{name}.git:{path}"))
                break

    if NOTES_GIT.exists() and store.has_main(NOTES_GIT):
        for line in git(NOTES_GIT, "ls-tree", "--name-only", "main", "projects/", check=False).splitlines():
            pid = line.split("/")[-1]
            got = store.file_at_main(NOTES_GIT, f"projects/{pid}/STATUS.md")
            if got:
                candidates.setdefault(pid, []).append((*got, f"notes.git:projects/{pid}/STATUS.md"))

    now = datetime.now(timezone.utc)
    out = []
    for pid in sorted(set(projects) | set(candidates)):
        if not ID_RE.match(pid):
            continue
        p = {"id": pid, "name": pid, "line": "", "folder": "", "chats": "", "repo": "", **projects.get(pid, {})}
        if pid in repo_names:
            p["repo"] = repo_names[pid]
        best = max(candidates.get(pid, []), key=lambda c: c[1], default=None)
        item = {**p, "state": "", "open": [], "loops": [], "next": [], "done": 0, "moved": None, "days": None,
                "status": "Parked", "auto_status": "Parked", "source": "", "by": "", "subject": "", "summary": ""}
        if best:
            md, date, author, subject, source = best
            parsed = parse_status(md)
            moved = datetime.fromisoformat(date)
            days = (now - moved).total_seconds() / 86400
            loops = [{k: l[k] for k in ("key", "text", "link", "due", "section")} for l in parsed["loops"]]
            item.update(state=parsed["state"], loops=loops, done=parsed["done"], next=parsed["next"],
                        open=parsed["open"] or parsed["next"][:4],
                        open_is_next=not parsed["open"] and bool(parsed["next"]),
                        moved=moved.date().isoformat(), days=max(0, int(days)), status=status_of(days),
                        auto_status=status_of(days), source=source, by=author, subject=subject)
            if not item["line"]:
                item["line"] = parsed["meta"].get("line", "")
            if item["name"] == pid and parsed["title"]:
                item["name"] = parsed["title"]
            if not item["folder"] and parsed["meta"].get("folder"):
                item["folder"] = parsed["meta"]["folder"]
            digest = hashlib.sha256((PROMPT_VERSION + MODEL + md).encode()).hexdigest()[:16]
            item["hash"] = digest
            body_chars = len(re.sub(r"(?m)^(#.*|\w+:.*|_.*_)$", "", md).strip())
            with summary_lock:
                s = summaries.get(pid)
                if body_chars < MIN_SUMMARY_CHARS:
                    pass
                elif s and s.get("hash") == digest:
                    item["summary"] = s["summary"]
                else:
                    if s:
                        item["summary_stale"] = s["summary"]
                    if (pid, digest) not in queued:
                        queued.add((pid, digest))
                        summary_queue.put((pid, digest, (item["name"], md)))
        b = bd.get(pid) or {}
        if b.get("state") in STATUSES:
            item["status"] = b["state"]
            item["status_set"] = True
        item["priority"] = b.get("priority") if b.get("priority") in (1, 2, 3) else None
        item["pinned"] = bool(b.get("pinned"))
        item["chat"] = smd.safe_chat_link(b.get("chat", ""))
        item["links"] = links_for(item, gh)
        item["app"] = ops.PROJECT_APP.get(pid, "")
        if item["line"] not in LINES:
            item["line"] = "Products and ideas" if not item["line"] else item["line"]
        out.append(item)
    out.sort(key=lambda x: (x["moved"] or ""), reverse=True)
    lines = reg.get("lines") or list(LINES)
    lines += [l for l in sorted({x["line"] for x in out}) if l not in lines]
    return {"generated": now.isoformat(timespec="seconds"), "lines": lines, "projects": out}


def get_data(force=False) -> dict:
    with cache_lock:
        if force or cache["data"] is None or time.time() - cache["at"] > STALE_SECONDS:
            cache["data"] = collect()
            cache["at"] = time.time()
        data = cache["data"]
    with summary_lock:
        for p in data["projects"]:
            s = summaries.get(p["id"])
            if s and not p["summary"] and s.get("hash") == p.get("hash"):
                p["summary"] = s["summary"]
    return data


def project(pid: str) -> dict:
    for p in get_data()["projects"]:
        if p["id"] == pid:
            return p
    raise KeyError(pid)


def refresher():
    while True:
        try:
            refresh_github()
            get_data(force=True)
        except Exception as e:
            print(f"refresh failed: {e}", flush=True)
        time.sleep(REFRESH_SECONDS)


# ---------- token API (tools without git access) ----------

def token() -> str:
    try:
        return (DATA / "token").read_text().strip()
    except OSError:
        return ""


def build_markdown(pid: str, body: dict, current: str) -> str:
    for key in ("markdown", "status_md", "content", "status"):
        if isinstance(body.get(key), str) and body[key].strip():
            return body[key].rstrip() + "\n"
    reg = {p["id"]: p for p in store.registry(LINES).get("projects", [])}.get(pid, {})
    cur = parse_status(current) if current else {"title": "", "meta": {}}
    name = body.get("name") or cur["title"] or reg.get("name") or pid
    line = body.get("line") or cur["meta"].get("line") or reg.get("line", "")
    where = (f"Folder: {reg['folder']}" if reg.get("folder") else
             f"Where: {cur['meta'].get('where') or reg.get('chats', '')}".rstrip(": "))
    state = body.get("state") or body.get("summary") or ""
    if not state:
        raise ValueError("JSON needs 'markdown' (full STATUS.md) or at least 'state'")

    def as_list(v):
        if isinstance(v, str):
            v = [x for x in re.split(r"\n|;", v)]
        return [str(x).strip().lstrip("-* ").strip() for x in (v or []) if str(x).strip()]

    out = [f"# {name}", ""]
    if line:
        out.append(f"Line: {line}")
    if where and not where.endswith(":"):
        out.append(where)
    out += ["", "## Current goal", str(state).strip(), "", "## Open items"]
    out += [f"- {i}" for i in as_list(body.get("open_items") or body.get("open"))] or ["- None."]
    nxt = as_list(body.get("next") or body.get("next_up"))
    if nxt:
        out += ["", "## Next up"] + [f"- {i}" for i in nxt]
    if body.get("notes"):
        out += ["", "## Notes", str(body["notes"]).strip()]
    return "\n".join(out) + "\n"


# ---------- dashboard writes ----------

def status_for_edit(pid: str):
    """(current newest STATUS.md, notes.git path, the notes.git content it must still match)."""
    p = project(pid)
    path = f"projects/{pid}/STATUS.md"
    notes_now = store.show(NOTES_GIT, "main", path)
    best = newest_status(pid, p.get("repo", ""))
    if best:
        md = best[0]
    else:
        where = f"Folder: {p['folder']}" if p.get("folder") else (f"Where: {p['chats']}" if p.get("chats") else "")
        md = smd.skeleton(pid, p.get("name", pid), p.get("line", ""), where)
    return md, path, notes_now, p


def short(text: str, n=60) -> str:
    return clip(re.sub(r"\s+", " ", text or "").strip(), n)


def loop_op(pid: str, body: dict, verb: str = "add loop") -> dict:
    op = body.get("op")
    md, path, notes_now, p = status_for_edit(pid)
    link = body.get("link")
    if link not in (None, "") and not smd.safe_chat_link(link):
        raise ValueError("chat links must be https://claude.ai/...")
    link = smd.safe_chat_link(link) if link is not None else None
    due = body.get("due")
    if due not in (None, "") and not smd.valid_due(due):
        raise ValueError("due date must be YYYY-MM-DD")
    due = smd.valid_due(due) if due is not None else None
    key = str(body.get("key") or "")
    try:
        if op == "add":
            text = smd.one_line(body.get("text"))
            new = smd.add_loop(md, text, link or "", due or "")
            msg = f"{pid}: {verb} \"{short(text)}\""
        else:
            entry = next((e for e in smd.loop_entries(md) if e["key"] == key), None)
            if not entry:
                raise store.Conflict("that loop changed since the page loaded; refresh and try again")
            label = short(entry["text"])
            if op == "edit":
                text = body.get("text")
                new = smd.edit_loop(md, key, text=smd.one_line(text) if text is not None else None, link=link, due=due)
                msg = f"{pid}: edit loop \"{label}\""
            elif op == "done":
                new = smd.edit_loop(md, key, done=True)
                msg = f"{pid}: done \"{label}\""
            elif op == "reopen":
                new = smd.edit_loop(md, key, done=False)
                msg = f"{pid}: reopen \"{label}\""
            elif op == "delete":
                new = smd.delete_loop(md, key)
                msg = f"{pid}: delete loop \"{label}\""
            else:
                raise ValueError("op must be add, edit, done, reopen or delete")
    except smd.LoopError as e:
        raise ValueError(str(e))
    res = store.commit_files({path: new}, msg, expect={path: notes_now})
    return {"ok": True, "commit": res["commit"], "subject": msg, "unchanged": res["unchanged"]}


def board_op(pid: str, body: dict) -> dict:
    project(pid)
    raw = store.board_raw()
    b = store.board()
    cur = dict(b["projects"].get(pid) or {})
    parts = []
    if "state" in body:
        s = body["state"]
        if s in (None, "", "auto"):
            cur.pop("state", None)
            parts.append("state auto")
        elif s in STATUSES:
            cur["state"] = s
            parts.append(f"state {s}")
        else:
            raise ValueError("state must be Active, Warm, Parked or auto")
    if "priority" in body:
        pr = body["priority"]
        if pr in (None, "", 0):
            cur.pop("priority", None)
            parts.append("no priority")
        elif pr in (1, 2, 3):
            cur["priority"] = pr
            parts.append(f"P{pr}")
        else:
            raise ValueError("priority must be 1, 2, 3 or empty")
    if "pinned" in body:
        if body["pinned"]:
            cur["pinned"] = True
            parts.append("pin")
        else:
            cur.pop("pinned", None)
            parts.append("unpin")
    if "chat" in body:
        c = body["chat"]
        if c in (None, ""):
            cur.pop("chat", None)
            parts.append("remove chat link")
        elif smd.safe_chat_link(c):
            cur["chat"] = smd.safe_chat_link(c)
            parts.append("set chat link")
        else:
            raise ValueError("chat links must be https://claude.ai/...")
    if not parts:
        raise ValueError("nothing to change")
    b["projects"][pid] = cur
    msg = f"{pid}: " + ", ".join(parts)
    res = store.commit_files({store.BOARD_PATH: store.dump_board(b)}, msg, expect={store.BOARD_PATH: raw or None})
    return {"ok": True, "commit": res["commit"], "subject": msg, "unchanged": res["unchanged"]}


# ---------- HTTP ----------

def read_json(handler, limit=64 * 1024) -> dict:
    length = int(handler.headers.get("Content-Length") or 0)
    if length <= 0 or length > limit:
        raise ValueError("body must be 1 byte to 64 KB")
    body = json.loads(handler.rfile.read(length).decode("utf-8", errors="replace"))
    if not isinstance(body, dict):
        raise ValueError("JSON body must be an object")
    return body


class Handler(BaseHTTPRequestHandler):
    server_version = "master/2"

    def log_message(self, fmt, *args):
        if not self.path.startswith("/api/projects") and self.path != "/healthz":
            print(f"{self.command} {self.path} {args[1] if len(args) > 1 else ''}", flush=True)

    def send(self, code, body, ctype="application/json; charset=utf-8", cache="no-store", headers=None):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                             "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path in ("/", "/index.html"):
            return self.send(200, INDEX_HTML, "text/html; charset=utf-8")
        if url.path == "/api/projects":
            return self.send(200, get_data(force="refresh" in q))
        if url.path == "/api/session":
            csrf, set_cookie = guard.session(self.headers)
            try:
                who, why = guard.verify_access(self.headers), ""
            except guard.Denied as e:
                who, why = "", str(e)
            return self.send(200, {"csrf": csrf, "write": bool(who), "why": why, "who": who, "features": FEATURES()},
                             headers={"Set-Cookie": set_cookie} if set_cookie else None)
        if url.path in PRIVATE_GETS:
            try:
                guard.verify_access(self.headers)
            except guard.Denied as e:
                return self.send(e.code, {"error": str(e)})
            try:
                return self.send(200, PRIVATE_GETS[url.path](q))
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            except ops.RunnerError as e:
                return self.send(503, {"error": str(e)})
            except Exception as e:
                print(f"GET {url.path} failed: {e!r}", flush=True)
                return self.send(500, {"error": "server error; see the master container log"})
        if url.path == "/healthz":
            return self.send(200, {"ok": True})
        if url.path.startswith("/fonts/") and url.path[7:] in FONTS:
            return self.send(200, FONTS[url.path[7:]], "font/woff2", "public, max-age=2592000, immutable")
        return self.send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if re.match(r"^/api/status/[^/?]+$", path):
            return self.token_status(path)
        route = ROUTES.get(path.split("/")[2] if path.startswith("/api/") and path.count("/") >= 2 else "")
        if not route:
            return self.send(404, {"error": "not found"})
        try:
            who = guard.check_write(self.headers)
        except guard.Denied as e:
            return self.send(e.code, {"error": str(e)})
        try:
            body = read_json(self)
            arg = path.split("/")[3] if path.count("/") >= 3 else ""
            if arg and not ID_RE.match(arg):
                raise ValueError("bad id")
            result = route(arg, body, who)
        except KeyError as e:
            return self.send(404, {"error": f"unknown project {e}"})
        except store.Conflict as e:
            return self.send(409, {"error": str(e)})
        except ops.RunnerError as e:
            return self.send(503, {"error": str(e)})
        except (ValueError, TypeError) as e:
            return self.send(400, {"error": str(e)})
        except Exception as e:
            print(f"POST {path} failed: {e!r}", flush=True)
            return self.send(500, {"error": "server error; see the master container log"})
        if isinstance(result, dict) and result.get("commit"):
            get_data(force=True)
            activity_cache["at"] = 0
        return self.send(200, result)

    def token_status(self, path):
        tok = token()
        if not tok:
            return self.send(503, {"error": "no token file on the server"})
        given = self.headers.get("Authorization", "").removeprefix("Bearer ").strip() or \
            self.headers.get("X-Master-Token", "").strip()
        if not secrets.compare_digest(given.encode(), tok.encode()):
            return self.send(401, {"error": "bad or missing token"})
        pid = path.rsplit("/", 1)[1].lower()
        if not ID_RE.match(pid):
            return self.send(400, {"error": "bad project id"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 64 * 1024:
            return self.send(413 if length else 400, {"error": "body must be 1 byte to 64 KB"})
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        known = {p["id"] for p in get_data()["projects"]}
        create = "create" in parse_qs(urlparse(self.path).query)
        source = self.headers.get("X-Source", "")
        try:
            if "json" in self.headers.get("Content-Type", "") or raw.lstrip().startswith("{"):
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError("JSON body must be an object")
                create = create or bool(body.get("create"))
                source = str(body.get("source") or source)
                current = git(NOTES_GIT, "show", f"main:projects/{pid}/STATUS.md", check=False)
                md = build_markdown(pid, body, current)
                message = body.get("message") or ""
            else:
                md, message = raw.rstrip() + "\n", ""
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        if pid not in known and not create:
            return self.send(404, {"error": f"unknown project '{pid}'; add ?create=1 to start a new one"})
        source = re.sub(r"[^\w .:/-]", "", source)[:60]
        message = re.sub(r"\s+", " ", str(message)).strip()[:200]
        subject = f"{pid}: {message or 'status update'}" + (f" (via {source})" if source else "")
        try:
            res = store.commit_files({f"projects/{pid}/STATUS.md": md}, subject, dashboard=False)
        except store.Conflict as e:
            return self.send(409, {"error": str(e)})
        get_data(force=True)
        out = {"ok": True, "id": pid, "commit": res["commit"][:7]}
        if res["unchanged"]:
            out["unchanged"] = True
        return self.send(200, out)


def r_loops(pid, body, who):
    return loop_op(pid, body)


def r_board(pid, body, who):
    return board_op(pid, body)


def r_revert(_, body, who):
    res = store.revert(str(body.get("commit") or ""))
    return {"ok": True, "commit": res["commit"], "reverted": res["reverted"], "unchanged": res["unchanged"]}


def r_capture(sub, body, who):
    projects = get_data()["projects"]
    if sub == "suggest":
        return smart.suggest(body.get("text", ""), projects, llm)
    if sub != "save":
        raise ValueError("use /api/capture/suggest or /api/capture/save")
    pid = str(body.get("project") or "")
    if not ID_RE.match(pid):
        raise ValueError("pick a project")
    project(pid)
    kind = body.get("kind")
    text = smd.one_line(body.get("text"))
    if not text:
        raise ValueError("nothing to save")
    link = body.get("link") or ""
    if link and not smd.safe_chat_link(link):
        raise ValueError("chat links must be https://claude.ai/...")
    if kind == "task":
        return loop_op(pid, {"op": "add", "text": text, "link": link, "due": body.get("due") or ""}, verb="capture task")
    if kind == "note":
        md, path, notes_now, _ = status_for_edit(pid)
        new = smd.add_note(md, text, smd.safe_chat_link(link), date.today().isoformat())
        msg = f"{pid}: capture note \"{short(text)}\""
        r = store.commit_files({path: new}, msg, expect={path: notes_now})
        return {"ok": True, "commit": r["commit"], "subject": msg, "unchanged": r["unchanged"]}
    raise ValueError("kind must be task or note")


ask_lock = threading.Lock()


def r_ask(_, body, who):
    # One question at a time: the local model is small and shares the CPU with everything else.
    if not ask_lock.acquire(timeout=5):
        raise store.Conflict("the model is busy with another question; try again in a moment")
    try:
        res = smart.ask(body.get("question", ""), get_data()["projects"], llm, date.today())
    except (OSError, KeyError) as e:
        raise store.Conflict(f"the local model did not answer ({e})")
    finally:
        ask_lock.release()
    res["model"] = MODEL
    return res


def r_ops(action, body, who):
    if action == "restart":
        svc = str(body.get("service") or "")
        if svc not in ops.RESTART:
            raise ValueError("that service is not on the restart list")
        res = ops.runner({"action": "restart", "service": svc}, timeout=150)
        log_op("restart", f"restart {svc}" + ("" if res.get("ok") else f" failed: {res.get('error', '')}"), res.get("ok"), who)
    elif action == "deploy":
        app = str(body.get("app") or "")
        if app not in ops.DEPLOY:
            raise ValueError("that app is not on the deploy list")
        res = ops.runner({"action": "deploy", "app": app}, timeout=30)
        log_op("deploy", f"redeploy {app} {res.get('rev', '')}".strip() + (" started" if res.get("ok") else f" failed: {res.get('error', '')}"),
               res.get("ok"), who)
    else:
        raise ValueError("use /api/ops/restart or /api/ops/deploy")
    if not res.get("ok"):
        raise store.Conflict(res.get("error") or "the runner refused")
    return res


def server_prompt(p: dict) -> str:
    repo = p.get("repo") or ""
    out = [f'Picking up "{p["name"]}" ({p["line"]}) on xps-server, started from Master view.']
    if repo:
        out.append(f"This folder is ~/work/{repo}, a clone of ~/git/{repo}.git (pushing main there deploys it when that repo has a hook). "
                   f"The Windows copy is {p.get('folder') or 'unknown'}.")
    else:
        out.append(f"This folder is ~/work/notes, a clone of ~/git/notes.git. The project's handoff file is projects/{p['id']}/STATUS.md. "
                   f"The work itself lives in {p.get('chats') or 'chats'}.")
    out.append(f"Last moved {p.get('moved') or 'unknown'} ({p['status']}{', P' + str(p['priority']) if p.get('priority') else ''}).")
    if p.get("summary"):
        out.append(f"Summary: {p['summary']}")
    if p.get("state") and p.get("state") != p.get("summary"):
        out.append(f"STATUS.md says: {p['state']}")
    if p.get("loops"):
        out.append("Open items:\n" + "\n".join(f"- {l['text']}" + (f" (due {l['due']})" if l.get("due") else "") for l in p["loops"]))
    out.append("Run git pull first. Read AGENTS.md and STATUS.md if present, tell me in two lines where things stand, "
               "confirm the next step with me, and update STATUS.md (commit and push) before you finish.")
    return "\n".join(out)


def r_ai(action, body, who):
    pid = str(body.get("project") or "")
    p = project(pid)
    if action == "start":
        res = ops.runner({"action": "session", "project": pid, "repo": p.get("repo") or "", "name": p["name"],
                          "prompt": server_prompt(p)}, timeout=90)
        if res.get("ok") and not res.get("exists"):
            log_op("session", f"start Claude session for {pid}", True, who)
    elif action == "stop":
        res = ops.runner({"action": "stop_session", "project": pid}, timeout=10)
        if res.get("ok"):
            log_op("session", f"stop Claude session for {pid}", True, who)
    else:
        raise ValueError("use /api/ai/start or /api/ai/stop")
    if not res.get("ok"):
        raise store.Conflict(res.get("error") or "the runner refused")
    attach = f"tmux attach -t {res.get('tmux', '')}"
    res["attach"] = f"ssh -t {SSH_TARGET} {attach}" if SSH_TARGET else attach
    return res


ROUTES = {"loops": r_loops, "board": r_board, "revert": r_revert, "capture": r_capture, "ask": r_ask,
          "ops": r_ops, "ai": r_ai}


# ---------- daily plan and activity ----------

PLAN_FILE = DATA / "plan.json"
plan_lock = threading.Lock()


def daily_plan(q) -> dict:
    today = date.today()
    projects = get_data()["projects"]
    with plan_lock:
        snap = load_json(PLAN_FILE, {})
        if snap.get("date") != today.isoformat() or "refresh" in q:
            snap = {"date": today.isoformat(), "made": datetime.now().isoformat(timespec="minutes"),
                    "items": smart.plan(projects, today)}
            save_json(PLAN_FILE, snap)
    live = {(p["id"], l["key"]) for p in projects for l in p["loops"]}
    for it in snap["items"]:
        it["done"] = (it["pid"], it["key"]) not in live
    return snap


activity_cache = {"at": 0.0, "data": None}


def activity(q) -> dict:
    if activity_cache["data"] and time.time() - activity_cache["at"] < 20 and "refresh" not in q:
        return activity_cache["data"]
    events = []
    for repo in sorted(GIT_ROOT.glob("*.git")):
        name = repo.name[:-4]
        if not repo.is_dir() or not store.has_main(repo):
            continue
        logs = store.repo_log(repo)
        undone = {r for c in logs for r in c["reverts"]}
        for c in logs:
            kind = ("dashboard" if c["dashboard"] else "status") if name == NOTES else "commit"
            ev = {"type": kind, "repo": name, "at": c["at"], "by": c["by"], "text": c["subject"],
                  "commit": c["commit"] if c["dashboard"] else c["commit"][:7]}
            if c["dashboard"]:
                ev["undoable"] = not c["reverts"] and c["commit"] not in undone
            events.append(ev)
    for d in store.deploy_events(GIT_ROOT / "deploy.log"):
        events.append({"type": "deploy", "repo": d["app"], "at": d["end"] or d["at"], "rev": d["rev"],
                       "ok": d["exit"] == 0, "running": d["exit"] is None,
                       "text": f"deploy {d['app']} {d['rev']}".strip() + (
                           " started" if d["exit"] is None else " ok" if d["exit"] == 0 else f" failed (exit {d['exit']})")})
    for o in read_ops():
        events.append(o)

    def ts(e):
        try:
            return datetime.fromisoformat(e["at"].replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError):
            return 0
    events.sort(key=ts, reverse=True)
    cutoff = time.time() - 14 * 86400
    data = {"events": [e for e in events if ts(e) >= cutoff][:120]}
    activity_cache.update(at=time.time(), data=data)
    return data


OPS_LOG = DATA / "ops.jsonl"


def log_op(kind: str, text: str, ok=True, who=""):
    rec = {"type": "op", "op": kind, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "text": text, "ok": ok, "by": who}
    with open(OPS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    activity_cache["at"] = 0


def read_ops(n=200) -> list:
    try:
        lines = OPS_LOG.read_text("utf-8").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for l in lines:
        try:
            out.append(json.loads(l))
        except ValueError:
            pass
    return out
# Reads that need a Cloudflare Access login (the board itself stays as it was).
PRIVATE_GETS = {"/api/changes": lambda q: {"changes": store.dashboard_commits()},
                "/api/plan": lambda q: daily_plan(q),
                "/api/activity": lambda q: activity(q),
                "/api/server": lambda q: ops.panel(fresh="refresh" in q),
                "/api/logs": lambda q: get_logs(q)}


def get_logs(q) -> dict:
    svc = (q.get("service") or [""])[0]
    if svc not in ops.LOGS:
        raise ValueError("that service is not on the logs list")
    try:
        lines = max(20, min(int((q.get("lines") or ["300"])[0]), 3000))
    except ValueError:
        lines = 300
    return ops.runner({"action": "logs", "service": svc, "lines": lines}, timeout=40)


def FEATURES():
    return {"capture": True, "ask": True, "plan": True, "activity": True, "ops": True}


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    guard.secret()
    threading.Thread(target=summary_worker, daemon=True).start()
    threading.Thread(target=refresher, daemon=True).start()
    threading.Thread(target=ops.monitor, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    print(f"master view on http://{BIND}:{PORT} (git {GIT_ROOT}, model {MODEL}, access {'required' if guard.REQUIRE_ACCESS else 'OFF'})",
          flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
