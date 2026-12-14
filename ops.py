"""Server panel and alerts. Talks to master-runner over its Unix socket; never to Docker.

A monitor thread samples every minute: tunnel readiness from cloudflared's metrics server (same
network namespace, 127.0.0.1:20241), containers, disk and memory from the runner, and loaded Ollama
models through ollama-relay (127.0.0.1:11434). Conditions open and close alerts in /data/alerts.json.
Every ten minutes it also reads cloudflared's own log for tunnel drops, so drops from before the
monitor started (or while the page was unreachable) still show up.
"""

import json
import os
import re
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import urlopen

DATA = Path(os.environ.get("DATA_DIR", "/data"))
RUNNER_SOCK = os.environ.get("RUNNER_SOCK", "/runner/runner.sock")
TUNNEL_METRICS = os.environ.get("TUNNEL_METRICS", "http://127.0.0.1:20241")
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
ALERTS = DATA / "alerts.json"
SAMPLE_SECONDS = 60
# Mirrors of the runner's allowlist, for the UI and for refusing early. The runner decides.
LOGS = ("cloudflared", "litellm", "ollama-relay", "jobcopilot", "weather-ai", "outings", "master",
        "cg-builds-site", "ai-memory", "ai-memory-lan")
RESTART = tuple(s for s in LOGS if s != "cloudflared")
DEPLOY = ("jobcopilot", "weather-ai", "outings", "cg-builds-site", "master")
PROJECT_APP = {"jobcopilot": "jobcopilot", "weather-ai": "weather-ai", "outings": "outings"}

state = {"sample": None, "at": 0.0, "tunnel_log_at": 0.0}
lock = threading.Lock()


class RunnerError(RuntimeError):
    pass


def runner(req: dict, timeout=60) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(RUNNER_SOCK)
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(262144)
            if not chunk:
                break
            buf += chunk
    except OSError as e:
        raise RunnerError(f"runner not reachable ({e.__class__.__name__}); is master-runner running on the host?")
    finally:
        s.close()
    try:
        return json.loads(buf)
    except ValueError:
        raise RunnerError("runner sent a bad reply")


def get_json(url, timeout=4):
    with urlopen(url, timeout=timeout) as r:
        return json.load(r)


def tunnel():
    try:
        j = get_json(TUNNEL_METRICS + "/ready")
        return {"ok": True, "connections": j.get("readyConnections", 0), "status": j.get("status")}
    except Exception as e:
        # /ready answers 503 with readyConnections 0 when the tunnel is down
        body = getattr(e, "read", lambda: b"")()
        try:
            j = json.loads(body or b"{}")
            return {"ok": True, "connections": j.get("readyConnections", 0), "status": j.get("status")}
        except ValueError:
            return {"ok": False, "connections": 0, "error": str(e)[:120]}


def ollama():
    out = {"ok": True, "loaded": [], "pulled": []}
    try:
        for m in get_json(OLLAMA + "/api/ps").get("models", []):
            out["loaded"].append({"name": m.get("name"), "vram": m.get("size_vram", 0), "size": m.get("size", 0),
                                  "until": m.get("expires_at", "")})
        out["pulled"] = sorted(m.get("name") for m in get_json(OLLAMA + "/api/tags").get("models", []))
    except Exception as e:
        out.update(ok=False, error=str(e)[:120])
    return out


# ---------- alerts ----------

def load_alerts() -> list:
    try:
        return json.loads(ALERTS.read_text("utf-8"))
    except (OSError, ValueError):
        return []


def save_alerts(a: list):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    a = [x for x in a if not x.get("end") or x["end"] >= cutoff][-300:]
    tmp = ALERTS.with_suffix(".tmp")
    tmp.write_text(json.dumps(a, indent=1), "utf-8")
    tmp.replace(ALERTS)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def evaluate(sample: dict, prev: dict) -> list:
    """Conditions that hold now: list of (key, level, message)."""
    out = []
    t = sample["tunnel"]
    if not t.get("ok") or t.get("connections", 0) == 0:
        out.append(("tunnel", "crit", "Cloudflare tunnel down: 0 connections"))
    r = sample.get("runner") or {}
    if not r.get("ok"):
        out.append(("runner", "warn", "master-runner not reachable: " + (r.get("error") or "")[:120]))
        return out
    for c in r.get("containers", []):
        if not c.get("running"):
            out.append((f"ct:{c['name']}", "crit", f"{c['name']} is {c.get('status')}"))
        elif c.get("health") == "unhealthy":
            out.append((f"ct:{c['name']}", "warn", f"{c['name']} reports unhealthy"))
    d = r.get("disk") or {}
    if d.get("total"):
        pct = 100 * d["used"] / d["total"]
        if pct >= 95:
            out.append(("disk", "crit", f"Disk {pct:.0f}% full"))
        elif pct >= 85:
            out.append(("disk", "warn", f"Disk {pct:.0f}% full"))
    m = r.get("memory") or {}
    if m.get("total") and m["available"] / m["total"] < 0.08:
        out.append(("mem", "warn", f"Memory low: {m['available'] / 2**30:.1f} GB available"))
    return out


def restarts(sample: dict, prev: dict) -> list:
    """One-off events: a container restarted (its start time moved) since the last sample."""
    if not prev or not (prev.get("runner") or {}).get("ok") or not (sample.get("runner") or {}).get("ok"):
        return []
    before = {c["name"]: c for c in prev["runner"].get("containers", [])}
    ev = []
    for c in sample["runner"].get("containers", []):
        b = before.get(c["name"])
        if b and c.get("started") and b.get("started") and c["started"] != b["started"] and c.get("running"):
            ev.append((f"rs:{c['name']}", "info", f"{c['name']} restarted"))
    return ev


def apply(conditions: list, events: list):
    with lock:
        alerts = load_alerts()
        open_ = {a["key"]: a for a in alerts if not a.get("end") and a.get("kind") == "live"}
        now = now_iso()
        live = {k for k, _, _ in conditions}
        for key, level, msg in conditions:
            if key in open_:
                open_[key].update(level=level, msg=msg)
            else:
                alerts.append({"key": key, "kind": "live", "level": level, "msg": msg, "start": now, "end": None})
        for key, a in open_.items():
            if key not in live:
                a["end"] = now
        for key, level, msg in events:
            alerts.append({"key": key, "kind": "event", "level": level, "msg": msg, "start": now, "end": now})
        save_alerts(alerts)


# ---------- tunnel drops from cloudflared's log ----------

LOG_TS = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)")
CONN = re.compile(r"connIndex=(\d+)")
LOSS = ("Connection terminated", "Unregistered tunnel connection", "Serve tunnel error")


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00").split(".")[0] + ("+00:00" if "." in s else ""))


def tunnel_outages(text: str) -> list:
    """[(start, end or None)] when every tunnel connection was down, from cloudflared log lines."""
    up, seen, first_loss, down_since, out = set(), set(), None, None, []
    for line in text.splitlines():
        m = CONN.search(line)
        tss = LOG_TS.findall(line)
        if not m or not tss:
            continue
        ts = tss[-1]  # docker --timestamps prefixes its own; cloudflared's own stamp comes last
        i = int(m.group(1))
        if "Registered tunnel connection" in line:
            seen.add(i)
            up.add(i)
            if down_since:
                out.append((down_since, ts))
                down_since = None
            if up >= seen:
                first_loss = None
        elif any(k in line for k in LOSS):
            if i not in seen:
                seen.add(i)
                up.add(i)
            if first_loss is None:
                first_loss = ts
            up.discard(i)
            if not up and down_since is None:
                down_since = first_loss
    if down_since:
        out.append((down_since, None))
    return out


def incidents(outages: list, gap_hours=2) -> list:
    """Group drops less than gap_hours apart into one incident."""
    groups = []
    for s, e in outages:
        if groups and groups[-1]["end"] and parse_ts(s) - parse_ts(groups[-1]["end"]) < timedelta(hours=gap_hours):
            groups[-1]["drops"].append((s, e))
            groups[-1]["end"] = e
        else:
            groups.append({"start": s, "end": e, "drops": [(s, e)]})
    for g in groups:
        down = sum(((parse_ts(e) if e else datetime.now(timezone.utc)) - parse_ts(s)).total_seconds() for s, e in g["drops"])
        g["down_seconds"] = int(down)
    return groups


def scan_tunnel_log():
    try:
        r = runner({"action": "logs", "service": "cloudflared", "lines": 20000, "since": "72h"}, timeout=40)
    except RunnerError:
        return
    if not r.get("ok"):
        return
    found = incidents(tunnel_outages(r.get("text", "")))
    with lock:
        alerts = load_alerts()
        have = {a["key"]: a for a in alerts if a.get("kind") == "tunnel-log"}
        for g in found:
            key = "tl:" + g["start"]
            n = len(g["drops"])
            mins = max(1, round(g["down_seconds"] / 60))
            msg = (f"Tunnel dropped {n} time{'s' if n > 1 else ''}, down about {mins} min in total"
                   if g["end"] else "Tunnel down (from cloudflared log)")
            rec = {"key": key, "kind": "tunnel-log", "level": "crit" if not g["end"] else "warn", "msg": msg,
                   "start": g["start"], "end": g["end"], "drops": [{"start": s, "end": e} for s, e in g["drops"]]}
            if key in have:
                have[key].update(rec)
            else:
                alerts.append(rec)
        save_alerts(alerts)


def sample_once():
    prev = state["sample"]
    s = {"at": now_iso(), "tunnel": tunnel(), "ollama": ollama()}
    try:
        s["runner"] = runner({"action": "status"}, timeout=30)
    except RunnerError as e:
        s["runner"] = {"ok": False, "error": str(e)}
    apply(evaluate(s, prev), restarts(s, prev))
    with lock:
        state["sample"], state["at"] = s, time.time()
    if time.time() - state["tunnel_log_at"] > 600:
        state["tunnel_log_at"] = time.time()
        scan_tunnel_log()
    return s


def monitor():
    while True:
        try:
            sample_once()
        except Exception as e:
            print(f"monitor failed: {e!r}", flush=True)
        time.sleep(SAMPLE_SECONDS)


def panel(fresh=False) -> dict:
    if fresh or not state["sample"] or time.time() - state["at"] > 90:
        sample_once()
    alerts = load_alerts()
    alerts.sort(key=lambda a: a.get("start") or "", reverse=True)
    active = [a for a in alerts if not a.get("end")]
    recent = [a for a in alerts if a.get("end")][:30]
    return {"sample": state["sample"], "active": active, "recent": recent,
            "allow": {"logs": LOGS, "restart": RESTART, "deploy": DEPLOY}}
