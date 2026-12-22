"""Executor adapters. An adapter turns (prompt, workdir) into one agent run and a normalized
RunResult. Adapters never touch the database; the engine does."""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import re
import signal
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

DEPTH_ENV = "HIKITSUGI_DEPTH"
# Deliberately no bare "429": test output that merely mentions it must not look like a quota event.
RATE_RE = re.compile(r"usage limit|rate[ _-]?limit(?:ed)? (?:reached|exceeded|hit)|hit (?:your|the) rate limit|"
                     r"too many requests|(?:http|status)[ :]*429|quota (?:exceeded|exhausted)|resource_exhausted", re.I)
HEADER_RE = re.compile(r"retry-after:\s*(\d+)", re.I)
RETRY_RE = re.compile(r"(?:try again|retry|resets?)\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b", re.I)
UNIT = {"s": 1, "m": 60, "h": 3600}
TEMPFAIL = 75  # EX_TEMPFAIL from sysexits.h


@dataclass
class RunSpec:
    task_id: int
    attempt_id: int
    prompt: str
    workdir: str
    log_dir: Path
    timeout_s: float
    resume_session: str | None = None     # continue this harness session instead of starting fresh
    max_cost_usd: float | None = None     # the reservation; adapters that can enforce it must
    fault_after_s: float | None = None    # benchmark/test only: stop the agent and report an injected rate limit
    fault_retry_after_s: float | None = None
    fault_on_change_s: float | None = None  # benchmark: inject the rate limit this many seconds after the
                                            # first change to the workdir (instead of after fault_after_s)


@dataclass
class RunResult:
    outcome: str                      # ok | error | timeout | rate_limited
    exit_code: int | None = None
    summary: str = ""
    usage: dict = field(default_factory=dict)
    model: str | None = None
    billing: str = "unknown"
    cost_usd: float | None = None
    retry_after_s: float | None = None
    duration_s: float = 0.0
    session_id: str | None = None
    cost_estimated: bool = False      # cost derived from incomplete usage (e.g. a CLI that hides orchestration tokens)


@dataclass
class Proc:
    code: int | None
    timed_out: bool
    faulted: bool
    out: str
    err: str
    duration_s: float
    fault_trigger: str | None = None      # "time" | "change"
    change_at_s: float | None = None      # seconds after start when the first workdir change was seen


CLOCK_RE = re.compile(r"try again at\s+(?:[A-Z][a-z]{2,8}\s+\d{1,2}(?:st|nd|rd|th)?,?\s+(?:\d{4}\s+)?)?"
                      r"(\d{1,2}):(\d{2})\s*([AaPp][Mm])?")


def parse_retry_after(text: str, now: float | None = None) -> float | None:
    h = HEADER_RE.search(text or "")
    if h:
        return float(h.group(1))
    m = RETRY_RE.search(text or "")
    if m:
        return float(m.group(1)) * UNIT[m.group(2)[0].lower()]
    # Codex/ChatGPT plans: "try again at 4:26 PM" (local wall clock of the machine running the CLI)
    c = CLOCK_RE.search(text or "")
    if not c:
        return None
    hour, minute, ampm = int(c.group(1)), int(c.group(2)), (c.group(3) or "").lower()
    if ampm:
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    base = dt.datetime.fromtimestamp(time.time() if now is None else now)
    target = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= base:
        target += dt.timedelta(days=1)  # a date-less clock time that already passed means tomorrow
    return (target - base).total_seconds()


def tail(text: str, n: int = 1500) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else "..." + text[-n:]


# ----------------------------------------------------------------------------- pricing
def _in_window(hhmm: str, window: str) -> bool:
    a, b = window.split("-")
    return a <= hhmm < b


def peak_multiplier(ex: dict, at: float | None = None) -> float:
    """Time-of-day pricing, e.g. DeepSeek: peak_utc = ["01:00-04:00", "06:00-10:00"], peak_days = "mon-fri",
    peak_multiplier = 2. Prices in config are the off-peak base. Holidays are not modelled (overestimates)."""
    windows = ex.get("peak_utc")
    if not windows:
        return 1.0
    t = dt.datetime.fromtimestamp(time.time() if at is None else at, dt.timezone.utc)
    if ex.get("peak_days", "mon-fri") == "mon-fri" and t.weekday() >= 5:
        return 1.0
    hhmm = t.strftime("%H:%M")
    return float(ex.get("peak_multiplier", 2.0)) if any(_in_window(hhmm, w) for w in windows) else 1.0


def price(ex: dict, usage: dict, at: float | None = None) -> float | None:
    """USD cost from per-1M-token prices in the executor config, or None if not api-billed/unpriced."""
    if ex.get("billing") != "api" or ex.get("price_in") is None or ex.get("price_out") is None:
        return None
    if not usage or ("input_tokens" not in usage and "output_tokens" not in usage):
        return None  # unknown usage is not zero cost; the engine charges the reservation instead
    inp = int(usage.get("input_tokens") or 0)
    cached = int(usage.get("cached_input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    cached_price = ex.get("price_cached_in", ex["price_in"])
    base = ((inp - cached) * ex["price_in"] + cached * cached_price + out * ex["price_out"]) / 1e6
    return round(base * peak_multiplier(ex, at), 6)


def worst_case_cost(ex: dict, prompt_chars: int) -> float | None:
    """Upper bound for one call of an http executor: all input uncached (~3 chars/token, rounded up)
    plus max_tokens of output, at the highest time-of-day multiplier."""
    if ex.get("kind") != "http":
        return None
    inp = prompt_chars // 3 + 200
    mult = float(ex.get("peak_multiplier", 2.0)) if ex.get("peak_utc") else 1.0
    # Orchestrating models (Sakana Fugu) bill hidden orchestration tokens on top of input/output, which
    # max_tokens does not bound. worst_case_factor widens the bound; it is a policy guess, not a guarantee.
    mult *= float(ex.get("worst_case_factor", 1.0))
    return round((inp * ex["price_in"] + int(ex["max_tokens"]) * ex["price_out"]) / 1e6 * mult, 6)


# ----------------------------------------------------------------------------- processes
WATCH_IGNORE = (".git", "__pycache__", ".sakana", ".hikitsugi")


def tree_state(root: str) -> dict:
    """(mtime_ns, size) of every file under root, skipping VCS, caches and harness state."""
    state = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in WATCH_IGNORE]
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            try:
                st = os.stat(p)
            except OSError:
                continue
            state[os.path.relpath(p, root)] = (st.st_mtime_ns, st.st_size)
    return state


def run_process(argv: list[str], stdin_text: str, cwd: str, log_dir: Path, timeout_s: float, env: dict,
                on_spawn: Callable[[int], None] | None = None, fault_after_s: float | None = None,
                fault_on_change_s: float | None = None) -> Proc:
    """Run argv in its own process group, streaming output to files under log_dir.

    With fault_on_change_s, the fault fires fault_on_change_s after the workdir first differs from its
    state at start (polled every 0.25 s); an agent that finishes without changing anything is not faulted."""
    log_dir.mkdir(parents=True, exist_ok=True)
    out_p, err_p = log_dir / "stdout.log", log_dir / "stderr.log"
    watch = fault_on_change_s is not None
    limit = timeout_s if fault_after_s is None or watch else min(timeout_s, fault_after_s)
    start = time.monotonic()
    base = tree_state(cwd) if watch else None
    change_at, fault_at, trigger = None, None, None
    with out_p.open("wb") as out, err_p.open("wb") as err:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=out, stderr=err,
                                start_new_session=True)
        if on_spawn:
            on_spawn(proc.pid)
        stopped = False
        data = stdin_text.encode()
        while True:
            now = time.monotonic()
            deadline = start + timeout_s
            if watch:
                if change_at is None and tree_state(cwd) != base:
                    change_at = now - start
                    fault_at = now + fault_on_change_s
                if fault_at is not None:
                    deadline = min(deadline, fault_at)
            elif fault_after_s is not None:
                deadline = min(deadline, start + fault_after_s)
            try:
                proc.communicate(data, timeout=max(min(deadline - now, 0.25 if watch else timeout_s + 1), 0.01))
                break
            except subprocess.TimeoutExpired:
                data = None   # stdin already sent; communicate() must not be fed again
                if time.monotonic() >= deadline - 1e-6:
                    stopped = True
                    if watch and fault_at is not None and deadline == fault_at:
                        trigger = "change"
                    elif fault_after_s is not None and not watch:
                        trigger = "time"
                    kill_group(proc.pid, proc=proc)
                    proc.wait()
                    break
    faulted = stopped and trigger is not None
    return Proc(proc.returncode, stopped and not faulted, faulted, out_p.read_text(errors="replace"),
                err_p.read_text(errors="replace"), time.monotonic() - start, trigger, change_at)


def kill_group(pid: int, grace_s: float = 3.0, proc: subprocess.Popen | None = None) -> None:
    """SIGTERM the process group, then SIGKILL after grace_s. Pass our own Popen so the leader is reaped
    while we wait: an unreaped (zombie) leader keeps the group 'alive' and would burn the full grace twice."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        deadline = time.monotonic() + grace_s
        while time.monotonic() < deadline:
            if proc is not None:
                proc.poll()
            try:
                os.killpg(pid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.05)


ENV_BASE = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TERM", "TMPDIR", "SHELL")


def base_env(spec: RunSpec, prompt_file: Path, usage_file: Path, ex: dict | None = None) -> dict:
    """Environment for an agent process. By default an allowlist: a minimal base plus LC_*, the
    executor's declared api_key_env / env_required and env_passthrough (run-level and per executor).
    env_inherit = "all" restores passing hikitsugi's whole environment.
    The executor's own env table is always applied and may reference other variables ("$KEY")."""
    ex = ex or {}
    if "_env_names" in ex:
        names = set(ex["_env_names"])
    else:  # adapter built without the engine: executor-level declarations only
        names = set(ENV_BASE) | set(ex.get("env_passthrough", [])) | set(ex.get("env_required", []))
        if "api_key_env" in ex:
            names.add(ex["api_key_env"])
    policy = {"inherit": ex.get("_env_inherit", ex.get("env_inherit", "allowlist")), "names": names}
    if policy["inherit"] == "all":
        env = dict(os.environ)
    else:
        names = set(policy["names"])
        env = {k: v for k, v in os.environ.items() if k in names or k.startswith("LC_")}
    env[DEPTH_ENV] = str(int(os.environ.get(DEPTH_ENV, "0") or 0) + 1)
    env["HIKITSUGI_TASK"] = str(spec.task_id)
    env["HIKITSUGI_ATTEMPT"] = str(spec.attempt_id)
    env["HIKITSUGI_WORKDIR"] = spec.workdir
    env["HIKITSUGI_PROMPT_FILE"] = str(prompt_file)
    env["HIKITSUGI_USAGE_FILE"] = str(usage_file)
    for k, v in (ex.get("env") or {}).items():  # values may reference other env vars: "$DEEPSEEK_API_KEY"
        env[k] = os.path.expandvars(str(v))
    return env


def injected(spec: RunSpec, p: Proc, billing: str, usage: dict | None = None, session_id: str | None = None) -> RunResult:
    if p.fault_trigger == "change":
        why = (f"{spec.fault_on_change_s:.1f}s after its first workdir change "
               f"(change seen at {p.change_at_s:.1f}s, stopped at {p.duration_s:.1f}s)")
    else:
        why = f"after {(spec.fault_after_s or 0):.0f}s"
    return RunResult(outcome="rate_limited", exit_code=p.code,
                     summary=f"[injected fault] agent stopped {why} and reported as rate limited",
                     usage=usage or {}, billing=billing, retry_after_s=spec.fault_retry_after_s,
                     duration_s=p.duration_s, session_id=session_id)


def nested_refusal(ex: dict) -> RunResult | None:
    if int(os.environ.get(DEPTH_ENV, "0") or 0) >= int(ex.get("max_depth", 1)):
        return RunResult(outcome="error", summary=f"refused: nested agent run ({DEPTH_ENV}={os.environ.get(DEPTH_ENV)})",
                         billing=ex.get("billing", "unknown"))
    return None


def prepare(spec: RunSpec) -> tuple[Path, Path]:
    spec.log_dir.mkdir(parents=True, exist_ok=True)
    prompt_file = spec.log_dir / "prompt.md"
    prompt_file.write_text(spec.prompt)
    return prompt_file, spec.log_dir / "usage.json"


# ----------------------------------------------------------------------------- shell
class ShellAdapter:
    """Generic CLI agent. Contract: prompt on stdin (+ $HIKITSUGI_PROMPT_FILE); exit 0 = done;
    exit 75 or rate-limit text on stderr = rate limited; optional usage JSON in $HIKITSUGI_USAGE_FILE."""

    def __init__(self, name: str, ex: dict):
        self.name, self.ex = name, ex

    def run(self, spec: RunSpec, on_spawn=None) -> RunResult:
        prompt_file, usage_file = prepare(spec)
        env = base_env(spec, prompt_file, usage_file, self.ex)
        argv = list(self.ex["command"])
        if argv[0] in ("python3", "python") and argv[1:3] == ["-m", "hikitsugi.fake_agent"]:
            argv[0] = sys.executable  # the bundled fake agent runs with the interpreter that runs hikitsugi
        p = run_process(argv, spec.prompt, spec.workdir, spec.log_dir, spec.timeout_s, env,
                        on_spawn, spec.fault_after_s)
        usage: dict = {}
        if usage_file.exists():
            try:
                usage = json.loads(usage_file.read_text())
            except ValueError:
                usage = {}
        cost = usage.pop("cost_usd", None)
        if cost is None:
            cost = price(self.ex, usage)
        model = usage.pop("model", None) or self.ex.get("model")
        billing = self.ex.get("billing", "unknown")
        if p.faulted:
            r = injected(spec, p, billing, usage)
            r.cost_usd, r.model = cost, model
            return r
        rate_codes = set(self.ex.get("rate_limit_exit_codes", [TEMPFAIL]))
        if p.timed_out:
            outcome = "timeout"
        elif p.code == 0:
            outcome = "ok"
        elif p.code in rate_codes or RATE_RE.search(p.err[-4000:]):
            outcome = "rate_limited"
        else:
            outcome = "error"
        summary = tail(p.out) if outcome == "ok" else tail(p.err or p.out)
        return RunResult(outcome=outcome, exit_code=p.code, summary=summary, usage=usage, model=model,
                         billing=billing, cost_usd=cost,
                         retry_after_s=parse_retry_after(p.err + p.out) if outcome == "rate_limited" else None,
                         duration_s=p.duration_s)


# ----------------------------------------------------------------------------- codex
def parse_codex_jsonl(text: str) -> dict:
    """Extract usage, final message and errors from 'codex exec --json' output."""
    usage = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}
    last_message, errors, turns, thread_id, last_type = "", [], 0, None, None
    for line in text.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        t = e.get("type")
        if t in ("turn.completed", "turn.failed"):
            last_type = t
        if t == "thread.started":
            thread_id = e.get("thread_id")
        elif t == "turn.completed":
            turns += 1
            u = e.get("usage") or {}
            usage["input_tokens"] += int(u.get("input_tokens") or 0)
            usage["cached_input_tokens"] += int(u.get("cached_input_tokens") or 0)
            usage["output_tokens"] += int(u.get("output_tokens") or 0)
            usage["reasoning_tokens"] += int(u.get("reasoning_output_tokens") or 0)
        elif t == "item.completed" and (e.get("item") or {}).get("type") == "agent_message":
            last_message = e["item"].get("text") or last_message
        elif t == "error":
            errors.append(str(e.get("message") or e))
        elif t == "turn.failed":
            errors.append(str((e.get("error") or {}).get("message") or e))
    return {"usage": usage, "last_message": last_message, "errors": errors, "turns": turns, "thread_id": thread_id,
            "completed": last_type == "turn.completed"}


class CodexAdapter:
    """OpenAI Codex CLI via 'codex exec --json' (or 'codex exec resume <id>'). Subagents are disabled
    and nesting is refused, so a hikitsugi task can never fan out into an unbounded agent tree."""

    def __init__(self, name: str, ex: dict):
        self.name, self.ex = name, ex

    def argv(self, spec: RunSpec) -> list[str]:
        ex = self.ex
        sandbox = ex.get("sandbox", "workspace-write")
        if spec.resume_session:
            # 'exec resume' has no -C/-s flags: cwd is set by the process, sandbox via config
            argv = [ex.get("binary", "codex"), "exec", "resume", spec.resume_session, "--json",
                    "--skip-git-repo-check", "-c", f'sandbox_mode="{sandbox}"']
        else:
            argv = [ex.get("binary", "codex"), "exec", "--json", "--skip-git-repo-check",
                    "-C", spec.workdir, "-s", sandbox]
        argv += ["-c", 'approval_policy="never"', "-o", str(spec.log_dir / "last-message.md")]
        if ex.get("model"):
            argv += ["-m", ex["model"]]
        if ex.get("effort"):
            argv += ["-c", f'model_reasoning_effort="{ex["effort"]}"']
        for feat in ex.get("disable", ["multi_agent", "multi_agent_v2"]):
            argv += ["--disable", feat]
        argv += list(ex.get("extra_args", []))
        argv.append("-")
        return argv

    def run(self, spec: RunSpec, on_spawn=None) -> RunResult:
        refused = nested_refusal(self.ex)
        if refused:
            return refused
        prompt_file, usage_file = prepare(spec)
        env = base_env(spec, prompt_file, usage_file, self.ex)
        p = run_process(self.argv(spec), spec.prompt, spec.workdir, spec.log_dir, spec.timeout_s, env,
                        on_spawn, spec.fault_after_s,
                        spec.fault_on_change_s)
        parsed = parse_codex_jsonl(p.out)
        usage = dict(parsed["usage"])
        billing = self.ex.get("billing", "unknown")
        session = parsed["thread_id"] or spec.resume_session
        if p.faulted:
            return injected(spec, p, billing, usage, session)
        lm_file = spec.log_dir / "last-message.md"
        last = lm_file.read_text(errors="replace") if lm_file.exists() else parsed["last_message"]
        problems = "\n".join(parsed["errors"]) + "\n" + p.err[-4000:]
        if p.timed_out:
            outcome = "timeout"
        elif p.code == 0 and parsed["completed"]:
            outcome = "ok"
        elif RATE_RE.search(problems):
            outcome = "rate_limited"
        else:
            outcome = "error"
        return RunResult(outcome=outcome, exit_code=p.code,
                         summary=tail(last) if outcome == "ok" else tail(problems),
                         usage=usage, model=self.ex.get("model"), billing=billing,
                         cost_usd=price(self.ex, usage),
                         retry_after_s=parse_retry_after(problems) if outcome == "rate_limited" else None,
                         duration_s=p.duration_s, session_id=session)


# ----------------------------------------------------------------------------- claude
def parse_claude_stream(text: str, now: float | None = None) -> dict:
    """Parse 'claude -p --output-format stream-json --verbose' output."""
    now = time.time() if now is None else now
    res: dict = {"result": None, "session_id": None, "usage": {}, "cost_usd": None, "is_error": None,
                 "subtype": None, "rate_limited": False, "resets_at": None, "errors": [], "model": None}
    for line in text.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        t, st = e.get("type"), e.get("subtype")
        if e.get("session_id"):
            res["session_id"] = e["session_id"]
        if t == "system" and st == "init":
            res["model"] = e.get("model")
        elif t == "rate_limit_event":
            info = e.get("rate_limit_info") or {}
            if info.get("status") == "rejected" and not info.get("isUsingOverage"):
                res["rate_limited"] = True
                res["resets_at"] = info.get("resetsAt") or res["resets_at"]
        elif t == "system" and st == "api_retry":
            if e.get("error") == "rate_limit":
                res["errors"].append("api_retry: rate_limit")
                ul = e.get("usage_limit") or {}
                if ul.get("resets_at"):
                    res["rate_limited"] = True
                    res["resets_at"] = ul["resets_at"]
        elif t == "result":
            res["result"] = e.get("result")
            res["is_error"] = bool(e.get("is_error"))
            res["subtype"] = st
            res["cost_usd"] = e.get("total_cost_usd")
            u = e.get("usage") or {}
            res["usage"] = {
                "input_tokens": int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
                + int(u.get("cache_creation_input_tokens") or 0),
                "cached_input_tokens": int(u.get("cache_read_input_tokens") or 0),
                "output_tokens": int(u.get("output_tokens") or 0),
            }
    if res["resets_at"]:
        res["retry_after_s"] = max(float(res["resets_at"]) - now, 0.0)
    return res


class ClaudeAdapter:
    """Claude Code headless. bare="auto": use --bare only when ANTHROPIC_API_KEY is set, because --bare
    never reads OAuth/subscription logins. Without --bare, project settings, hooks and MCP servers of
    the (possibly untrusted) checkout are still kept out via --setting-sources user --strict-mcp-config."""

    def __init__(self, name: str, ex: dict):
        self.name, self.ex = name, ex

    def use_bare(self) -> bool:
        bare = self.ex.get("bare", "auto")
        if bare == "auto":
            env = {**os.environ, **{k: os.path.expandvars(str(v)) for k, v in (self.ex.get("env") or {}).items()}}
            return bool(env.get("ANTHROPIC_API_KEY"))
        return bool(bare)

    def argv(self, spec: RunSpec) -> list[str]:
        ex = self.ex
        argv = [ex.get("binary", "claude"), "-p", "--output-format", "stream-json", "--verbose",
                "--permission-mode", ex.get("permission_mode", "acceptEdits")]
        argv += ["--bare"] if self.use_bare() else ["--setting-sources", "user", "--strict-mcp-config"]
        if ex.get("model"):
            argv += ["--model", ex["model"]]
        if ex.get("allowed_tools"):
            argv += ["--allowedTools", *ex["allowed_tools"]]
        if spec.max_cost_usd is not None and ex.get("billing") == "api":
            argv += ["--max-budget-usd", f"{spec.max_cost_usd:.4f}"]
        if spec.resume_session:
            argv += ["--resume", spec.resume_session]
        argv += list(ex.get("extra_args", []))
        return argv

    def run(self, spec: RunSpec, on_spawn=None) -> RunResult:
        refused = nested_refusal(self.ex)
        if refused:
            return refused
        prompt_file, usage_file = prepare(spec)
        env = base_env(spec, prompt_file, usage_file, self.ex)
        p = run_process(self.argv(spec), spec.prompt, spec.workdir, spec.log_dir, spec.timeout_s, env,
                        on_spawn, spec.fault_after_s)
        r = parse_claude_stream(p.out)
        billing = self.ex.get("billing", "unknown")
        usage = r["usage"]
        if p.faulted:
            return injected(spec, p, billing, usage, r["session_id"])
        text = (r["result"] or "") + "\n" + "\n".join(r["errors"]) + "\n" + p.err[-3000:]
        if p.timed_out:
            outcome = "timeout"
        elif r["rate_limited"] or (r["is_error"] is not False and RATE_RE.search(text)):
            outcome = "rate_limited"
        elif p.code == 0 and r["is_error"] is False and r["subtype"] == "success":
            outcome = "ok"
        else:
            outcome = "error"
        # total_cost_usd is Claude Code's client-side estimate at Anthropic list prices: money only for api billing
        cost = None
        if billing == "api":
            cost = price(self.ex, usage) if self.ex.get("price_in") is not None else r["cost_usd"]
        if r.get("cost_usd") is not None:
            usage["claude_estimated_usd"] = r["cost_usd"]
        retry = r.get("retry_after_s")
        if outcome == "rate_limited" and retry is None:
            retry = parse_retry_after(text)
        return RunResult(outcome=outcome, exit_code=p.code,
                         summary=tail(r["result"] or "") if outcome == "ok" else tail(text),
                         usage=usage, model=r["model"] or self.ex.get("model"), billing=billing, cost_usd=cost,
                         retry_after_s=retry if outcome == "rate_limited" else None,
                         duration_s=p.duration_s, session_id=r["session_id"])


# ----------------------------------------------------------------------------- http (OpenAI-compatible)
def normalize_openai_usage(u: dict) -> dict:
    """Chat Completions (incl. DeepSeek prompt_cache_hit_tokens) or Responses usage, including Sakana Fugu
    orchestration tokens, which are billed at the normal input/output price."""
    u = u or {}
    inp = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    out = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    idet = u.get("prompt_tokens_details") or u.get("input_tokens_details") or {}
    odet = u.get("completion_tokens_details") or u.get("output_tokens_details") or {}
    cached = int(u.get("prompt_cache_hit_tokens") or idet.get("cached_tokens") or 0)
    inp += int(idet.get("orchestration_input_tokens") or 0)
    cached += int(idet.get("orchestration_input_cached_tokens") or 0)
    out += int(odet.get("orchestration_output_tokens") or 0)
    return {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
            "reasoning_tokens": int(odet.get("reasoning_tokens") or 0)}


FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.S)


def extract_code(text: str) -> str:
    """The first fenced code block of a chat reply, or the whole reply if it has none."""
    m = FENCE_RE.search(text)
    body = m.group(1) if m else text
    return body if body.endswith("\n") else body + "\n"


class HttpAdapter:
    """One OpenAI-compatible chat completion. Not a coding agent: it returns text (optionally written to
    output_file in the workdir). Cost is bounded by max_tokens, so the engine can reserve the worst case."""

    def __init__(self, name: str, ex: dict):
        self.name, self.ex = name, ex

    def run(self, spec: RunSpec, on_spawn=None) -> RunResult:
        ex = self.ex
        key = os.environ.get(ex["api_key_env"])
        billing = ex.get("billing", "api")
        if not key:
            return RunResult(outcome="error", summary=f"environment variable {ex['api_key_env']} is not set",
                             billing=billing, usage={}, cost_usd=0.0)
        body = {"model": ex["model"], "messages": [{"role": "user", "content": spec.prompt}],
                "max_tokens": int(ex["max_tokens"]), "stream": False}
        body.update(ex.get("extra_body", {}))
        req = urllib.request.Request(ex["base_url"].rstrip("/") + "/chat/completions",
                                     data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        spec.log_dir.mkdir(parents=True, exist_ok=True)
        start = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=spec.timeout_s) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")[:2000]
            (spec.log_dir / "error.txt").write_text(f"HTTP {e.code}\n{text}")
            hdr = e.headers.get("Retry-After") if e.headers else None
            outcome = "rate_limited" if e.code == 429 or RATE_RE.search(text) else "error"
            return RunResult(outcome=outcome, exit_code=e.code, summary=f"HTTP {e.code}: {tail(text, 600)}",
                             billing=billing, usage={}, model=ex["model"], cost_usd=0.0,  # rejected requests are not billed
                             retry_after_s=float(hdr) if hdr and hdr.isdigit() else parse_retry_after(text),
                             duration_s=time.monotonic() - start)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return RunResult(outcome="error", summary=f"request failed: {e}", billing=billing, usage={},
                             duration_s=time.monotonic() - start)
        dur = time.monotonic() - start
        usage = normalize_openai_usage(data.get("usage") or {})
        (spec.log_dir / "response.json").write_text(json.dumps(data, indent=1)[:200000])
        text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        if ex.get("output_file"):
            out_text = extract_code(text) if ex.get("extract_code") else text
            (Path(spec.workdir) / ex["output_file"]).write_text(out_text)
        return RunResult(outcome="ok", exit_code=0, summary=tail(text), usage=usage,
                         model=data.get("model") or ex["model"], billing=billing,
                         cost_usd=price(ex, usage), duration_s=dur)


# ----------------------------------------------------------------------------- sakana code
REJECTED_RE = re.compile(r"api error 4\d\d\b")


class SakanaAdapter:
    """Sakana Code CLI via 'sakana exec --json' (codex-schema event stream). Auth is the CLI's own login
    (~/.sakana) or SAKANA_API_KEY. Its usage events report input/cached/output but no orchestration
    tokens, so the priced cost is marked estimated (a likely lower bound) unless cost_exact = true."""

    def __init__(self, name: str, ex: dict):
        self.name, self.ex = name, ex

    def argv(self, spec: RunSpec) -> list[str]:
        ex = self.ex
        argv = [ex.get("binary", "sakana"), "exec", "--json", "-C", spec.workdir,
                "--permission-mode", ex.get("sandbox", "workspace-write"),
                "-o", str(spec.log_dir / "last-message.md")]
        if not ex.get("web_search", False):
            argv.append("--no-web-search")   # web_search/web_fetch are billed per call
        if ex.get("deny_network", False):
            argv.append("--deny-network")
        if ex.get("model"):
            argv += ["--model", ex["model"]]
        if ex.get("effort"):
            argv += ["--effort", ex["effort"]]
        argv += list(ex.get("extra_args", []))
        argv.append("-")
        return argv

    def run(self, spec: RunSpec, on_spawn=None) -> RunResult:
        refused = nested_refusal(self.ex)
        if refused:
            return refused
        prompt_file, usage_file = prepare(spec)
        env = base_env(spec, prompt_file, usage_file, self.ex)
        env.setdefault("SAKANA_DISABLE_AUTOUPDATE", "1")
        p = run_process(self.argv(spec), spec.prompt, spec.workdir, spec.log_dir, spec.timeout_s, env,
                        on_spawn, spec.fault_after_s)
        parsed = parse_codex_jsonl(p.out)
        usage = dict(parsed["usage"])
        billing = self.ex.get("billing", "api")
        if p.faulted:
            return injected(spec, p, billing, usage, parsed["thread_id"])
        lm_file = spec.log_dir / "last-message.md"
        last = lm_file.read_text(errors="replace") if lm_file.exists() else parsed["last_message"]
        problems = "\n".join(parsed["errors"]) + "\n" + p.err[-4000:]
        if p.timed_out:
            outcome = "timeout"
        elif p.code == 0 and parsed["completed"]:
            outcome = "ok"
        elif RATE_RE.search(problems):
            outcome = "rate_limited"
        else:
            outcome = "error"
        cost = price(self.ex, usage) if parsed["turns"] else None
        if not parsed["turns"] and REJECTED_RE.search(problems):
            cost = 0.0   # the API refused the request (auth, quota, 429): nothing was billed
        return RunResult(outcome=outcome, exit_code=p.code,
                         summary=tail(last) if outcome == "ok" else tail(problems),
                         usage=usage, model=self.ex.get("model") or "sakana-default", billing=billing,
                         cost_usd=cost, cost_estimated=bool(parsed["turns"]) and not self.ex.get("cost_exact", False),
                         retry_after_s=parse_retry_after(problems) if outcome == "rate_limited" else None,
                         duration_s=p.duration_s, session_id=parsed["thread_id"])


def make_adapter(name: str, ex: dict):
    kind = ex["kind"]
    if kind == "shell":
        return ShellAdapter(name, ex)
    if kind == "codex":
        return CodexAdapter(name, ex)
    if kind == "claude":
        return ClaudeAdapter(name, ex)
    if kind == "http":
        return HttpAdapter(name, ex)
    if kind == "sakana":
        return SakanaAdapter(name, ex)
    if kind == "acp":
        from .acp import AcpAdapter
        return AcpAdapter(name, ex)
    raise ValueError(f"unknown adapter kind {kind!r}")
