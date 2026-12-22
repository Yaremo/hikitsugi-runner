"""Editorial zero-dependency terminal UI for hikitsugi (引き継ぎ).

Reads live state from SQLite (WAL) and attempt log directories; invokes real
Engine.recover() and Engine.cancel() actions. Python 3.11+ stdlib only.
"""
from __future__ import annotations

import curses
import json
import os
import select
import shutil
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .engine import Engine

TABS = ("overview", "attempts", "logs")
TAB_LABELS = {
    "overview": "1 Overview",
    "attempts": "2 Handoff",
    "logs":     "3 Logs",
}

STATE_META: dict[str, tuple[str, str, str]] = {
    # state: (glyph, short_label, style)
    "needs_human":    ("▲", "human",     "err"),
    "blocked_budget": ("◆", "budget",    "budget"),
    "running":        ("▶", "running",   "run"),
    "verifying":      ("◎", "verifying", "accent"),
    "queued":         ("○", "queued",    "muted"),
    "accepted":       ("●", "accepted",  "ok"),
    "cancelled":      ("×", "cancelled", "dim"),
}

ATTEMPT_META: dict[str, tuple[str, str]] = {
    "accepted":     ("●", "ok"),
    "ok":           ("●", "ok"),
    "running":      ("▶", "run"),
    "rejected":     ("▲", "err"),
    "error":        ("▲", "err"),
    "timeout":      ("▲", "warn"),
    "stalled":      ("▲", "warn"),
    "rate_limited": ("◆", "budget"),
    "abandoned":    ("×", "dim"),
    "cancelled":    ("×", "dim"),
}

LOG_PRIORITY = (
    "accept.log",
    "stderr.log",
    "stdout.log",
    "last-message.md",
    "diff.patch",
    "acp.log",
    "acp.log.stderr",
)

# Semantic ANSI 24-bit foreground/surface palettes for Dark (Sumi) and Light (Washi).
# Kept restrained and editorial: high ink contrast, zero neon.
THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "normal":     "\x1b[38;2;231;229;224m",
        "bold":       "\x1b[1;38;2;242;240;235m",
        "dim":        "\x1b[38;2;110;116;126m",
        "muted":      "\x1b[38;2;140;146;156m",
        "rule":       "\x1b[38;2;56;63;74m",
        "brand":      "\x1b[1;38;2;122;162;199m",
        "accent":     "\x1b[38;2;122;162;199m",
        "header":     "\x1b[1;38;2;205;209;216m",
        "ok":         "\x1b[38;2;111;181;138m",
        "run":        "\x1b[38;2;216;166;87m",
        "warn":       "\x1b[38;2;216;166;87m",
        "err":        "\x1b[38;2;217;115;108m",
        "budget":     "\x1b[38;2;179;142;201m",
        "sel":        "\x1b[48;2;29;34;43;38;2;242;240;235m",
        "sel_bar":    "\x1b[48;2;29;34;43;38;2;122;162;199m",
        "sel_muted":  "\x1b[48;2;29;34;43;38;2;165;171;181m",
        "sel_ok":     "\x1b[1;48;2;29;34;43;38;2;111;181;138m",
        "sel_run":    "\x1b[1;48;2;29;34;43;38;2;216;166;87m",
        "sel_err":    "\x1b[1;48;2;29;34;43;38;2;217;115;108m",
        "sel_budget": "\x1b[1;48;2;29;34;43;38;2;179;142;201m",
        "sel_accent": "\x1b[1;48;2;29;34;43;38;2;122;162;199m",
        "toast":      "\x1b[1;38;2;216;166;87m",
    },
    "light": {
        "normal":     "\x1b[38;2;31;35;40m",
        "bold":       "\x1b[1;38;2;18;21;26m",
        "dim":        "\x1b[38;2;130;134;140m",
        "muted":      "\x1b[38;2;102;107;115m",
        "rule":       "\x1b[38;2;206;200;189m",
        "brand":      "\x1b[1;38;2;43;91;132m",
        "accent":     "\x1b[38;2;43;91;132m",
        "header":     "\x1b[1;38;2;48;53;60m",
        "ok":         "\x1b[38;2;37;111;72m",
        "run":        "\x1b[38;2;154;99;18m",
        "warn":       "\x1b[38;2;154;99;18m",
        "err":        "\x1b[38;2;180;59;50m",
        "budget":     "\x1b[38;2;111;66;140m",
        "sel":        "\x1b[48;2;234;230;220;38;2;18;21;26m",
        "sel_bar":    "\x1b[48;2;234;230;220;38;2;43;91;132m",
        "sel_muted":  "\x1b[48;2;234;230;220;38;2;90;95;103m",
        "sel_ok":     "\x1b[1;48;2;234;230;220;38;2;37;111;72m",
        "sel_run":    "\x1b[1;48;2;234;230;220;38;2;154;99;18m",
        "sel_err":    "\x1b[1;48;2;234;230;220;38;2;180;59;50m",
        "sel_budget": "\x1b[1;48;2;234;230;220;38;2;111;66;140m",
        "sel_accent": "\x1b[1;48;2;234;230;220;38;2;43;91;132m",
        "toast":      "\x1b[1;38;2;154;99;18m",
    },
}
ANSI_RESET = "\x1b[0m"


# ------------------------------------------------------------- theme detection

def _probe_osc11_light(timeout_s: float = 0.05) -> str | None:
    """Best-effort, strictly non-blocking OSC 11 background luminance probe.

    Only called on a real interactive TTY when no env hint is set. Always
    restores termios and returns None on any unsupported terminal or timeout.
    """
    try:
        import termios
        import tty
    except ImportError:
        return None
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    fd = sys.stdin.fileno()
    try:
        old = termios.tcgetattr(fd)
    except termios.error:
        return None
    try:
        tty.setraw(fd)
        os.write(sys.stdout.fileno(), b"\x1b]11;?\x07")
        buf = b""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            r, _, _ = select.select([fd], [], [], max(0.0, deadline - time.monotonic()))
            if not r:
                break
            chunk = os.read(fd, 64)
            if not chunk:
                break
            buf += chunk
            if b"\x07" in buf or b"\x1b\\" in buf:
                break
    except OSError:
        return None
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except termios.error:
            pass

    text = buf.decode("ascii", errors="ignore")
    idx = text.find("rgb:")
    if idx == -1:
        return None
    parts = text[idx + 4 :].split("\x07")[0].split("\x1b")[0].split("/")
    if len(parts) != 3:
        return None
    try:
        r_v, g_v, b_v = (int(p[:2], 16) for p in parts)
    except ValueError:
        return None
    lum = 0.2126 * r_v + 0.7152 * g_v + 0.0722 * b_v
    return "light" if lum >= 140 else "dark"


def resolve_theme(requested: str = "auto", *, env: dict[str, str] | None = None,
                  is_tty: bool = False, probe_tty: bool = False) -> str:
    """Resolve 'auto' | 'dark' | 'light' to 'dark' or 'light' deterministically."""
    req = (requested or "auto").strip().lower()
    if req in ("dark", "light"):
        return req
    e = os.environ if env is None else env
    env_theme = (e.get("HIKITSUGI_THEME") or "").strip().lower()
    if env_theme in ("dark", "light"):
        return env_theme
    colorfgbg = (e.get("COLORFGBG") or "").strip()
    if colorfgbg:
        parts = [p for p in colorfgbg.split(";") if p.isdigit()]
        if parts:
            bg = int(parts[-1])
            return "light" if (bg >= 7 and bg != 8) else "dark"
    if probe_tty and is_tty and e.get("TERM", "") != "dumb":
        probed = _probe_osc11_light()
        if probed in ("dark", "light"):
            return probed
    return "dark"


def should_use_color(*, no_color: bool = False, env: dict[str, str] | None = None) -> bool:
    if no_color:
        return False
    e = os.environ if env is None else env
    if e.get("NO_COLOR") is not None:
        return False
    if (e.get("TERM") or "").lower() == "dumb":
        return False
    return True


# --------------------------------------------------------------- data models

@dataclass
class AttemptInfo:
    id: int
    executor: str
    status: str
    pid: int | None
    started_at: float
    ended_at: float | None
    exit_code: int | None
    summary: str | None
    log_dir: str | None
    pre_rev: str | None
    post_rev: str | None
    diff_stat: str | None
    session_id: str | None
    reserved_usd: float | None
    reservation_open: bool
    billing: str | None
    cost_usd: float | None
    input_tokens: int | None
    output_tokens: int | None
    duration_s: float | None


@dataclass
class EventInfo:
    id: int
    attempt_id: int | None
    kind: str
    data: dict
    at: float


@dataclass
class TaskInfo:
    id: int
    title: str
    prompt: str
    workdir: str
    lock_key: str
    state: str
    reason: str | None
    executors: list[str]
    exec_index: int
    accept: list[str]
    protect: list[str]
    accept_in: str
    baseline_rev: str | None
    priority: int
    max_attempts: int
    timeout_s: float
    budget_usd: float | None
    spent_usd: float
    held_usd: float
    lease_owner: str | None
    lease_expires: float | None
    created_at: float
    updated_at: float
    attempts: list[AttemptInfo] = field(default_factory=list)
    events: list[EventInfo] = field(default_factory=list)

    @property
    def elapsed_s(self) -> float:
        total = 0.0
        for a in self.attempts:
            if a.duration_s is not None:
                total += a.duration_s
            elif a.ended_at is not None:
                total += max(0.0, a.ended_at - a.started_at)
        return total

    @property
    def handoff_badge(self) -> str:
        """Compact relay cue for the queue column, derived from real attempts."""
        if len(self.attempts) >= 2:
            seq: list[str] = []
            for a in self.attempts:
                if not seq or seq[-1] != a.executor:
                    seq.append(a.executor)
            if len(seq) >= 2:
                return f"{seq[0]}→{seq[-1]}"
            return f"{seq[0]} ×{len(self.attempts)}"
        if 0 <= self.exec_index < len(self.executors):
            cur = self.executors[self.exec_index]
            return cur if len(self.executors) <= 1 else f"{cur} +{len(self.executors) - 1}"
        return "-"


@dataclass
class ExecutorInfo:
    name: str
    kind: str
    billing: str
    quota_key: str
    active_pids: list[int]
    cooled_until: float
    remaining_s: float
    cool_reason: str | None
    attempts: int
    cost_usd: float | None


@dataclass
class UiSnapshot:
    workspace: str
    home: Path
    now: float
    counts: dict[str, int]
    spent_usd: float
    held_usd: float
    total_cap_usd: float | None
    executors: list[ExecutorInfo]
    tasks: list[TaskInfo]


@dataclass
class UiState:
    selected_id: int | None = None
    tab: str = "overview"
    theme: str = "dark"
    log_file: str | None = None
    log_scroll: int = 0
    show_help: bool = False
    toast: str | None = None
    toast_until: float = 0.0
    quit: bool = False

    def set_toast(self, msg: str, now: float | None = None, ttl: float = 4.0) -> None:
        self.toast = msg
        self.toast_until = (time.time() if now is None else now) + ttl

    def active_toast(self, now: float) -> str | None:
        if self.toast and now <= self.toast_until:
            return self.toast
        return None


# ------------------------------------------------------------------ formatting

def _fmt_dur(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "-"
    if seconds < 60:
        return f"{seconds:.1f}s" if seconds < 10 else f"{int(seconds)}s"
    mins, secs = divmod(int(seconds), 60)
    if mins < 60:
        return f"{mins}m{secs:02d}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h{mins:02d}m"


def _fmt_usd(val: float | None, *, blank: str = "-") -> str:
    if val is None:
        return blank
    if val == 0:
        return "$0.00"
    if val < 0.01:
        return "$" + f"{val:.4f}"
    return "$" + f"{val:.2f}"


def _fmt_clock(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def _fmt_tokens(inp: int | None, out: int | None) -> str:
    if inp is None and out is None:
        return "-"
    def _k(n: int | None) -> str:
        if not n:
            return "0"
        return f"{n/1000:.1f}k" if n >= 1000 else str(n)
    return f"{_k(inp)}/{_k(out)}"


def _char_w(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _disp_w(text: str) -> int:
    return sum(_char_w(c) for c in text)


def _trunc(text: str, width: int) -> str:
    if width <= 0:
        return ""
    s = text.replace("\n", " ").replace("\r", "")
    if _disp_w(s) <= width:
        return s
    if width == 1:
        return "…"
    out: list[str] = []
    used = 0
    limit = width - 1
    for ch in s:
        cw = _char_w(ch)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    return "".join(out) + "…"


def _pad(text: str, width: int) -> str:
    t = _trunc(text, width)
    return t + (" " * max(0, width - _disp_w(t)))


def _billing_short(billing: str | None) -> str:
    return {
        "subscription": "sub",
        "api": "api",
        "local": "loc",
        "free": "free",
    }.get(billing or "", billing or "?")


def _short_path(path: str) -> str:
    home = str(Path.home())
    if home and path.startswith(home + "/"):
        return "~/" + path[len(home) + 1 :]
    return path


# --------------------------------------------------------------- data snapshot

def _safe_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return [str(x) for x in val] if isinstance(val, list) else []
    except ValueError:
        return []


def _safe_json_dict(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except ValueError:
        return {}


def collect_snapshot(eng: Engine, now: float | None = None, limit: int = 200) -> UiSnapshot:
    now = eng.clock() if now is None else now
    conn = eng.conn

    # Triage-first ordering: needs_human & blocked_budget first, then active, queued, accepted, cancelled
    task_rows = conn.execute(
        """SELECT * FROM tasks
           ORDER BY CASE state
               WHEN 'needs_human' THEN 0
               WHEN 'blocked_budget' THEN 1
               WHEN 'running' THEN 2
               WHEN 'verifying' THEN 3
               WHEN 'queued' THEN 4
               WHEN 'accepted' THEN 5
               ELSE 6
           END, priority ASC, id DESC
           LIMIT ?""",
        (limit,),
    ).fetchall()

    counts: dict[str, int] = {}
    for row in conn.execute("SELECT state, COUNT(*) n FROM tasks GROUP BY state"):
        counts[row["state"]] = int(row["n"])

    att_by_task: dict[int, list[AttemptInfo]] = {}
    active_pids_by_exec: dict[str, list[int]] = {}
    att_rows = conn.execute(
        """SELECT a.*, l.cost_usd l_cost, l.input_tokens l_in, l.output_tokens l_out,
                  l.duration_s l_dur, l.billing l_billing
           FROM attempts a
           LEFT JOIN ledger l ON l.attempt_id = a.id
           ORDER BY a.id ASC"""
    ).fetchall()
    for a in att_rows:
        info = AttemptInfo(
            id=int(a["id"]),
            executor=a["executor"],
            status=a["status"],
            pid=a["pid"],
            started_at=float(a["started_at"]),
            ended_at=float(a["ended_at"]) if a["ended_at"] is not None else None,
            exit_code=a["exit_code"],
            summary=a["summary"],
            log_dir=a["log_dir"],
            pre_rev=a["pre_rev"],
            post_rev=a["post_rev"],
            diff_stat=a["diff_stat"],
            session_id=a["session_id"],
            reserved_usd=float(a["reserved_usd"]) if a["reserved_usd"] is not None else None,
            reservation_open=bool(a["reservation_open"]),
            billing=a["l_billing"] or a["billing"],
            cost_usd=float(a["l_cost"]) if a["l_cost"] is not None else None,
            input_tokens=a["l_in"],
            output_tokens=a["l_out"],
            duration_s=float(a["l_dur"]) if a["l_dur"] is not None else (
                max(0.0, (a["ended_at"] or now) - a["started_at"]) if a["started_at"] else None
            ),
        )
        att_by_task.setdefault(int(a["task_id"]), []).append(info)
        if a["status"] == "running" and a["pid"]:
            active_pids_by_exec.setdefault(a["executor"], []).append(int(a["pid"]))

    ev_by_task: dict[int, list[EventInfo]] = {}
    ev_rows = conn.execute(
        "SELECT id, task_id, attempt_id, kind, data, at FROM events WHERE task_id IS NOT NULL ORDER BY id DESC LIMIT 400"
    ).fetchall()
    for e in ev_rows:
        tid = int(e["task_id"])
        bucket = ev_by_task.setdefault(tid, [])
        if len(bucket) < 30:
            bucket.append(EventInfo(
                id=int(e["id"]),
                attempt_id=e["attempt_id"],
                kind=e["kind"],
                data=_safe_json_dict(e["data"]),
                at=float(e["at"]),
            ))

    spent_by_task: dict[int, float] = {
        int(r["task_id"]): float(r["s"])
        for r in conn.execute("SELECT task_id, COALESCE(SUM(cost_usd),0) s FROM ledger GROUP BY task_id")
    }
    held_by_task: dict[int, float] = {
        int(r["task_id"]): float(r["s"])
        for r in conn.execute("SELECT task_id, COALESCE(SUM(reserved_usd),0) s FROM attempts WHERE reservation_open=1 GROUP BY task_id")
    }

    tasks: list[TaskInfo] = []
    for r in task_rows:
        tid = int(r["id"])
        tasks.append(TaskInfo(
            id=tid,
            title=r["title"],
            prompt=r["prompt"],
            workdir=r["workdir"],
            lock_key=r["lock_key"],
            state=r["state"],
            reason=r["reason"],
            executors=_safe_json_list(r["executors"]),
            exec_index=int(r["exec_index"]),
            accept=_safe_json_list(r["accept"]),
            protect=_safe_json_list(r["protect"]),
            accept_in=r["accept_in"] or "auto",
            baseline_rev=r["baseline_rev"],
            priority=int(r["priority"]),
            max_attempts=int(r["max_attempts"]),
            timeout_s=float(r["timeout_s"]),
            budget_usd=float(r["budget_usd"]) if r["budget_usd"] is not None else None,
            spent_usd=spent_by_task.get(tid, 0.0),
            held_usd=held_by_task.get(tid, 0.0),
            lease_owner=r["lease_owner"],
            lease_expires=float(r["lease_expires"]) if r["lease_expires"] is not None else None,
            created_at=float(r["created_at"]),
            updated_at=float(r["updated_at"]),
            attempts=att_by_task.get(tid, []),
            events=list(reversed(ev_by_task.get(tid, []))),
        ))

    cool_rows = {
        r["name"]: (float(r["cooled_until"] or 0.0), r["reason"])
        for r in conn.execute("SELECT name, cooled_until, reason FROM executor_state")
    }
    ledger_by_exec = {
        r["executor"]: (int(r["n"]), float(r["c"]) if r["c"] is not None else None)
        for r in conn.execute("SELECT executor, COUNT(*) n, SUM(cost_usd) c FROM ledger GROUP BY executor")
    }
    executors: list[ExecutorInfo] = []
    for name, ex in eng.config.executors.items():
        qk = eng.config.quota_key(name)
        until, creason = cool_rows.get(qk, (0.0, None))
        rem = max(0.0, until - now)
        n_att, cost = ledger_by_exec.get(name, (0, None))
        executors.append(ExecutorInfo(
            name=name,
            kind=str(ex.get("kind", "?")),
            billing=str(ex.get("billing", "unknown")),
            quota_key=qk,
            active_pids=active_pids_by_exec.get(name, []),
            cooled_until=until,
            remaining_s=rem,
            cool_reason=creason if rem > 0 else None,
            attempts=n_att,
            cost_usd=cost,
        ))

    home = Path(eng.home)
    workspace = home.parent.name if home.name == ".hikitsugi" and home.parent.name else home.name
    return UiSnapshot(
        workspace=workspace or "hikitsugi",
        home=home,
        now=now,
        counts=counts,
        spent_usd=eng.spent(),
        held_usd=eng.held(),
        total_cap_usd=eng.config.total_usd,
        executors=executors,
        tasks=tasks,
    )


def read_task_logs(task: TaskInfo | None, preferred: str | None = None,
                   max_lines: int = 200) -> tuple[list[str], str | None, list[str]]:
    """Return (available_files, active_file, lines) for the latest attempt of task."""
    if not task or not task.attempts:
        return [], None, ["(no attempts yet)"]
    log_dir: Path | None = None
    for a in reversed(task.attempts):
        if a.log_dir and Path(a.log_dir).is_dir():
            log_dir = Path(a.log_dir)
            break
    if log_dir is None:
        return [], None, ["(no attempt log directory on disk)"]

    entries = [p.name for p in log_dir.iterdir() if p.is_file()]
    ordered: list[str] = [n for n in LOG_PRIORITY if n in entries]
    for n in sorted(entries):
        if n not in ordered:
            ordered.append(n)
    if not ordered:
        return [], None, [f"(empty log directory: {log_dir})"]

    active = preferred if preferred in ordered else ordered[0]
    try:
        raw = (log_dir / active).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return ordered, active, [f"(cannot read {active}: {exc})"]

    lines = raw.splitlines()
    if not lines:
        return ordered, active, [f"({active} is empty)"]
    if len(lines) > max_lines:
        lines = [f"... ({len(lines) - max_lines} earlier lines omitted) ..."] + lines[-max_lines:]
    return ordered, active, lines


# --------------------------------------------------------------- handoff trace

Span = tuple[str, str]
Row = list[Span]


def build_handoff_rows(task: TaskInfo, *, compact: bool = False) -> list[Row]:
    """Build Hikitsugi's signature Handoff (引き継ぎ) relay trace from real SQLite records."""
    rows: list[Row] = []

    if not task.attempts:
        if task.state == "blocked_budget":
            rows.append([
                ("  [!] ", "budget"),
                ("budget gate  ", "bold"),
                ("◆ blocked before launch", "budget"),
            ])
            if task.reason:
                rows.append([("      │ ", "rule"), (task.reason, "muted")])
        elif task.state == "needs_human":
            rows.append([
                ("  [!] ", "err"),
                ("intervention ", "bold"),
                ("▲ needs human", "err"),
            ])
            if task.reason:
                rows.append([("      │ ", "rule"), (task.reason, "muted")])
        else:
            chain = " → ".join(task.executors) if task.executors else "-"
            rows.append([
                ("  [·] ", "muted"),
                ("queued       ", "normal"),
                (f"awaiting {chain}", "muted"),
            ])
        return rows

    shown = task.attempts[-3:] if compact else task.attempts[-6:]
    for idx, a in enumerate(shown):
        g, st = ATTEMPT_META.get(a.status, ("·", "normal"))
        meta_bits: list[str] = []
        if a.status == "running" and a.pid:
            meta_bits.append(f"pid {a.pid}")
        if a.duration_s is not None and a.status != "running":
            meta_bits.append(_fmt_dur(a.duration_s))
        if a.cost_usd is not None:
            meta_bits.append(_fmt_usd(a.cost_usd))
        elif a.reservation_open and a.reserved_usd:
            meta_bits.append(f"{_fmt_usd(a.reserved_usd)} held")
        elif a.input_tokens or a.output_tokens:
            meta_bits.append(f"{_fmt_tokens(a.input_tokens, a.output_tokens)} tok")
        meta = " · ".join(meta_bits)

        row: Row = [
            (f"  [{a.id}] ", "accent"),
            (_pad(a.executor, 10), "bold"),
            (f" {g} {a.status}", st),
        ]
        if meta:
            row.append((f"  ({meta})", "muted"))
        rows.append(row)

        # Relay connector to next step
        has_next = idx < len(shown) - 1
        if has_next:
            nxt = shown[idx + 1]
            if a.status == "rate_limited":
                cue = f"429 cooldown → handoff to {nxt.executor}"
                c_style = "budget"
            elif a.status == "abandoned":
                pid_note = f"orphan pid {a.pid} reaped" if a.pid else "expired lease recovered"
                cue = f"recovered ({pid_note}) → retry {nxt.executor}"
                c_style = "warn"
            elif a.executor != nxt.executor:
                cue = f"failover → {nxt.executor}"
                c_style = "accent"
            else:
                cue = f"retry → {nxt.executor}"
                c_style = "muted"
            rows.append([("      │ ", "rule"), (cue, c_style)])
        elif not compact and a.summary:
            rows.append([("      │ ", "rule"), (a.summary, "muted")])

    # Terminal independent verification node when snapshot or verdict exists
    latest = task.attempts[-1]
    if task.state in ("accepted", "verifying") or latest.post_rev:
        pre = (latest.pre_rev or "-")[:8]
        post = (latest.post_rev or "-")[:8]
        snap_str = f"{pre} → {post}" if (latest.pre_rev or latest.post_rev) else "workdir"
        rows.append([("      │ ", "rule"), (f"pinned snapshot {snap_str}", "muted")])
        if task.state == "accepted":
            prot = f" · {len(task.protect)} protected intact" if task.protect else ""
            rows.append([
                ("  [✓] ", "ok"),
                (_pad("verify", 10), "bold"),
                (" ● accepted", "ok"),
                (prot, "muted"),
            ])
        elif task.state == "verifying":
            rows.append([
                ("  [◎] ", "accent"),
                (_pad("verify", 10), "bold"),
                (" ◎ running acceptance checks", "accent"),
            ])
        elif task.state == "needs_human":
            rows.append([
                ("  [!] ", "err"),
                (_pad("verify", 10), "bold"),
                (" ▲ rejected — needs human", "err"),
            ])
    return rows


# --------------------------------------------------------------- state actions

def sync_selection(state: UiState, snap: UiSnapshot) -> TaskInfo | None:
    if not snap.tasks:
        state.selected_id = None
        return None
    for t in snap.tasks:
        if t.id == state.selected_id:
            return t
    state.selected_id = snap.tasks[0].id
    return snap.tasks[0]


def handle_key(state: UiState, snap: UiSnapshot, eng: Engine, key: str | int) -> bool:
    """Process one key press. Returns True if snapshot should be re-collected."""
    now = eng.clock()
    if state.show_help:
        state.show_help = False
        return False

    if key in ("q", "Q", 27):
        state.quit = True
        return False
    if key == "?":
        state.show_help = True
        return False
    if key == "t":
        state.theme = "light" if state.theme == "dark" else "dark"
        state.set_toast(f"theme: {state.theme}", now=now, ttl=2.0)
        return False
    if key == "r":
        state.set_toast("refreshed", now=now, ttl=2.0)
        return True
    if key in ("1", "2", "3"):
        state.tab = TABS[int(key) - 1]
        state.log_scroll = 0
        return False
    if key in ("\t", 9):
        idx = (TABS.index(state.tab) + 1) % len(TABS)
        state.tab = TABS[idx]
        state.log_scroll = 0
        return False

    selected = sync_selection(state, snap)

    if key in ("j", "KEY_DOWN", curses.KEY_DOWN) and snap.tasks:
        ids = [t.id for t in snap.tasks]
        idx = ids.index(state.selected_id) if state.selected_id in ids else 0
        state.selected_id = ids[min(len(ids) - 1, idx + 1)]
        state.log_scroll = 0
        return False
    if key in ("k", "KEY_UP", curses.KEY_UP) and snap.tasks:
        ids = [t.id for t in snap.tasks]
        idx = ids.index(state.selected_id) if state.selected_id in ids else 0
        state.selected_id = ids[max(0, idx - 1)]
        state.log_scroll = 0
        return False

    if key == "f" and selected is not None:
        files, active, _ = read_task_logs(selected, state.log_file)
        if files:
            idx = (files.index(active) + 1) % len(files) if active in files else 0
            state.log_file = files[idx]
            state.log_scroll = 0
            state.tab = "logs"
            state.set_toast(f"log: {state.log_file}", now=now, ttl=2.5)
        return False

    if key in ("d", "KEY_NPAGE", curses.KEY_NPAGE) and state.tab == "logs":
        state.log_scroll += 8
        return False
    if key in ("u", "KEY_PPAGE", curses.KEY_PPAGE) and state.tab == "logs":
        state.log_scroll = max(0, state.log_scroll - 8)
        return False

    if key == "R":
        recovered = eng.recover()
        if recovered:
            ids_str = ", ".join(f"#{i}" for i in recovered)
            state.set_toast(f"recovered {len(recovered)} task(s): {ids_str}", now=now)
        else:
            state.set_toast("recover: no expired leases or orphans", now=now)
        return True

    if key == "c" and selected is not None:
        if selected.state in ("accepted", "cancelled"):
            state.set_toast(f"task #{selected.id} is already {selected.state}", now=now)
            return False
        ok = eng.cancel(selected.id)
        if ok:
            state.set_toast(f"cancelled task #{selected.id}", now=now)
            return True
        state.set_toast(f"could not cancel task #{selected.id}", now=now)
        return False

    return False


# ------------------------------------------------------------ editorial layout

def _row_len(row: Row) -> int:
    return sum(_disp_w(t) for t, _ in row)


def _fit_row(row: Row, width: int, fill_style: str = "normal") -> Row:
    out: Row = []
    rem = width
    for text, style in row:
        if rem <= 0:
            break
        clean = text.replace("\n", " ").replace("\r", "")
        dw = _disp_w(clean)
        if dw <= rem:
            if clean:
                out.append((clean, style))
            rem -= dw
        else:
            t = _trunc(clean, rem)
            if t:
                out.append((t, style))
                rem -= _disp_w(t)
            break
    if rem > 0:
        out.append((" " * rem, fill_style))
    return out


def _rule_row(width: int) -> Row:
    return [("─" * width, "rule")]


def _build_header(snap: UiSnapshot, state: UiState, width: int) -> list[Row]:
    """Two-line editorial header + hairline rule: instant <2s triage."""
    attn = snap.counts.get("needs_human", 0) + snap.counts.get("blocked_budget", 0)
    active = snap.counts.get("running", 0) + snap.counts.get("verifying", 0)
    queued = snap.counts.get("queued", 0)
    accepted = snap.counts.get("accepted", 0)

    # Triage verdict (right-aligned)
    if attn > 0:
        verdict = (f"▲ {attn} need attention", "err")
    elif active > 0:
        verdict = (f"▶ {active} running", "run")
    elif queued > 0:
        verdict = (f"○ {queued} queued", "normal")
    else:
        verdict = ("● all clear", "ok")

    budget_s = f"{_fmt_usd(snap.spent_usd)}"
    if snap.total_cap_usd is not None:
        budget_s += f"/{_fmt_usd(snap.total_cap_usd)}"
    if snap.held_usd > 0:
        budget_s += f" ({_fmt_usd(snap.held_usd)} held)"

    right_meta = f"  ·  {budget_s}  ·  {_fmt_clock(snap.now)} "
    right_w = _disp_w(verdict[0]) + _disp_w(right_meta)

    ws_budget = max(8, width - right_w - 26)
    ws = _trunc(snap.workspace, ws_budget)
    line1: Row = [
        (" hikitsugi", "brand"),
        ("  引き継ぎ", "dim"),
        ("  ·  ", "rule"),
        (ws, "bold"),
    ]
    gap = width - _row_len(line1) - right_w
    if gap >= 2:
        line1.append((" " * gap, "normal"))
    else:
        line1.append(("  ", "normal"))
    line1.append(verdict)
    line1.append((right_meta, "muted"))

    # Line 2: Executors & Cooldowns inline ledger + quiet queue counts
    line2: Row = [(" executors  ", "muted")]
    if not snap.executors:
        line2.append(("none configured", "dim"))
    else:
        for i, ex in enumerate(snap.executors):
            if i > 0:
                line2.append(("  ·  ", "rule"))
            line2.append((ex.name, "normal"))
            line2.append((f"({_billing_short(ex.billing)})", "dim"))
            line2.append((" ", "normal"))
            if ex.active_pids:
                line2.append((f"▶ pid {ex.active_pids[0]}", "run"))
            elif ex.remaining_s > 0:
                line2.append((f"◆ cool {_fmt_dur(ex.remaining_s)}", "budget"))
            else:
                line2.append(("● ready", "ok"))

    counts_str = f"  {active} active · {queued} queued · {accepted} accepted "
    gap2 = width - _row_len(line2) - _disp_w(counts_str)
    if gap2 >= 2:
        line2.append((" " * gap2, "normal"))
        line2.append((counts_str, "dim"))

    return [_fit_row(line1, width), _fit_row(line2, width), _rule_row(width)]


def _build_queue_pane(snap: UiSnapshot, state: UiState, width: int, height: int) -> list[Row]:
    """Borderless editorial queue list with crisp left selection bar."""
    rows: list[Row] = []

    # Section title row
    total_str = f"{len(snap.tasks)} tasks " if snap.tasks else "empty "
    hdr_left: Row = [(" QUEUE", "header")]
    gap = width - _row_len(hdr_left) - len(total_str)
    if gap >= 1:
        hdr_left.append((" " * gap, "normal"))
        hdr_left.append((total_str, "dim"))
    rows.append(_fit_row(hdr_left, width))

    # Column labels (adapt cleanly for narrow widths)
    compact = width < 48
    if compact:
        col_hdr = f"  {'ID':<3} {'STATE':<9} {'RELAY':<10} TITLE"
    else:
        col_hdr = f"  {'ID':<3} {'STATE':<10} {'RELAY':<12} {'COST':>5}  TITLE"
    rows.append(_fit_row([(col_hdr, "dim")], width))

    if not snap.tasks:
        rows.append(_fit_row([(" ", "normal")], width))
        rows.append(_fit_row([("  No tasks yet.", "muted")], width))
        rows.append(_fit_row([("  hikitsugi add \"title\" --prompt \"...\" -x fake --accept true", "dim")], width))
    else:
        visible = max(1, height - len(rows))
        ids = [t.id for t in snap.tasks]
        sel_idx = ids.index(state.selected_id) if state.selected_id in ids else 0
        start = max(0, min(sel_idx - visible // 2, max(0, len(snap.tasks) - visible)))
        for t in snap.tasks[start : start + visible]:
            is_sel = t.id == state.selected_id
            glyph, label, st_style = STATE_META.get(t.state, ("?", t.state[:9], "normal"))
            relay = t.handoff_badge
            cost_s = _fmt_usd(t.spent_usd) if t.spent_usd > 0 else (
                "sub" if any(a.billing == "subscription" for a in t.attempts) else "-"
            )
            bar = "▌" if is_sel else " "
            id_col = f"#{t.id:<3}"
            if compact:
                st_col = f" {glyph} {label:<7}"
                mid_col = f" {_pad(relay, 10)} "
            else:
                st_col = f" {glyph} {label:<8}"
                mid_col = f" {_pad(relay, 12)} {cost_s:>5}  "
            title_w = max(4, width - 1 - _disp_w(id_col) - _disp_w(st_col) - _disp_w(mid_col) - 1)
            title_col = _pad(t.title, title_w) + " "

            if is_sel:
                sel_st = f"sel_{st_style}" if f"sel_{st_style}" in THEMES["dark"] else "sel"
                r: Row = [
                    (bar, "sel_bar"),
                    (id_col, "sel_muted"),
                    (st_col, sel_st),
                    (mid_col, "sel_muted"),
                    (title_col, "sel"),
                ]
                rows.append(_fit_row(r, width, fill_style="sel"))
            else:
                r = [
                    (bar, "normal"),
                    (id_col, "dim"),
                    (st_col, st_style),
                    (mid_col, "muted"),
                    (title_col, "normal"),
                ]
                rows.append(_fit_row(r, width))

    while len(rows) < height:
        rows.append(_fit_row([], width))
    return rows[:height]


def _build_detail_overview(task: TaskInfo, width: int) -> list[Row]:
    glyph, _, st_style = STATE_META.get(task.state, ("?", task.state, "normal"))
    rows: list[Row] = []

    # Title + status verdict
    rows.append([(f"  #{task.id}  ", "accent"), (task.title, "bold")])
    rows.append([
        ("  ", "normal"),
        (f"{glyph} {task.state}", st_style),
        ("  ·  ", "rule"),
        (f"attempts {len(task.attempts)}/{task.max_attempts}", "muted"),
        ("  ·  ", "rule"),
        (f"elapsed {_fmt_dur(task.elapsed_s)}", "muted"),
        ("  ·  ", "rule"),
        (f"spent {_fmt_usd(task.spent_usd)}/{_fmt_usd(task.budget_usd) if task.budget_usd is not None else 'uncapped'}", "muted"),
    ])
    if task.reason:
        rows.append([("  note     ", "dim"), (task.reason, "warn" if task.state != "accepted" else "ok")])

    # Signature Handoff Trace block
    rows.append([(" ", "normal")])
    rows.append([("  HANDOFF TRACE", "header"), ("  引き継ぎ", "dim")])
    rows.extend(build_handoff_rows(task, compact=True))

    # Verification & Config metadata (clean aligned editorial key-value)
    rows.append([(" ", "normal")])
    rows.append([("  VERIFICATION & SCOPE", "header")])
    accept_s = " && ".join(task.accept) if task.accept else "(none — unverified)"
    rows.append([("  accept   ", "dim"), (f"[{task.accept_in}] {accept_s}", "normal")])
    if task.protect:
        rows.append([("  protect  ", "dim"), (", ".join(task.protect), "accent")])
    rows.append([("  workdir  ", "dim"), (_short_path(task.workdir), "muted")])

    latest = task.attempts[-1] if task.attempts else None
    if latest and latest.diff_stat:
        rows.append([("  diff     ", "dim"), (latest.diff_stat, "normal")])
    if latest and latest.summary:
        rows.append([("  verdict  ", "dim"), (latest.summary, "ok" if latest.status == "accepted" else "warn")])

    files, _, lines = read_task_logs(task, preferred="accept.log", max_lines=6)
    if "accept.log" in files and lines:
        non_empty = [ln for ln in lines if ln.strip()][-2:]
        if non_empty:
            rows.append([("  check    ", "dim"), ("  |  ".join(non_empty), "muted")])

    rows.append([(" ", "normal")])
    rows.append([("  PROMPT", "header")])
    for ln in task.prompt.strip().splitlines()[:3]:
        rows.append([(f"  {ln}", "muted")])
    return rows


def _build_detail_handoff(task: TaskInfo, width: int) -> list[Row]:
    rows: list[Row] = []
    rows.append([("  HANDOFF TRACE", "header"), ("  引き継ぎ", "dim")])
    rows.extend(build_handoff_rows(task, compact=False))

    rows.append([(" ", "normal")])
    rows.append([("  ATTEMPT LEDGER", "header")])
    hdr = f"  {'#':>2}  {'EXEC':<10} {'STATUS':<12} {'RC':>3}  {'DUR':>6}  {'COST/TOK':<11} SUMMARY"
    rows.append([(hdr, "dim")])
    if not task.attempts:
        rows.append([("  (no attempts yet)", "dim")])
    else:
        for a in task.attempts[-8:]:
            g, st = ATTEMPT_META.get(a.status, ("·", "normal"))
            rc = "-" if a.exit_code is None else str(a.exit_code)
            cost_tok = _fmt_usd(a.cost_usd) if a.cost_usd is not None else _fmt_tokens(a.input_tokens, a.output_tokens)
            rows.append([
                (f"  {a.id:>2}  {_pad(a.executor, 10)} ", "muted"),
                (f"{g} {_pad(a.status, 10)}", st),
                (f" {rc:>3}  {_fmt_dur(a.duration_s):>6}  {_pad(cost_tok, 11)} ", "muted"),
                (a.summary or "-", "normal"),
            ])

    rows.append([(" ", "normal")])
    rows.append([("  STATE & RECOVERY EVENTS", "header")])
    if not task.events:
        rows.append([("  (no events recorded)", "dim")])
    else:
        for ev in task.events[-8:]:
            ts = _fmt_clock(ev.at)
            parts: list[str] = []
            for k in ("frm", "to", "executor", "status", "orphan", "pid", "rev", "duration_s", "reason"):
                if k in ev.data and ev.data[k] is not None:
                    v = ev.data[k]
                    if k == "rev" and isinstance(v, str):
                        v = v[:8]
                    elif k == "duration_s" and isinstance(v, (int, float)):
                        v = _fmt_dur(float(v))
                    parts.append(f"{k}={v}")
            ev_st = "warn" if ev.kind in ("recovered", "rate_limited", "budget_blocked") else (
                "ok" if ev.data.get("to") == "accepted" else "normal"
            )
            rows.append([
                (f"  {ts}  ", "dim"),
                (f"{ev.kind:<15} ", "accent"),
                (" ".join(parts) or "-", ev_st),
            ])
    return rows


def _build_detail_logs(task: TaskInfo, state: UiState, width: int, body_h: int) -> list[Row]:
    files, active, lines = read_task_logs(task, preferred=state.log_file, max_lines=200)
    state.log_file = active
    rows: list[Row] = []

    fbar: Row = [("  files   ", "dim")]
    if not files:
        fbar.append(("(none)", "dim"))
    else:
        for i, f in enumerate(files[:6]):
            if i > 0:
                fbar.append(("  ·  ", "rule"))
            fbar.append((f, "brand" if f == active else "muted"))
    rows.append(fbar)
    rows.append([("  " + "─" * max(4, width - 4), "rule")])

    avail = max(1, body_h - 2)
    max_scroll = max(0, len(lines) - avail)
    scroll = min(state.log_scroll, max_scroll)
    state.log_scroll = scroll
    end = len(lines) - scroll
    start = max(0, end - avail)
    for ln in lines[start:end]:
        st = "err" if ("FAIL" in ln or "ERROR" in ln or "Traceback" in ln) else (
            "ok" if (ln.strip() == "OK" or "PASS" in ln or "[exit 0]" in ln) else "normal"
        )
        rows.append([(f"  {ln}", st)])
    return rows


def _build_detail_pane(snap: UiSnapshot, state: UiState, width: int, height: int) -> list[Row]:
    task = sync_selection(state, snap)

    # Minimal editorial tab bar
    tab_row: Row = [("  ", "normal")]
    for i, t in enumerate(TABS):
        if i > 0:
            tab_row.append(("   ", "normal"))
        lbl = TAB_LABELS[t]
        if state.tab == t:
            tab_row.append((lbl, "brand"))
        else:
            tab_row.append((lbl, "dim"))
    if task is not None:
        tag = f"#{task.id} {task.state} "
        gap = width - _row_len(tab_row) - _disp_w(tag)
        if gap >= 2:
            tab_row.append((" " * gap, "normal"))
            _, _, st_style = STATE_META.get(task.state, ("?", task.state, "muted"))
            tab_row.append((tag, st_style))

    rows: list[Row] = [_fit_row(tab_row, width), _fit_row([("  " + "─" * max(4, width - 4), "rule")], width)]
    if task is None:
        rows.append(_fit_row([("  Select a task to inspect handoff trace, verification, and logs.", "muted")], width))
    else:
        body_h = max(1, height - len(rows))
        if state.tab == "overview":
            body = _build_detail_overview(task, width)
        elif state.tab == "attempts":
            body = _build_detail_handoff(task, width)
        else:
            body = _build_detail_logs(task, state, width, body_h)
        for brow in body[:body_h]:
            rows.append(_fit_row(brow, width))

    while len(rows) < height:
        rows.append(_fit_row([], width))
    return rows[:height]


def _build_footer(snap: UiSnapshot, state: UiState, width: int) -> list[Row]:
    toast = state.active_toast(snap.now)
    keys = " j/k select · 1-3/Tab view · f log · t theme · R recover · c cancel · ? help · q quit"
    row: Row = [(keys, "dim")]
    if toast:
        t_str = f" {toast} "
        gap = width - _disp_w(keys) - _disp_w(t_str)
        if gap >= 1:
            row.append((" " * gap, "normal"))
            row.append((t_str, "toast"))
        else:
            row = [(t_str, "toast"), ("  ", "normal"), (keys, "dim")]
    return [_rule_row(width), _fit_row(row, width)]


def _overlay_help(canvas: list[Row], width: int, height: int) -> list[Row]:
    box_w = min(56, max(34, width - 6))
    inner_w = box_w - 2
    entries = [
        ("j / k / ↑ / ↓",   "Select task in queue"),
        ("1 / 2 / 3 / Tab", "Switch Overview / Handoff / Logs"),
        ("f",               "Cycle log file in latest attempt"),
        ("u / d / PgUp/Dn", "Scroll logs up / down"),
        ("t",               "Toggle Dark / Light theme"),
        ("r",               "Refresh state from SQLite now"),
        ("R",               "Run real hikitsugi recover"),
        ("c",               "Cancel selected task"),
        ("? / q / Esc",     "Toggle help / quit"),
    ]
    box: list[Row] = [
        _fit_row([("┌", "rule"), (" Keybindings ", "header"), ("─" * max(0, inner_w - 13), "rule"), ("┐", "rule")], box_w)
    ]
    for k, desc in entries:
        r: Row = [("│ ", "rule"), (_pad(k, 16), "accent"), (" ", "normal"), (_pad(desc, max(4, inner_w - 18)), "normal"), ("│", "rule")]
        box.append(_fit_row(r, box_w))
    box.append(_fit_row([("│ ", "rule"), (_pad("Press any key to close", inner_w - 1), "dim"), ("│", "rule")], box_w))
    box.append(_fit_row([("└" + "─" * inner_w + "┘", "rule")], box_w))

    top = max(1, (height - len(box)) // 2)
    left = max(1, (width - box_w) // 2)
    out = list(canvas)
    for i, brow in enumerate(box):
        y = top + i
        if 0 <= y < len(out):
            out[y] = _fit_row([(" " * left, "normal"), *brow], width)
    return out


def build_canvas(snap: UiSnapshot, state: UiState, width: int, height: int) -> list[Row]:
    width = max(60, width)
    height = max(16, height)
    sync_selection(state, snap)

    header = _build_header(snap, state, width)  # 3 lines
    footer = _build_footer(snap, state, width)  # 2 lines
    body_h = max(8, height - len(header) - len(footer))

    body: list[Row] = []
    if width >= 100:
        left_w = max(42, int(width * 0.43))
        right_w = width - left_w - 1  # 1 col for subtle vertical hairline
        left_pane = _build_queue_pane(snap, state, left_w, body_h)
        right_pane = _build_detail_pane(snap, state, right_w, body_h)
        for lrow, rrow in zip(left_pane, right_pane):
            body.append([*lrow, ("│", "rule"), *rrow])
    else:
        top_h = max(5, int(body_h * 0.36))
        bot_h = max(3, body_h - top_h - 1)
        body.extend(_build_queue_pane(snap, state, width, top_h))
        body.append(_rule_row(width))
        body.extend(_build_detail_pane(snap, state, width, bot_h))

    canvas = [*header, *body, *footer]
    if state.show_help:
        canvas = _overlay_help(canvas, width, len(canvas))
    return canvas[:height]


def render_ansi(canvas: list[Row], *, color: bool = True, theme: str = "dark") -> str:
    palette = THEMES.get(theme, THEMES["dark"])
    out_lines: list[str] = []
    for row in canvas:
        if not color:
            out_lines.append("".join(text for text, _ in row))
        else:
            parts: list[str] = []
            for text, style in row:
                code = palette.get(style, "")
                if code:
                    parts.append(f"{code}{text}{ANSI_RESET}")
                else:
                    parts.append(text)
            out_lines.append("".join(parts))
    return "\n".join(out_lines) + "\n"


def render_frame(eng: Engine, state: UiState | None = None, *,
                 width: int = 120, height: int = 34, color: bool = True,
                 theme: str | None = None, now: float | None = None) -> str:
    st = state or UiState()
    if theme in ("dark", "light"):
        st.theme = theme
    snap = collect_snapshot(eng, now=now)
    canvas = build_canvas(snap, st, width=width, height=height)
    return render_ansi(canvas, color=color, theme=st.theme)


# ------------------------------------------------------------ curses front-end

def _init_curses_styles(use_color: bool, theme: str) -> dict[str, int]:
    attrs: dict[str, int] = {
        "normal":    curses.A_NORMAL,
        "bold":      curses.A_BOLD,
        "dim":       curses.A_DIM,
        "muted":     curses.A_DIM,
        "rule":      curses.A_DIM,
        "header":    curses.A_BOLD,
        "sel":       curses.A_REVERSE,
        "sel_bar":   curses.A_REVERSE | curses.A_BOLD,
        "sel_muted": curses.A_REVERSE,
    }
    if not use_color or not curses.has_colors():
        for k in ("brand", "accent", "ok", "run", "warn", "err", "budget", "toast"):
            attrs[k] = curses.A_BOLD if k in ("brand", "toast") else curses.A_NORMAL
        for k in ("sel_ok", "sel_run", "sel_err", "sel_budget", "sel_accent"):
            attrs[k] = curses.A_REVERSE
        return attrs

    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_WHITE if theme == "light" else curses.COLOR_BLACK

    accent_fg = curses.COLOR_BLUE if theme == "light" else curses.COLOR_CYAN
    pairs = {
        1: accent_fg,
        2: curses.COLOR_GREEN,
        3: curses.COLOR_YELLOW,
        4: curses.COLOR_RED,
        5: curses.COLOR_MAGENTA,
    }
    for pid, fg in pairs.items():
        try:
            curses.init_pair(pid, fg, bg)
        except curses.error:
            pass

    attrs.update({
        "brand":      curses.color_pair(1) | curses.A_BOLD,
        "accent":     curses.color_pair(1),
        "ok":         curses.color_pair(2),
        "run":        curses.color_pair(3),
        "warn":       curses.color_pair(3),
        "err":        curses.color_pair(4),
        "budget":     curses.color_pair(5),
        "toast":      curses.color_pair(3) | curses.A_BOLD,
        "sel_ok":     curses.color_pair(2) | curses.A_REVERSE,
        "sel_run":    curses.color_pair(3) | curses.A_REVERSE,
        "sel_err":    curses.color_pair(4) | curses.A_REVERSE,
        "sel_budget": curses.color_pair(5) | curses.A_REVERSE,
        "sel_accent": curses.color_pair(1) | curses.A_REVERSE,
    })
    return attrs


def _draw_curses(stdscr, canvas: list[Row], attrs: dict[str, int]) -> None:
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()
    for y, row in enumerate(canvas):
        if y >= max_y:
            break
        x = 0
        for text, style in row:
            if x >= max_x:
                break
            chunk = _trunc(text, max_x - x)
            if y == max_y - 1 and x + _disp_w(chunk) >= max_x:
                chunk = _trunc(chunk, max(0, max_x - x - 1))
            if not chunk:
                continue
            try:
                stdscr.addstr(y, x, chunk, attrs.get(style, curses.A_NORMAL))
            except curses.error:
                pass
            x += _disp_w(chunk)
    stdscr.refresh()


def run_tui(eng: Engine, *, once: bool = False, width: int | None = None, height: int | None = None,
            tab: str = "overview", task_id: int | None = None, log_file: str | None = None,
            interval: float = 1.0, no_color: bool = False, theme: str = "auto") -> int:
    is_tty = sys.stdout.isatty() and sys.stdin.isatty()
    use_color = should_use_color(no_color=no_color)
    resolved = resolve_theme(theme, is_tty=is_tty, probe_tty=(not once and is_tty))
    state = UiState(
        selected_id=task_id,
        tab=tab if tab in TABS else "overview",
        theme=resolved,
        log_file=log_file,
    )

    if once or not is_tty:
        term = shutil.get_terminal_size((120, 34))
        w = width or term.columns
        h = height or term.lines
        sys.stdout.write(render_frame(eng, state, width=w, height=h, color=use_color, theme=resolved))
        sys.stdout.flush()
        return 0

    def _loop(stdscr) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.nodelay(False)
        stdscr.timeout(max(100, int(interval * 1000)))
        cur_theme = state.theme
        attrs = _init_curses_styles(use_color, cur_theme)
        snap = collect_snapshot(eng)
        while not state.quit:
            if state.theme != cur_theme:
                cur_theme = state.theme
                attrs = _init_curses_styles(use_color, cur_theme)
            max_y, max_x = stdscr.getmaxyx()
            w = width or max_x
            h = height or max_y
            canvas = build_canvas(snap, state, width=w, height=h)
            _draw_curses(stdscr, canvas, attrs)
            try:
                ch = stdscr.get_wch()
            except curses.error:
                snap = collect_snapshot(eng)
                continue
            if ch == curses.KEY_RESIZE:
                continue
            if handle_key(state, snap, eng, ch):
                snap = collect_snapshot(eng)
        return 0

    return curses.wrapper(_loop)
