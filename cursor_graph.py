#!/usr/bin/env python3
"""Live graph of the agents running in herdr and the subagents each Cursor session spawned."""
from __future__ import annotations

import curses
import glob
import json
import locale
import os
import re
import subprocess
import sys
import textwrap
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

HERDR = os.environ.get("HERDR_BIN_PATH", "herdr")
PROJECTS = os.path.expanduser(os.environ.get("CURSOR_PROJECTS_DIR", "~/.cursor/projects"))

# Cursor transcripts carry no timestamps or tool results, so subagent liveness is
# inferred from how recently the transcript file was written.
ACTIVE_SECS = 20
STALL_SECS = 600
REFRESH_SECS = 2.0

CARD_W, CARD_H, GAP_X, GAP_Y = 38, 4, 5, 1

STATUS = {
    # status: (glyph, label, color pair)
    "blocked": ("!", "needs you", 3),
    "review": ("✓", "ready for review", 2),
    "working": ("●", "working", 1),
    "running": ("●", "running", 1),
    "done": ("✓", "done", 5),
    "idle": ("○", "idle", 5),
    "stopped": ("■", "stopped", 4),
    "unknown": ("?", "unknown", 5),
}
HERDR_STATUS = {"working": "working", "blocked": "blocked", "done": "review", "idle": "idle"}


@dataclass
class Transcript:
    path: str
    mtime: float
    born: float
    first_prompt: str = ""
    last_prompt: str = ""
    last_text: str = ""
    ended_with_text: bool = False
    tools: List[Tuple[str, str]] = field(default_factory=list)
    spawns: List[dict] = field(default_factory=list)


@dataclass
class Node:
    key: str
    title: str
    status: str
    kind: str
    agent: str = ""
    agent_type: str = ""
    target: str = ""
    cwd: str = ""
    transcript: Optional[Transcript] = None
    children: List["Node"] = field(default_factory=list)
    parent: Optional["Node"] = None
    x: int = 0
    y: int = 0


def clean_prompt(text: str) -> str:
    text = re.sub(r"<(timestamp|system_reminder|attached_files)>.*?</\1>", "", text, flags=re.S)
    m = re.search(r"<user_query>(.*?)</user_query>", text, re.S)
    return (m.group(1) if m else text).strip()


def first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def summarize_tool(name: str, inp: dict) -> str:
    if name == "CallDynamicTool":
        name = inp.get("toolName") or name
        inp = inp.get("arguments") or {}
    for k in ("description", "command", "path", "pattern", "glob_pattern", "url", "search_term", "prompt"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return "%s: %s" % (name, first_line(v))
    return name


def spawn_args(name: str, inp: dict) -> Optional[dict]:
    if name == "Task":
        return inp
    if name == "CallDynamicTool" and inp.get("toolName") == "Task":
        return inp.get("arguments") or {}
    return None


_parsed: Dict[str, Tuple[Tuple[float, int], Transcript]] = {}


def parse_transcript(path: str) -> Transcript:
    st = os.stat(path)
    sig = (st.st_mtime, st.st_size)
    hit = _parsed.get(path)
    if hit and hit[0] == sig:
        return hit[1]
    t = Transcript(path=path, mtime=st.st_mtime, born=getattr(st, "st_birthtime", st.st_ctime))
    with open(path, errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            role = rec.get("role")
            content = (rec.get("message") or {}).get("content") or []
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            has_tool = False
            for c in content:
                if c.get("type") == "text":
                    text = c.get("text") or ""
                    if role == "user":
                        prompt = clean_prompt(text)
                        if prompt:
                            t.first_prompt = t.first_prompt or prompt
                            t.last_prompt = prompt
                    elif role == "assistant" and text.strip():
                        t.last_text = text.strip()
                elif c.get("type") == "tool_use":
                    has_tool = True
                    name, inp = c.get("name") or "", c.get("input") or {}
                    t.tools.append((name, summarize_tool(name, inp)))
                    spawn = spawn_args(name, inp)
                    if spawn is not None:
                        t.spawns.append(spawn)
            if role:
                t.ended_with_text = role == "assistant" and not has_tool
    _parsed[path] = (sig, t)
    return t


_transcript_paths: Dict[str, str] = {}


def find_transcript(session_id: str) -> Optional[str]:
    cached = _transcript_paths.get(session_id)
    if cached and os.path.exists(cached):
        return cached
    hits = glob.glob(os.path.join(PROJECTS, "*", "agent-transcripts", session_id, session_id + ".jsonl"))
    hits += glob.glob(os.path.join(PROJECTS, "*", "agent-transcripts", session_id + ".jsonl"))
    if not hits:
        return None
    _transcript_paths[session_id] = max(hits, key=os.path.getmtime)
    return _transcript_paths[session_id]


def subagent_files(path: str) -> List[str]:
    base, stem = os.path.dirname(path), os.path.splitext(os.path.basename(path))[0]
    dirs = [os.path.join(base, stem, "subagents")]
    if os.path.basename(base) == stem:
        dirs.insert(0, os.path.join(base, "subagents"))
    files = []
    for d in dirs:
        files += glob.glob(os.path.join(d, "*.jsonl"))
    return files


def subagent_status(t: Transcript, now: float, parent_working: bool) -> str:
    age = now - t.mtime
    if t.ended_with_text and age > 3:
        return "done"
    if age < ACTIVE_SECS or (parent_working and age < STALL_SECS):
        return "running"
    return "stopped"


def normalize(text: str) -> str:
    return " ".join(text.split())


def match_spawn(spawns: List[dict], prompt: str, used: set) -> Optional[dict]:
    prompt = normalize(prompt)
    for i, spawn in enumerate(spawns):
        want = normalize(spawn.get("prompt") or "")[:160]
        if i not in used and want and want in prompt:
            used.add(i)
            return spawn
    return None


def attach_subagents(node: Node, now: float) -> None:
    t = node.transcript
    if t is None:
        return
    used: set = set()
    working = node.status in ("working", "running")
    for path in sorted(subagent_files(t.path), key=lambda p: parse_transcript(p).born):
        ct = parse_transcript(path)
        spawn = match_spawn(t.spawns, ct.first_prompt, used) or {}
        child = Node(
            key=path,
            title=spawn.get("description") or first_line(ct.first_prompt) or os.path.basename(path)[:8],
            status=subagent_status(ct, now, working),
            kind="subagent",
            agent=node.agent,
            agent_type=spawn.get("subagent_type") or "",
            target=node.target,
            transcript=ct,
            parent=node,
        )
        node.children.append(child)
        attach_subagents(child, now)


def herdr_json(*args: str) -> dict:
    out = subprocess.run([HERDR, *args], capture_output=True, text=True, timeout=5)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "herdr %s failed" % " ".join(args))
    return json.loads(out.stdout)


def load_roots() -> List[Node]:
    now = time.time()
    roots = []
    for a in herdr_json("agent", "list")["result"]["agents"]:
        session = a.get("agent_session") or {}
        agent = a.get("agent") or session.get("agent") or "agent"
        t = None
        if agent == "cursor" and session.get("value"):
            path = find_transcript(session["value"])
            t = parse_transcript(path) if path else None
        title = a.get("name") or (first_line(t.last_prompt) if t else "") or a.get("terminal_title") or agent
        node = Node(
            key=a.get("terminal_id") or a.get("pane_id") or title,
            title=title,
            status=HERDR_STATUS.get(a.get("agent_status") or "", "unknown"),
            kind="root",
            agent=agent,
            target=a.get("terminal_id") or a.get("pane_id") or "",
            cwd=a.get("foreground_cwd") or a.get("cwd") or "",
            transcript=t,
        )
        attach_subagents(node, now)
        roots.append(node)
    return roots


def walk(nodes: List[Node]):
    for n in nodes:
        yield n
        yield from walk(n.children)


def depth(n: Node) -> int:
    d = 0
    while n.parent:
        n, d = n.parent, d + 1
    return d


def filter_active(nodes: List[Node]) -> List[Node]:
    """Keep what is live or needs attention; drop finished subagents and idle roots without live work."""
    kept = []
    for n in nodes:
        n.children = filter_active(n.children)
        if n.children or n.status in ("blocked", "review", "working", "running", "stopped"):
            kept.append(n)
    return kept


def layout(roots: List[Node]) -> None:
    row = [0]

    def place(n: Node, d: int) -> None:
        n.x = d * (CARD_W + GAP_X)
        if not n.children:
            n.y = row[0] * (CARD_H + GAP_Y)
            row[0] += 1
            return
        for c in n.children:
            place(c, d + 1)
        n.y = n.children[0].y

    for r in roots:
        place(r, 0)


def age(ts: float) -> str:
    s = max(0, int(time.time() - ts))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= size:
            return "%d%s" % (s // size, unit)
    return "%ds" % s


def card_lines(n: Node) -> Tuple[str, str]:
    glyph, label, _ = STATUS[n.status]
    title = "%s %s" % (glyph, n.title)
    bits = [label]
    if n.kind == "root":
        bits.append(n.agent)
        if n.cwd:
            bits.append(os.path.basename(n.cwd.rstrip("/")) or n.cwd)
        if n.children:
            bits.append("%d sub" % len(n.children))
    else:
        if n.agent_type:
            bits.append(n.agent_type)
        if n.transcript:
            bits.append(age(n.transcript.mtime))
            if n.status == "running" and n.transcript.tools:
                bits.append(n.transcript.tools[-1][1])
    return title, " · ".join(bits)


def snapshot() -> None:
    roots = load_roots()
    for n in walk(roots):
        title, info = card_lines(n)
        print("%s%s  [%s]" % ("    " * depth(n), title, info))
    if not roots:
        print("No agents are running in herdr.")


class App:
    def __init__(self, scr) -> None:
        self.scr = scr
        self.roots: List[Node] = []
        self.order: List[Node] = []
        self.sel_key: Optional[str] = None
        self.active_only = False
        self.error = ""
        self.ox = self.oy = 0
        self.loaded_at = 0.0

    def refresh(self) -> None:
        try:
            roots = load_roots()
            self.error = ""
        except Exception as e:  # herdr unreachable or bad output: keep the last good view
            self.error = str(e)
            return
        if self.active_only:
            roots = filter_active(roots)
        layout(roots)
        self.roots, self.order = roots, list(walk(roots))
        if not any(n.key == self.sel_key for n in self.order):
            attention = [n for n in self.order if n.status in ("blocked", "review")]
            self.sel_key = (attention or self.order or [Node("", "", "unknown", "")])[0].key
        self.loaded_at = time.time()

    @property
    def sel(self) -> Optional[Node]:
        return next((n for n in self.order if n.key == self.sel_key), None)

    def put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return
        if x < 0:
            text, x = text[-x:], 0
        text = text[: max(0, w - x - (1 if y == h - 1 else 0))]
        if text:
            try:
                self.scr.addstr(y, x, text, attr)
            except curses.error:
                pass

    def scroll_to(self, n: Node, top: int, h: int, w: int) -> None:
        if n.y - self.oy < 0:
            self.oy = n.y
        elif n.y - self.oy + CARD_H > h - top - 1:
            self.oy = n.y + CARD_H - (h - top - 1)
        if n.x - self.ox < 0:
            self.ox = n.x
        elif n.x - self.ox + CARD_W > w:
            self.ox = n.x + CARD_W - w

    def draw(self) -> None:
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        counts = {s: sum(1 for n in self.order if n.status == s) for s in STATUS}
        live = counts["working"] + counts["running"]
        header = " Cursor agent graph   ● %d working   ! %d need you   ✓ %d ready for review " % (
            live, counts["blocked"], counts["review"])
        self.put(0, 0, header.ljust(w), curses.A_REVERSE | curses.A_BOLD)
        keys = " ↑↓ move  ←→ parent/child  ⏎ details  g go to pane  f %s  q quit " % (
            "show all" if self.active_only else "active only")
        self.put(h - 1, 0, keys.ljust(w), curses.A_REVERSE)
        if self.error:
            self.put(2, 2, "herdr error: " + self.error, curses.color_pair(4))
        if not self.order:
            self.put(3, 2, "No agents to show." if self.active_only else "No agents are running in herdr.")
            scr.refresh()
            return
        top = 2
        sel = self.sel
        if sel:
            self.scroll_to(sel, top, h, w)
        for n in self.order:
            for c in n.children:
                self.draw_edge(n, c, top)
        for n in self.order:
            self.draw_card(n, top, n is sel)
        scr.refresh()

    def draw_edge(self, p: Node, c: Node, top: int) -> None:
        dim = curses.color_pair(5)
        py, cy = p.y + 1 + top - self.oy, c.y + 1 + top - self.oy
        x0, mx = p.x + CARD_W - self.ox, p.x + CARD_W + GAP_X // 2 - self.ox
        first, last = p.children[0] is c, p.children[-1] is c
        if first:
            self.put(py, x0, "─" * (mx - x0), dim)
        else:
            prev = p.children[p.children.index(c) - 1]
            for y in range(prev.y + 2 + top - self.oy, cy):
                self.put(y, mx, "│", dim)
        if first and last:
            joint = "─"
        elif first:
            joint = "┬"
        elif last:
            joint = "└"
        else:
            joint = "├"
        self.put(cy, mx, joint + "─" * (c.x - self.ox - mx - 2) + "▶", dim)

    def draw_card(self, n: Node, top: int, selected: bool) -> None:
        y, x = n.y + top - self.oy, n.x - self.ox
        color = curses.color_pair(STATUS[n.status][2])
        border = color | (curses.A_BOLD if selected else 0)
        inner = CARD_W - 2
        title, info = card_lines(n)
        self.put(y, x, "┏" + "━" * inner + "┓" if selected else "┌" + "─" * inner + "┐", border)
        side = "┃" if selected else "│"
        for i, (text, attr) in enumerate(((title, color | curses.A_BOLD), (info, curses.A_DIM))):
            self.put(y + 1 + i, x, side, border)
            self.put(y + 1 + i, x + 1, " " + text[: inner - 2].ljust(inner - 1), attr)
            self.put(y + 1 + i, x + CARD_W - 1, side, border)
        self.put(y + 3, x, "┗" + "━" * inner + "┛" if selected else "└" + "─" * inner + "┘", border)

    def move(self, key: int) -> None:
        sel = self.sel
        if not sel:
            return
        i = self.order.index(sel)
        if key in (curses.KEY_DOWN, ord("j")):
            sel = self.order[min(i + 1, len(self.order) - 1)]
        elif key in (curses.KEY_UP, ord("k")):
            sel = self.order[max(i - 1, 0)]
        elif key in (curses.KEY_LEFT, ord("h")) and sel.parent:
            sel = sel.parent
        elif key in (curses.KEY_RIGHT, ord("l")) and sel.children:
            sel = sel.children[0]
        self.sel_key = sel.key

    def details(self, n: Node) -> None:
        pos = 0
        while True:
            h, w = self.scr.getmaxyx()
            width = max(20, w - 4)
            lines = self.detail_lines(n, width)
            pos = max(0, min(pos, len(lines) - (h - 2)))
            self.scr.erase()
            self.put(0, 0, (" %s " % n.title).ljust(w), curses.A_REVERSE | curses.A_BOLD)
            for i, (text, attr) in enumerate(lines[pos: pos + h - 2]):
                self.put(1 + i, 2, text, attr)
            self.put(h - 1, 0, " ↑↓ scroll  g go to pane  esc back ".ljust(w), curses.A_REVERSE)
            self.scr.refresh()
            key = self.scr.getch()
            if key in (27, ord("q"), curses.KEY_LEFT, ord("h"), 10, 13):
                return
            if key == ord("g"):
                self.go(n)
            elif key in (curses.KEY_DOWN, ord("j")):
                pos += 1
            elif key in (curses.KEY_UP, ord("k")):
                pos -= 1
            elif key in (curses.KEY_NPAGE, ord(" ")):
                pos += h - 3
            elif key == curses.KEY_PPAGE:
                pos -= h - 3

    def detail_lines(self, n: Node, width: int) -> List[Tuple[str, int]]:
        bold, dim = curses.A_BOLD, curses.A_DIM
        out: List[Tuple[str, int]] = []

        def para(text: str, attr: int = 0, limit: int = 0) -> None:
            wrapped = []
            for raw in text.splitlines() or [""]:
                wrapped += textwrap.wrap(raw, width) or [""]
            if limit and len(wrapped) > limit:
                wrapped = wrapped[:limit] + ["… (%d more lines)" % (len(wrapped) - limit)]
            out.extend((line, attr) for line in wrapped)

        glyph, label, pair = STATUS[n.status]
        out.append(("%s %s" % (glyph, label), curses.color_pair(pair) | bold))
        meta = [n.agent] + ([n.agent_type] if n.agent_type else []) + ([n.cwd] if n.cwd else [])
        out.append((" · ".join(m for m in meta if m), dim))
        t = n.transcript
        if not t:
            out.append(("", 0))
            para("No transcript found for this agent. Subagent tracking needs the Cursor Agent CLI.", dim)
            return out
        out.append(("transcript: %s  (updated %s ago)" % (t.path, age(t.mtime)), dim))
        out.append(("", 0))
        if n.kind == "root":
            out.append(("Working on (latest request)", bold))
            para(t.last_prompt or "(none)", 0, 25)
            if t.first_prompt and t.first_prompt != t.last_prompt:
                out.append(("", 0))
                out.append(("Session started with", bold))
                para(t.first_prompt, dim, 8)
        else:
            out.append(("Context it was given (prompt from %s)" % (n.parent.title if n.parent else "parent"), bold))
            para(t.first_prompt or "(none)", 0, 40)
        if n.children:
            out.append(("", 0))
            out.append(("Subagents (%d)" % len(n.children), bold))
            for c in n.children:
                g, lbl, p = STATUS[c.status]
                out.append(("  %s %s  [%s]" % (g, c.title, lbl), curses.color_pair(p)))
        out.append(("", 0))
        out.append(("Recent tool calls (%d total)" % len(t.tools), bold))
        for _, summary in t.tools[-12:] or [("", "(none)")]:
            para("  " + summary, dim, 2)
        out.append(("", 0))
        out.append(("Latest message", bold))
        para(t.last_text or "(none)", 0, 60)
        return out

    def go(self, n: Node) -> None:
        if n.target:
            subprocess.run([HERDR, "agent", "focus", n.target], capture_output=True, timeout=5)
            raise SystemExit(0)

    def run(self) -> None:
        curses.curs_set(0)
        curses.use_default_colors()
        for pair, color in ((1, curses.COLOR_CYAN), (2, curses.COLOR_GREEN), (3, curses.COLOR_YELLOW),
                            (4, curses.COLOR_RED), (5, -1)):
            curses.init_pair(pair, color, -1)
        self.scr.timeout(250)
        self.refresh()
        while True:
            if time.time() - self.loaded_at > REFRESH_SECS:
                self.refresh()
            self.draw()
            key = self.scr.getch()
            if key in (ord("q"), 27):
                return
            if key == ord("f"):
                self.active_only = not self.active_only
                self.loaded_at = 0
            elif key == ord("r"):
                self.loaded_at = 0
            elif key in (10, 13, curses.KEY_ENTER) and self.sel:
                self.details(self.sel)
            elif key == ord("g") and self.sel:
                self.go(self.sel)
            elif key != -1:
                self.move(key)


def main() -> None:
    if "--snapshot" in sys.argv:
        snapshot()
        return
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    curses.wrapper(lambda scr: App(scr).run())


if __name__ == "__main__":
    main()
