#!/usr/bin/env python3
"""master-runner: the only part of Master view that can touch Docker. Runs on the host as cg.

Listens on a Unix socket (no TCP) that is mounted into the master container, one JSON request per
connection. It does a fixed set of things to a fixed set of containers, with fixed argv lists and no
shell. The master container never gets the Docker socket.

  status                     containers, disk, memory, load, Claude sessions
  logs     service lines     docker logs --tail (service from LOGS)
  restart  service           docker restart (service from RESTART)
  deploy   app               re-run that app's post-receive hook on its current main (app from DEPLOY)
  session  project ...       start `claude --remote-control` in tmux for one project (mv-<id>)
  stop_session project       end that tmux session

Installed copy: ~/ai-stack/runner/ (see install.sh). Edits here do nothing until install.sh runs again.
"""

import json
import os
import re
import shutil
import socketserver
import subprocess
import threading
import time
from pathlib import Path

HOME = Path.home()
STACK = HOME / "ai-stack"
GIT = HOME / "git"
WORK = HOME / "work"
SOCK_DIR = STACK / "data" / "runner"
SOCK = SOCK_DIR / "runner.sock"
HERE = Path(__file__).resolve().parent
CLAUDE = shutil.which("claude") or str(HOME / ".local/bin/claude")

# The allowlist. Container names are the compose container_name values.
LOGS = ("cloudflared", "litellm", "ollama-relay", "jobcopilot", "weather-ai", "outings", "master",
        "cg-builds-site", "ai-memory", "ai-memory-lan")
# Not cloudflared: the apps share its network namespace, and restarting it cuts them all off
# until they are recreated. Restart it from a shell with `docker compose up -d` instead.
RESTART = tuple(s for s in LOGS if s != "cloudflared")
# Apps whose ~/git/<app>.git has the push-to-deploy hook.
DEPLOY = ("jobcopilot", "weather-ai", "outings", "cg-builds-site", "master")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SINCE_RE = re.compile(r"^\d{1,3}[mh]$")
deploying: dict = {}
lock = threading.Lock()


def run(argv, timeout=30, input_bytes=None):
    r = subprocess.run(argv, capture_output=True, timeout=timeout, input=input_bytes)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def meminfo():
    m = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        m[k] = int(v.split()[0]) * 1024
    return {"total": m["MemTotal"], "available": m["MemAvailable"],
            "swap_total": m.get("SwapTotal", 0), "swap_free": m.get("SwapFree", 0)}


def status(_req):
    code, out, err = run(["docker", "inspect", *LOGS], timeout=20)
    containers = []
    found = set()
    try:
        for c in json.loads(out or "[]"):
            name = c["Name"].lstrip("/")
            found.add(name)
            st = c["State"]
            containers.append({"name": name, "status": st.get("Status"), "running": st.get("Running"),
                               "health": (st.get("Health") or {}).get("Status", ""),
                               "started": st.get("StartedAt"), "restarts": c.get("RestartCount", 0),
                               "exit": st.get("ExitCode"), "oom": st.get("OOMKilled", False),
                               "image": c["Config"].get("Image", "")})
    except ValueError:
        pass
    for name in LOGS:
        if name not in found:
            containers.append({"name": name, "status": "missing", "running": False})
    du = shutil.disk_usage("/")
    load = Path("/proc/loadavg").read_text().split()[:3]
    uptime = float(Path("/proc/uptime").read_text().split()[0])
    code, out, _ = run(["tmux", "list-sessions", "-F", "#{session_name}\t#{session_created}"], timeout=5)
    sessions = [dict(zip(("name", "created"), l.split("\t"))) for l in out.splitlines() if l.startswith("mv-")]
    with lock:
        busy = [a for a, p in deploying.items() if p.poll() is None]
    return {"ok": True, "containers": containers,
            "disk": {"total": du.total, "used": du.used, "free": du.free, "path": "/"},
            "memory": meminfo(), "load": [float(x) for x in load], "cpus": os.cpu_count(), "uptime": uptime,
            "sessions": sessions, "claude": Path(CLAUDE).exists(), "deploying": busy,
            "allow": {"logs": LOGS, "restart": RESTART, "deploy": DEPLOY}}


def logs(req):
    svc = req.get("service")
    if svc not in LOGS:
        return {"ok": False, "error": "service not in the logs allowlist"}
    lines = max(10, min(int(req.get("lines") or 200), 20000))
    argv = ["docker", "logs", "--timestamps", "--tail", str(lines)]
    since = str(req.get("since") or "")
    if since:
        if not SINCE_RE.match(since):
            return {"ok": False, "error": "since must look like 30m or 72h"}
        argv += ["--since", since]
    p = subprocess.run(argv + [svc], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
    text = p.stdout.decode("utf-8", "replace")
    if len(text) > 2_000_000:
        text = text[-2_000_000:]
    return {"ok": p.returncode == 0, "service": svc, "text": text}


def restart(req):
    svc = req.get("service")
    if svc not in RESTART:
        return {"ok": False, "error": "service not in the restart allowlist"}
    if svc == "master":
        # The request comes from master itself: answer first, restart a moment later.
        subprocess.Popen(["sh", "-c", "sleep 2; exec docker restart -t 10 master"], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "service": svc, "started": True}
    code, out, err = run(["docker", "restart", "-t", "20", svc], timeout=120)
    return {"ok": code == 0, "service": svc, "error": err.strip()[-300:] if code else ""}


def deploy(req):
    app = req.get("app")
    if app not in DEPLOY:
        return {"ok": False, "error": "app not in the deploy allowlist"}
    repo = GIT / f"{app}.git"
    hook = repo / "hooks" / "post-receive"
    if not os.access(hook, os.X_OK):
        return {"ok": False, "error": f"{app}.git has no executable post-receive hook"}
    code, sha, _ = run(["git", "--git-dir", str(repo), "rev-parse", "--verify", "-q", "refs/heads/main"], timeout=10)
    sha = sha.strip()
    if code or not sha:
        return {"ok": False, "error": f"{app}.git has no main branch"}
    with lock:
        p = deploying.get(app)
        if p and p.poll() is None:
            return {"ok": False, "error": f"{app} is already deploying"}
        env = dict(os.environ, GIT_DIR=str(repo))
        # Same input git gives the hook on a push of main; the hook logs to ~/git/deploy.log.
        p = subprocess.Popen([str(hook)], cwd=str(repo), env=env, stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        p.stdin.write(f"{sha} {sha} refs/heads/main\n".encode())
        p.stdin.close()
        deploying[app] = p
    return {"ok": True, "app": app, "rev": sha[:7], "started": True}


def session(req):
    pid = str(req.get("project") or "")
    if not ID_RE.match(pid):
        return {"ok": False, "error": "bad project id"}
    repo = str(req.get("repo") or "")
    if repo and (not ID_RE.match(repo) or not (GIT / f"{repo}.git").is_dir()):
        return {"ok": False, "error": "no such repo in ~/git"}
    prompt = str(req.get("prompt") or "")
    if not prompt.strip() or len(prompt) > 8000:
        return {"ok": False, "error": "prompt must be 1 to 8000 characters"}
    name = re.sub(r"[^\w .,()-]", "", str(req.get("name") or pid))[:60].strip() or pid
    tname = f"mv-{pid}".replace(".", "-")
    code, _, _ = run(["tmux", "has-session", "-t", f"={tname}"], timeout=5)
    if code == 0:
        full = screen(tname, 2000, keep=0)
        scr = screen(tname)
        return {"ok": True, "exists": True, "tmux": tname, "screen": scr, "hint": hint_for(scr), "url": session_url(full)}
    WORK.mkdir(exist_ok=True)
    src = repo or "notes"
    folder = WORK / src
    if not folder.exists():
        code, _, err = run(["git", "clone", "-q", str(GIT / f"{src}.git"), str(folder)], timeout=120)
        if code:
            return {"ok": False, "error": f"clone failed: {err.strip()[-300:]}"}
    trust(folder)
    pdir = WORK / ".mv-prompts"
    pdir.mkdir(exist_ok=True)
    pfile = pdir / f"{pid}.txt"
    pfile.write_text(prompt, "utf-8")
    label = f"MV {name}"
    code, _, err = run(["tmux", "new-session", "-d", "-s", tname, "-x", "200", "-y", "50", "-c", str(folder),
                        str(HERE / "start-session.sh"), CLAUDE, str(pfile), label], timeout=10)
    if code:
        return {"ok": False, "error": f"tmux failed: {err.strip()[-300:]}"}
    scr, url = "", ""
    for _ in range(40):  # wait up to ~40 s for Remote Control to print the session link
        time.sleep(1)
        full = screen(tname, 200, keep=0)
        url = session_url(full)
        scr = screen(tname)
        if url or hint_for(full):
            break
    return {"ok": True, "tmux": tname, "folder": str(folder), "name": label, "screen": scr, "hint": hint_for(scr),
            "url": url}


CLAUDE_JSON = HOME / ".claude.json"


def trust(folder: Path):
    """Mark one runner-made clone (a direct child of ~/work) as trusted in Claude Code's config.

    Claude Code asks "do you trust this folder?" once per exact folder, before Remote Control starts,
    so a session started from the dashboard would otherwise wait for a terminal. CG approved this for
    ~/work clones of his own ~/git repos on 2026-12-14. Running Claude processes also rewrite this
    file, so write atomically and check that the flag stuck.
    """
    folder = folder.resolve()
    if folder.parent != WORK.resolve():
        raise ValueError("only folders directly under ~/work are trusted automatically")
    for _ in range(3):
        try:
            d = json.loads(CLAUDE_JSON.read_text("utf-8"))
        except (OSError, ValueError):
            return
        entry = d.setdefault("projects", {}).setdefault(str(folder), {})
        if entry.get("hasTrustDialogAccepted"):
            return
        entry["hasTrustDialogAccepted"] = True
        tmp = CLAUDE_JSON.with_name(".claude.json.mv-tmp")
        tmp.write_text(json.dumps(d, indent=2), "utf-8")
        tmp.chmod(0o600)
        tmp.replace(CLAUDE_JSON)
        time.sleep(0.3)


def session_url(text: str) -> str:
    m = re.findall(r"https://claude\.ai/code/session_[A-Za-z0-9]+", text)
    return m[-1] if m else ""


def screen(tname, history=0, keep=25):
    argv = ["tmux", "capture-pane", "-p", "-t", f"={tname}:"] + (["-S", f"-{history}"] if history else [])
    code, out, _ = run(argv, timeout=5)
    lines = [l.rstrip() for l in out.splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines[-keep:] if keep else lines)


SETUP_HINTS = (
    (("Let's get started", "Choose the text style", "Select login method", "/login", "Not logged in"),
     "Claude Code on xps-server is not set up for cg yet. Run `claude` once over SSH, finish the setup and log in, then try again."),
    (("Do you trust the files", "trust this folder", "Yes, proceed"),
     "Claude is asking whether to trust the folder. Attach with tmux and answer once; later sessions there start straight away."),
)


def hint_for(text: str) -> str:
    for needles, hint in SETUP_HINTS:
        if any(n in text for n in needles):
            return hint
    return ""


def stop_session(req):
    pid = str(req.get("project") or "")
    if not ID_RE.match(pid):
        return {"ok": False, "error": "bad project id"}
    tname = f"mv-{pid}".replace(".", "-")
    code, _, err = run(["tmux", "kill-session", "-t", f"={tname}"], timeout=5)
    return {"ok": code == 0, "tmux": tname, "error": err.strip() if code else ""}


ACTIONS = {"status": status, "logs": logs, "restart": restart, "deploy": deploy, "session": session,
           "stop_session": stop_session}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            raw = self.rfile.readline(64 * 1024)
            req = json.loads(raw or b"{}")
            fn = ACTIONS.get(req.get("action"))
            res = fn(req) if fn else {"ok": False, "error": "unknown action"}
        except subprocess.TimeoutExpired:
            res = {"ok": False, "error": "timed out"}
        except Exception as e:
            res = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
        if req.get("action") in ("restart", "deploy", "session", "stop_session"):
            print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {req.get('action')} "
                  f"{req.get('service') or req.get('app') or req.get('project')} -> {'ok' if res.get('ok') else res.get('error')}",
                  flush=True)
        self.wfile.write(json.dumps(res).encode() + b"\n")


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def main():
    SOCK_DIR.mkdir(parents=True, exist_ok=True)
    SOCK.unlink(missing_ok=True)
    old = os.umask(0o007)
    srv = Server(str(SOCK), Handler)
    os.umask(old)
    os.chmod(SOCK, 0o660)
    print(f"master-runner on {SOCK}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
