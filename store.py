"""Git access: read files from bare repos, commit to notes.git, revert dashboard commits.

Every dashboard change is one commit on notes.git main with a `Via: master-dashboard` trailer,
so the activity feed can find it and Undo can revert exactly that commit.
"""

import json
import os
import re
import secrets
import subprocess
import threading
from pathlib import Path

GIT_ROOT = Path(os.environ.get("GIT_ROOT", "/git"))
DATA = Path(os.environ.get("DATA_DIR", "/data"))
NOTES = "notes"
NOTES_GIT = GIT_ROOT / f"{NOTES}.git"
BOARD_PATH = "board.json"
TRAILER = "Via: master-dashboard"
AUTHOR = {"GIT_AUTHOR_NAME": "cg", "GIT_AUTHOR_EMAIL": "cg@xps-server",
          "GIT_COMMITTER_NAME": "cg", "GIT_COMMITTER_EMAIL": "cg@xps-server"}
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
write_lock = threading.Lock()


class Conflict(RuntimeError):
    pass


def git(repo: Path, *args, input_bytes=None, env=None, check=True) -> str:
    cmd = ["git", "-c", "safe.directory=*", "--git-dir", str(repo), *args]
    full_env = dict(os.environ, HOME=os.environ.get("HOME", "/tmp"), **(env or {}))
    r = subprocess.run(cmd, input=input_bytes, capture_output=True, env=full_env, timeout=20)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout.decode("utf-8", errors="replace") if r.returncode == 0 else ""


def has_main(repo: Path) -> bool:
    return bool(git(repo, "rev-parse", "--verify", "-q", "refs/heads/main", check=False).strip())


def show(repo: Path, rev: str, path: str):
    """File content at rev:path, or None when it does not exist."""
    r = subprocess.run(["git", "-c", "safe.directory=*", "--git-dir", str(repo), "cat-file", "-p", f"{rev}:{path}"],
                       capture_output=True, timeout=20)
    return r.stdout.decode("utf-8", errors="replace") if r.returncode == 0 else None


def file_at_main(repo: Path, path: str):
    """(content, iso date, author, subject) of path on main, or None."""
    content = git(repo, "show", f"main:{path}", check=False)
    if not content:
        return None
    log = git(repo, "log", "-1", "--format=%cI%x1f%an%x1f%s", "main", "--", path, check=False).strip()
    if not log:
        return None
    date, author, subject = (log.split("\x1f") + ["", ""])[:3]
    return content, date, author, subject


def main_sha(repo: Path = NOTES_GIT) -> str:
    return git(repo, "rev-parse", "--verify", "-q", "refs/heads/main", check=False).strip()


def commit_files(changes: dict, message: str, dashboard=True, expect=None) -> dict:
    """Write {path: content or None (delete)} to notes.git main as one commit.

    expect: optional {path: content or None} that must still be current, else Conflict.
    Returns {"commit": full sha, "unchanged": bool}.
    """
    if dashboard and TRAILER not in message:
        message = message.rstrip() + "\n\n" + TRAILER
    with write_lock:
        for _ in range(3):
            parent = main_sha()
            if expect:
                for path, want in expect.items():
                    if (show(NOTES_GIT, parent, path) if parent else None) != want:
                        raise Conflict(f"{path} changed since you loaded it; refresh and try again")
            if parent and all((show(NOTES_GIT, parent, p) == c) for p, c in changes.items()):
                return {"commit": parent, "unchanged": True}
            index = DATA / f".index-{secrets.token_hex(4)}"
            env = {"GIT_INDEX_FILE": str(index), **AUTHOR}
            try:
                if parent:
                    git(NOTES_GIT, "read-tree", parent, env=env)
                for path, content in changes.items():
                    if content is None:
                        git(NOTES_GIT, "update-index", "--index-info", env=env,
                            input_bytes=f"0 {'0' * 40}\t{path}\n".encode())
                    else:
                        blob = git(NOTES_GIT, "hash-object", "-w", "--stdin", input_bytes=content.encode()).strip()
                        git(NOTES_GIT, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
                tree = git(NOTES_GIT, "write-tree", env=env).strip()
            finally:
                index.unlink(missing_ok=True)
            args = ["commit-tree", tree, "-m", message] + (["-p", parent] if parent else [])
            commit = git(NOTES_GIT, *args, env=env).strip()
            ok = subprocess.run(["git", "-c", "safe.directory=*", "--git-dir", str(NOTES_GIT), "update-ref",
                                 "refs/heads/main", commit, parent or "0" * 40], capture_output=True)
            if ok.returncode == 0:
                return {"commit": commit, "unchanged": False}
        raise Conflict("notes.git main kept moving; try again")


# ---------- registry and board.json ----------

def registry(lines_default) -> dict:
    raw = git(NOTES_GIT, "show", "main:projects.json", check=False) if NOTES_GIT.exists() else ""
    try:
        return json.loads(raw)
    except ValueError:
        return {"lines": list(lines_default), "projects": []}


def board_raw() -> str:
    return (show(NOTES_GIT, "main", BOARD_PATH) or "") if NOTES_GIT.exists() else ""


def board() -> dict:
    try:
        b = json.loads(board_raw() or "{}")
    except ValueError:
        b = {}
    if not isinstance(b.get("projects"), dict):
        b["projects"] = {}
    return b


def dump_board(b: dict) -> str:
    # Drop empty entries so the file stays small and diffs stay readable.
    b["projects"] = {k: v for k, v in sorted(b["projects"].items()) if v}
    return json.dumps(b, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


# ---------- dashboard history and revert ----------

def dashboard_commits(limit=40) -> list:
    out = git(NOTES_GIT, "log", "main", f"-n{limit}", "--grep", f"^{TRAILER}$",
              "--format=%H%x1f%cI%x1f%s", check=False)
    rows = []
    for line in out.splitlines():
        sha, date, subject = (line.split("\x1f") + ["", ""])[:3]
        rows.append({"commit": sha, "at": date, "subject": subject})
    return rows


def revert(sha: str) -> dict:
    if not SHA_RE.match(sha or ""):
        raise ValueError("bad commit id")
    full = git(NOTES_GIT, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}", check=False).strip()
    if not full:
        raise ValueError("no such commit")
    if subprocess.run(["git", "-c", "safe.directory=*", "--git-dir", str(NOTES_GIT), "merge-base", "--is-ancestor",
                       full, "main"], capture_output=True).returncode != 0:
        raise ValueError("that commit is not on main")
    body = git(NOTES_GIT, "log", "-1", "--format=%B", full)
    if TRAILER not in body:
        raise ValueError("only changes made from the dashboard can be undone here")
    parents = git(NOTES_GIT, "log", "-1", "--format=%P", full).split()
    if len(parents) != 1:
        raise ValueError("cannot undo a root or merge commit")
    paths = [p for p in git(NOTES_GIT, "diff-tree", "--no-commit-id", "--name-only", "-r", full).splitlines() if p]
    changes, expect = {}, {}
    for p in paths:
        changes[p] = show(NOTES_GIT, parents[0], p)
        expect[p] = show(NOTES_GIT, full, p)
    subject = body.splitlines()[0] if body else full[:7]
    try:
        res = commit_files(changes, f"Undo: {subject}"[:200] + f"\n\nReverts: {full}", expect=expect)
    except Conflict:
        raise Conflict("a newer change touched the same file; undo that one first")
    return {**res, "reverted": full, "paths": paths}


# ---------- activity ----------

def repo_log(repo: Path, days=14, n=40) -> list:
    out = git(repo, "log", "main", f"--since={days}.days.ago", f"-n{n}",
              "--format=%H%x1f%cI%x1f%an%x1f%s%x1f%b%x1e", check=False)
    rows = []
    for rec in out.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        sha, at, author, subject, body = (rec.split("\x1f") + [""] * 5)[:5]
        rows.append({"commit": sha, "at": at, "by": author, "subject": subject, "dashboard": TRAILER in body,
                     "reverts": re.findall(r"(?m)^Reverts: ([0-9a-f]{40})$", body)})
    return rows


DEPLOY_START = re.compile(r"^===== (\S+) deploy (\S+) (\S+) =====$")
DEPLOY_END = re.compile(r"^===== (\S+) (\S+) finished, exit (\d+) =====$")


def deploy_events(log: Path, max_bytes=400_000) -> list:
    try:
        with open(log, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    events, open_ = [], {}
    for line in text.splitlines():
        m = DEPLOY_START.match(line.strip())
        if m:
            open_[m.group(2)] = {"at": m.group(1), "app": m.group(2), "rev": m.group(3)[:7]}
            continue
        m = DEPLOY_END.match(line.strip())
        if m:
            start = open_.pop(m.group(2), {"at": m.group(1), "app": m.group(2), "rev": ""})
            events.append({**start, "end": m.group(1), "exit": int(m.group(3))})
    for app, start in open_.items():
        events.append({**start, "end": "", "exit": None})
    return events
