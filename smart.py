"""Local-model features and rankings: quick capture routing, ask the board, daily plan.

The model is LiteLLM `local-fast` (llama3.2:3b). It only ever suggests: capture asks the user to
confirm the project before saving, and the daily plan is a plain scoring rule, not the model.
"""

import json
import re
from datetime import date, datetime

import status_md as smd

STOP = set("""a an and are as at be but by for from has have i if in into is it its me my of on or our so that the
their them then there this to up was we what when where which who will with you your need needs should do does
done get got make add todo task note about""".split())
PRIO_SCORE = {1: 4, 2: 2, 3: 1}
STATUS_SCORE = {"Active": 3, "Warm": 2, "Parked": 0.5}
URGENT_SECTIONS = ("need from cg", "blocked", "blockers", "waiting on")


def words(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9+.-]*", (text or "").lower()) if w not in STOP and len(w) > 1}


def keyword_rank(text: str, projects: list) -> list:
    """Projects ordered by word overlap with the text (name and id count most)."""
    q = words(text)
    scored = []
    for p in projects:
        name = words(p["name"]) | words(p["id"].replace("-", " ")) | {p["id"]}
        body = words(" ".join([p.get("state", ""), p.get("summary", ""), p.get("folder", ""), p.get("chats", "")]
                              + [l["text"] for l in p.get("loops", [])]))
        s = 3 * len(q & name) + len(q & body) + (0.5 if p["status"] == "Active" else 0)
        scored.append((s, p["id"]))
    scored.sort(key=lambda x: -x[0])
    return [pid for s, pid in scored]


def guess_kind(text: str) -> str:
    t = text.strip().lower()
    if re.match(r"^(note|fyi|idea|thought|learned|remember)\b[:\s]", t):
        return "note"
    return "task"


def suggest(text: str, projects: list, llm) -> dict:
    text = smd.one_line(text)
    if not text:
        raise ValueError("type something to capture")
    ranked = keyword_rank(text, projects)
    ids = {p["id"] for p in projects}
    listing = "\n".join(f"{p['id']}: {p['name']} ({p['line']})" + (f". {smd.clip(p['state'], 90)}" if p.get("state") else "")
                        for p in projects)
    prompt = ("Pick the project this captured item belongs to. Projects (id: name (line). what it is):\n" + listing +
              "\n\nItem: " + json.dumps(text) +
              "\n\nAnswer with JSON only, like {\"project\": \"<id from the list>\"}.")
    out = {"text": text, "project": ranked[0] if ranked else "", "kind": guess_kind(text),
           "candidates": ranked[:5], "by": "keywords"}
    try:
        raw = llm(prompt, max_tokens=60, temperature=0, timeout=45)
        m = re.search(r"\{.*?\}", raw, re.S)
        got = json.loads(m.group(0)) if m else {}
        pid = str(got.get("project", "")).strip().lower()
        if pid in ids:
            out.update(project=pid, by="model")
            out["candidates"] = [pid] + [c for c in ranked[:5] if c != pid][:4]
    except Exception as e:
        out["model_error"] = str(e)[:120]
    return out


# ---------- daily plan ----------

def days_until(d: str, today: date):
    try:
        return (date.fromisoformat(d) - today).days
    except (TypeError, ValueError):
        return None


def plan(projects: list, today: date, n=5) -> list:
    rows = []
    for p in projects:
        for l in p.get("loops", []):
            s, why = STATUS_SCORE.get(p["status"], 1), [p["status"].lower()]
            if p.get("priority"):
                s += PRIO_SCORE[p["priority"]]
                why.append(f"P{p['priority']}")
            if p.get("pinned"):
                s += 2
                why.append("pinned")
            du = days_until(l.get("due"), today) if l.get("due") else None
            if du is not None:
                if du < 0:
                    s += 6
                    why.insert(0, f"{-du}d overdue")
                elif du == 0:
                    s += 5
                    why.insert(0, "due today")
                elif du <= 3:
                    s += 3
                    why.insert(0, "due in %dd" % du)
                elif du <= 7:
                    s += 1.5
                    why.insert(0, "due in %dd" % du)
            if any(l.get("section", "").startswith(h) for h in URGENT_SECTIONS):
                s += 1
                why.append("needs you")
            rows.append({"pid": p["id"], "project": p["name"], "key": l["key"], "text": l["text"], "due": l.get("due", ""),
                         "score": round(s, 2), "why": why})
    rows.sort(key=lambda r: (-r["score"], r["due"] or "9999", r["project"]))
    out, per = [], {}
    for r in rows:
        if per.get(r["pid"], 0) >= 2:
            continue
        per[r["pid"]] = per.get(r["pid"], 0) + 1
        out.append(r)
        if len(out) == n:
            break
    return out


# ---------- ask the board ----------

def board_context(projects: list, today: date) -> str:
    lines, stuck, overdue = [], [], []
    for p in projects:
        bits = [p["status"]]
        if p.get("priority"):
            bits.append(f"P{p['priority']}")
        if p.get("pinned"):
            bits.append("pinned")
        moved = "never" if p.get("days") is None else f"{p['days']} days ago"
        loops = "; ".join(l["text"] + (f" (due {l['due']})" if l.get("due") else "") for l in p.get("loops", [])) or "none"
        lines.append(f"- {p['name']} [{p['id']}, {p['line']}] {', '.join(bits)}; last moved {moved}. "
                     f"Now: {smd.clip(p.get('summary') or p.get('state') or 'not written', 160)}. Open loops: {loops}")
        if p["status"] in ("Active", "Warm") and p.get("loops") and (p.get("days") or 0) >= 7:
            stuck.append(f"{p['name']} ({len(p['loops'])} open, no commit in {p['days']} days)")
        for l in p.get("loops", []):
            du = days_until(l.get("due"), today) if l.get("due") else None
            if du is not None and du < 0:
                overdue.append(f"{l['text']} ({p['name']}, due {l['due']})")
    facts = [f"Today is {today.strftime('%A %Y-%m-%d')}."]
    facts.append("Likely stuck (Active or Warm, open loops, no commit for 7+ days): " + ("; ".join(stuck) or "none"))
    facts.append("Overdue loops: " + ("; ".join(overdue) or "none"))
    return "\n".join(facts) + "\n\nProjects:\n" + "\n".join(lines)


def ask(question: str, projects: list, llm, today: date) -> dict:
    q = smd.clip(re.sub(r"\s+", " ", question or "").strip(), 300)
    if not q:
        raise ValueError("ask a question")
    system = ("You answer questions about CG's project board. Use only the board data given. "
              "Be brief: at most 6 short bullet points, or 3 sentences. Name projects exactly as written. "
              "Do not invent projects, dates or tasks. If the board does not say, say that.")
    ctx = board_context(projects, today)
    answer = llm(f"Board data:\n{ctx}\n\nQuestion: {q}", max_tokens=350, temperature=0.2, timeout=150, system=system)
    answer = re.sub(r"\n{3,}", "\n\n", answer).strip()
    return {"question": q, "answer": smd.clip(answer, 2500), "at": datetime.now().isoformat(timespec="seconds")}
