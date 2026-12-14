"""STATUS.md parsing and editing. Pure functions, no I/O, so they can be unit tested.

Open loops are the top-level bullets under an "open" heading (Open items, Need from CG, Blocked...).
A loop can carry a due date and a link to the Claude chat it came from, written inline:

    - [ ] Write the case study (due 2026-12-20) [chat](https://claude.ai/chat/...)

Done loops become `- [x] ...` and drop off the board; the line stays in the file as a record.
"""

import hashlib
import re
from datetime import date
from urllib.parse import urlparse

STATE_HEADS = ("current goal", "goal", "summary", "state", "current state", "status", "now", "where it stands")
OPEN_HEADS = ("need from cg", "open items", "open loops", "open questions", "open", "blocked", "blockers",
              "todo", "to do", "waiting on", "questions")
NEXT_HEADS = ("next up", "next", "next steps")
NONE_RE = re.compile(r"^(none|nothing|n/?a|-)\.?$", re.I)
HEAD_RE = re.compile(r"^(#{1,6})\s+(.*)$")
BULLET_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(?:\[( |x|X)\]\s+)?(.*)$")
LINK_RE = re.compile(r"\s*\[([^\]]*)\]\((https?://[^)\s]+)\)")
DUE_RE = re.compile(r"\s*\((?:due|by)\s+(\d{4}-\d{2}-\d{2})\)", re.I)
MAX_ITEM = 300


def clean(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[*`]{1,3}", "", text)
    text = re.sub(r"(?<!\w)_{1,2}(?=\S)|(?<=\S)_{1,2}(?!\w)", "", text)
    return re.sub(r"\s+", " ", text).strip()


def clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def heading_key(raw: str) -> str:
    return clean(raw).lower().rstrip(":")


def head_matches(key: str, heads) -> bool:
    return any(key == h or key.startswith(h + " ") or key.startswith(h + " (") for h in heads)


def safe_chat_link(url) -> str:
    """The URL if it is an https link on claude.ai, else ''."""
    if not isinstance(url, str):
        return ""
    url = url.strip()
    if not url or len(url) > 500 or any(c in url for c in " \t\r\n<>\"'`()[]\\"):
        return ""
    try:
        u = urlparse(url)
    except ValueError:
        return ""
    if u.scheme != "https" or u.hostname != "claude.ai" or u.port is not None or u.username or u.password:
        return ""
    if u.netloc.lower() != "claude.ai":
        return ""
    return url


def valid_due(d) -> str:
    if not d:
        return ""
    try:
        return date.fromisoformat(str(d)).isoformat()
    except ValueError:
        return ""


def one_line(text) -> str:
    return clip(re.sub(r"\s+", " ", str(text or "")).strip(), MAX_ITEM)


# ---------- reading ----------

def parse_status(md: str) -> dict:
    title, meta, sections, order, cur = "", {}, {}, [], None
    for raw in md.splitlines():
        line = raw.rstrip()
        h = HEAD_RE.match(line)
        if h:
            if len(h.group(1)) == 1 and not title:
                title = clean(h.group(2))
                continue
            cur = heading_key(h.group(2))
            sections.setdefault(cur, [])
            order.append(cur)
            continue
        if cur is None:
            m = re.match(r"^\s*(line|folder|where|state|status|summary)\s*:\s*(.+)$", line, re.I)
            if m:
                meta[m.group(1).lower()] = clean(m.group(2))
                continue
            sections.setdefault("_intro", []).append(line)
        else:
            sections[cur].append(line)

    def find(heads):
        return [k for k in order if head_matches(k, heads)]

    def bullets(key):
        items, last = [], None
        for line in sections.get(key, []):
            m = BULLET_RE.match(line)
            if m and len(m.group(1)) < 2:
                if m.group(2) in ("x", "X"):
                    last = None
                    continue
                items.append(m.group(3))
                last = len(items) - 1
            elif last is not None and line.strip() and (line.startswith("  ") or line.startswith("\t")):
                if not re.match(r"^\s*(?:[-*+]|\d+[.)])\s", line):
                    items[last] += " " + line.strip()
            elif not line.strip():
                continue
            else:
                last = None
        out = []
        for i in items:
            c = clean(i)
            if c and not NONE_RE.match(c):
                out.append(clip(c, 220))
        return out

    def first_para(key):
        para = []
        for line in sections.get(key, []):
            s = line.strip()
            if not s:
                if para:
                    break
                continue
            if s.startswith("|") or s.startswith("```"):
                break
            b = re.match(r"^(?:[-*+]|\d+[.)])\s+(.*)$", s)
            if b:
                if para:
                    break
                return clean(re.sub(r"^\[[ xX]\]\s+", "", b.group(1)))
            para.append(s)
        return clean(" ".join(para))

    state = meta.get("state") or meta.get("summary") or meta.get("status") or ""
    if not state:
        for k in find(STATE_HEADS) + find(("in progress",)) + ["_intro"]:
            state = first_para(k)
            if state and not NONE_RE.match(state):
                break
            state = ""
    if state:
        lead = ""
        for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", state):
            lead = (lead + " " + sentence).strip()
            if len(lead) >= 40:
                break
        state = clip(lead, 200)

    next_items = [i for k in find(NEXT_HEADS) for i in bullets(k)]
    loops = [l for l in loop_entries(md) if not l["done"]]
    seen, uniq = set(), []
    for l in loops:
        if l["text"].lower() not in seen:
            seen.add(l["text"].lower())
            uniq.append(l)
    return {"title": title, "meta": meta, "state": state,
            "open": [l["text"] for l in uniq][:12], "loops": uniq[:20], "next": next_items[:6],
            "done": sum(1 for l in loop_entries(md) if l["done"])}


def split_item(raw: str) -> dict:
    """Pull the chat link and due date out of a bullet's raw text."""
    link = ""
    for m in LINK_RE.finditer(raw):
        ok = safe_chat_link(m.group(2))
        if ok:
            link = ok
            raw = raw.replace(m.group(0), "", 1)
            break
    due = ""
    m = DUE_RE.search(raw)
    if m and valid_due(m.group(1)):
        due = m.group(1)
        raw = raw.replace(m.group(0), "", 1)
    return {"text": clip(clean(raw), 220), "link": link, "due": due}


def loop_entries(md: str) -> list:
    """Top-level bullets under open-loop headings, with their line spans in md.splitlines()."""
    lines = md.splitlines()
    out, sec, sec_key, cur = [], None, "", None
    counts: dict = {}

    def close():
        nonlocal cur
        if cur:
            out.append(cur)
        cur = None

    for i, line in enumerate(lines):
        h = HEAD_RE.match(line)
        if h:
            close()
            key = heading_key(h.group(2))
            sec = key if len(h.group(1)) > 1 and head_matches(key, OPEN_HEADS) else None
            sec_key = key
            continue
        if sec is None:
            continue
        m = BULLET_RE.match(line)
        if m and len(m.group(1)) < 2:
            close()
            body = m.group(3)
            if NONE_RE.match(clean(body)):
                continue
            cur = {"start": i, "end": i + 1, "raw": body, "done": m.group(2) in ("x", "X"),
                   "section": sec_key}
        elif cur and line.strip() and (line.startswith("  ") or line.startswith("\t")) \
                and not re.match(r"^\s*(?:[-*+]|\d+[.)])\s", line):
            cur["raw"] += " " + line.strip()
            cur["end"] = i + 1
        elif cur and line.strip():
            close()
    close()
    for e in out:
        e.update(split_item(e["raw"]))
        base = hashlib.sha1((e["section"] + "\n" + re.sub(r"\s+", " ", e["raw"]).strip()).encode()).hexdigest()[:10]
        n = counts.get(base, 0)
        counts[base] = n + 1
        e["key"] = base if n == 0 else f"{base}-{n}"
    return out


# ---------- writing ----------

class LoopError(ValueError):
    pass


def render_item(text: str, link: str = "", due: str = "", done=None) -> str:
    text = one_line(text)
    if not text:
        raise LoopError("a loop needs some text")
    # Keep the chat link and due date parseable: no stray link syntax in the text itself.
    text = text.replace("](", "] (")
    box = "[x] " if done else ("[ ] " if done is False else "")
    out = f"- {box}{text}"
    if due:
        out += f" (due {due})"
    if link:
        out += f" [chat]({link})"
    return out


def _trailing_footer(lines: list) -> int:
    """Index where appended sections should go: before a final _italic_ footer line, else the end."""
    j = len(lines)
    while j > 0 and not lines[j - 1].strip():
        j -= 1
    if j > 0 and re.match(r"^_.*_$", lines[j - 1].strip()):
        k = j - 1
        while k > 0 and not lines[k - 1].strip():
            k -= 1
        return k
    return j


def _section_span(lines: list, heads) -> tuple:
    """(heading index, end index) of the first level-2+ heading matching heads, or (None, None)."""
    for i, line in enumerate(lines):
        h = HEAD_RE.match(line)
        if h and len(h.group(1)) > 1 and head_matches(heading_key(h.group(2)), heads):
            end = len(lines)
            for j in range(i + 1, len(lines)):
                hj = HEAD_RE.match(lines[j])
                if hj and len(hj.group(1)) <= len(h.group(1)):
                    end = j
                    break
            return i, end
    return None, None


def _insert_bullet(lines: list, heads, new_head: str, bullet: str, after_heads=()) -> list:
    i, end = _section_span(lines, heads)
    if i is None:
        # New section: after the first matching after_heads section, else before the footer.
        a, a_end = _section_span(lines, after_heads) if after_heads else (None, None)
        at = min(a_end, _trailing_footer(lines)) if a is not None else _trailing_footer(lines)
        while at > 0 and not lines[at - 1].strip():
            at -= 1
        block = ["", f"## {new_head}", bullet]
        rest = lines[at:]
        if rest and rest[0].strip():
            block.append("")
        return lines[:at] + block + rest
    # Drop a "- None." placeholder, then append after the section's last bullet line.
    body = list(range(i + 1, end))
    for j in body:
        m = BULLET_RE.match(lines[j])
        if m and len(m.group(1)) < 2 and NONE_RE.match(clean(m.group(3))):
            lines = lines[:j] + lines[j + 1:]
            end -= 1
            break
    last, bullets_seen = i, False
    for j in range(i + 1, end):
        line = lines[j]
        if not line.strip():
            continue
        if re.match(r"^_.*_$", line.strip()):
            break  # a closing _italic_ footer is not part of the section
        is_bullet = bool(BULLET_RE.match(line))
        if bullets_seen and not is_bullet and not line[:1].isspace():
            break
        bullets_seen = bullets_seen or is_bullet
        last = j
    if last == i:
        return lines[:i + 1] + [bullet] + lines[i + 1:]
    return lines[:last + 1] + [bullet] + lines[last + 1:]


def _join(lines: list, original: str) -> str:
    out = "\n".join(lines).rstrip() + "\n"
    return out


def add_loop(md: str, text: str, link: str = "", due: str = "") -> str:
    lines = md.splitlines()
    bullet = render_item(text, link, due)
    entries = loop_entries(md)
    if entries:
        # Add to the section that already holds loops (the first one).
        sec = entries[0]["section"]
        last = max(e["end"] for e in entries if e["section"] == sec)
        return _join(lines[:last] + [bullet] + lines[last:], md)
    return _join(_insert_bullet(lines, OPEN_HEADS, "Open items", bullet, after_heads=STATE_HEADS), md)


def _find(md: str, key: str) -> dict:
    for e in loop_entries(md):
        if e["key"] == key:
            return e
    raise KeyError(key)


def edit_loop(md: str, key: str, text=None, link=None, due=None, done=None) -> str:
    e = _find(md, key)
    lines = md.splitlines()
    new = render_item(e["text"] if text is None else text,
                      e["link"] if link is None else link,
                      e["due"] if due is None else due,
                      e["done"] if done is None else done)
    if done is None and not e["done"] and not re.match(r"^\s*[-*+]\s+\[ \]", lines[e["start"]]):
        new = new.replace("- [ ] ", "- ", 1)
    return _join(lines[:e["start"]] + [new] + lines[e["end"]:], md)


def delete_loop(md: str, key: str) -> str:
    e = _find(md, key)
    lines = md.splitlines()
    lines = lines[:e["start"]] + lines[e["end"]:]
    i, end = _section_span(lines, (e["section"],))
    if i is not None and not any(BULLET_RE.match(l) for l in lines[i + 1:end]):
        lines = lines[:i + 1] + ["- None."] + lines[i + 1:]
    return _join(lines, md)


def add_note(md: str, text: str, link: str = "", today: str = "") -> str:
    text = one_line(text)
    if not text:
        raise LoopError("a note needs some text")
    bullet = f"- {today or date.today().isoformat()}: " + text.replace("](", "] (")
    if link:
        bullet += f" [chat]({link})"
    lines = md.splitlines()
    return _join(_insert_bullet(lines, ("notes",), "Notes", bullet), md)


def skeleton(pid: str, name: str, line: str = "", where: str = "") -> str:
    out = [f"# {name or pid}", ""]
    if line:
        out.append(f"Line: {line}")
    if where:
        out.append(where)
    out += ["", "## Current goal", "Not written yet.", "", "## Open items", "- None.", ""]
    return "\n".join(out)
