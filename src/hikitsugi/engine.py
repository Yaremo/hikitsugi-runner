"""Scheduler, retry/escalation policy, quota groups, budget reservations, checkout snapshots,
independent acceptance and crash recovery."""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tarfile
import threading
import time
import uuid
from pathlib import Path

from . import db, snapshot, transcript
from .adapters import RunResult, RunSpec, kill_group, make_adapter, tail, worst_case_cost
from .config import Config

ENV_BASE = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TERM", "TMPDIR", "SHELL")


def apply_env_policy(config: Config) -> None:
    """Resolve, per executor, which of hikitsugi's environment variables an agent process may see."""
    for ex in config.executors.values():
        ex["_env_inherit"] = ex.get("env_inherit", config.env_inherit)
        ex["_env_names"] = sorted(set(ENV_BASE) | set(config.env_passthrough) | set(ex.get("env_passthrough", []))
                                  | set(ex.get("env_required", []))
                                  | ({ex["api_key_env"]} if "api_key_env" in ex else set()))

FAILURE_STATUSES = ("error", "timeout", "stalled", "rejected", "abandoned")
ACTIVE = ("running", "verifying")
MAX_COOLDOWN_S = 6 * 3600
CONTEXT_LIMIT = 16000
FAULT_MARK = "[injected fault]%"


def _acceptance_paths(workdir: Path, checks: list[str]):
    for command in checks:
        for token in command.split():
            path = Path(token)
            if path.is_absolute():
                continue
            candidate = workdir / path
            try:
                resolved = candidate.resolve(strict=True)
                if not resolved.is_relative_to(workdir) or not resolved.is_file():
                    continue
            except (OSError, ValueError, RuntimeError):
                continue
            # Protect symlinks along the command path as well as the file they lead to.
            for parent in reversed((candidate, *candidate.parents)):
                if parent.is_relative_to(workdir) and parent.is_symlink():
                    alias = Path(os.path.normpath(parent))
                    if alias.is_relative_to(workdir):
                        yield alias.relative_to(workdir).as_posix()
            yield resolved.relative_to(workdir).as_posix()


class TaskNotFoundError(KeyError):
    """The requested task ID does not exist."""


class Engine:
    def __init__(self, home: Path | str, config: Config, clock=time.time, worker_id: str | None = None):
        self.home = Path(home)
        self.config = config
        apply_env_policy(config)
        self.clock = clock
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.db_path = self.home / "state.db"
        self.conn = db.connect(self.db_path)

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------ tasks
    def add_task(self, title: str, prompt: str, workdir: str | Path, executors: list[str],
                 accept: list[str] | None = None, budget_usd: float | None = None, max_attempts: int = 2,
                 timeout_s: float = 1800, priority: int = 100, lock_key: str | None = None,
                 max_deferrals: int = 20, protect: list[str] | None = None, accept_in: str = "auto",
                 *, auto_protect: bool = True) -> int:
        if not executors:
            raise ValueError("at least one executor is required")
        if accept_in not in ("auto", "pinned", "workdir"):
            raise ValueError("accept_in must be auto, pinned or workdir")
        for name in executors:
            self.config.executor(name)
        if not Path(workdir).is_dir():
            raise ValueError(f"workdir does not exist: {workdir}")  # shown by the CLI as one line
        workdir = str(Path(workdir).resolve())
        protected = dict.fromkeys(protect or [])
        if auto_protect:
            protected.update(dict.fromkeys(_acceptance_paths(Path(workdir), accept or [])))
        now = self.clock()
        with db.tx(self.conn):
            cur = self.conn.execute(
                """INSERT INTO tasks(title, prompt, workdir, lock_key, executors, accept, state, priority,
                   max_attempts, max_deferrals, budget_usd, timeout_s, created_at, updated_at, protect, accept_in)
                   VALUES(?,?,?,?,?,?,'queued',?,?,?,?,?,?,?,?,?)""",
                (title, prompt, workdir, lock_key or workdir, json.dumps(executors), json.dumps(accept or []),
                 priority, max_attempts, max_deferrals, budget_usd, timeout_s, now, now,
                 json.dumps(list(protected)), accept_in))
            tid = cur.lastrowid
            db.event(self.conn, "created", tid, at=now, executors=executors)
        return tid

    def task(self, tid: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if row is None:
            raise TaskNotFoundError(f"task {tid} not found")
        return row

    def attempt(self, aid: int) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()

    def attempts(self, tid: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM attempts WHERE task_id=? ORDER BY id", (tid,)).fetchall()

    def cancel(self, tid: int) -> bool:
        t = self.task(tid)
        if t["state"] in ("accepted", "cancelled"):
            return False
        return db.transition(self.conn, tid, t["state"], "cancelled", at=self.clock(), reason="cancelled by user")

    def gc(self, *, dry_run: bool = False) -> list[str]:
        rows = self.conn.execute(
            "SELECT id, workdir FROM tasks WHERE state IN ('accepted', 'rejected', 'cancelled') ORDER BY id"
        ).fetchall()
        tasks_by_workdir: dict[str, set[int]] = {}
        for row in rows:
            tasks_by_workdir.setdefault(row["workdir"], set()).add(row["id"])
        refs = []
        for workdir, task_ids in tasks_by_workdir.items():
            refs.extend(snapshot.gc_refs(workdir, task_ids, dry_run=dry_run))
        return sorted(refs)

    def requeue(self, tid: int, executor_index: int | None = None, reset: bool = True) -> bool:
        """Human decision to try again after needs_human / blocked_budget."""
        t = self.task(tid)
        fields: dict = {"not_before": None, "reason": "requeued by user"}
        if executor_index is not None:
            fields["exec_index"] = executor_index
        if reset:
            fields["deferrals"] = 0
        with db.tx(self.conn):
            ok = db.transition(self.conn, tid, t["state"], "queued", at=self.clock(), **fields)
            if reset:  # earlier failures stop counting toward max_attempts; they stay in history
                self.conn.execute(
                    "UPDATE attempts SET status='superseded_'||status WHERE task_id=? AND status IN (?,?,?,?)",
                    (tid, *FAILURE_STATUSES))
        return ok

    # ----------------------------------------------------------------- money
    def spent(self, tid: int | None = None, quota_key: str | None = None) -> float:
        q, args = "SELECT COALESCE(SUM(cost_usd),0) s FROM ledger WHERE 1=1", []
        if tid is not None:
            q += " AND task_id=?"
            args.append(tid)
        if quota_key is not None:
            q += " AND quota_key=?"
            args.append(quota_key)
        return float(self.conn.execute(q, args).fetchone()["s"])

    def held(self, tid: int | None = None, quota_key: str | None = None) -> float:
        q, args = "SELECT COALESCE(SUM(reserved_usd),0) s FROM attempts WHERE reservation_open=1", []
        if tid is not None:
            q += " AND task_id=?"
            args.append(tid)
        if quota_key is not None:
            q += " AND quota_key=?"
            args.append(quota_key)
        return float(self.conn.execute(q, args).fetchone()["s"])

    def reserve_for(self, name: str, prompt: str) -> float | None:
        ex = self.config.executor(name)
        if ex.get("reserve_usd") is not None:
            return float(ex["reserve_usd"])
        return worst_case_cost(ex, len(prompt))

    def _budget(self, t: sqlite3.Row, name: str, reserve: float) -> tuple[str, str | None]:
        """('ok'|'wait'|'block', reason). Spent + open reservations + this reservation must fit every cap.
        'wait' means it may fit once another attempt releases its reservation."""
        ex = self.config.executor(name)
        qk = self.config.quota_key(name)
        scopes = []
        if t["budget_usd"] is not None:
            scopes.append(("task", t["budget_usd"], {"tid": t["id"]}))
        gcap = (self.config.groups.get(qk) or {}).get("budget_usd")
        if gcap is not None:
            scopes.append((f"group {qk}", gcap, {"quota_key": qk}))
        if self.config.total_usd is not None and ex.get("billing") == "api":
            scopes.append(("global", self.config.total_usd, {}))
        for label, cap, flt in scopes:
            s, h = self.spent(**flt), self.held(**flt)
            if s >= cap:
                return "block", f"{label} budget exhausted: spent USD {s:.4f} of USD {cap:.4f}"
            if s + h + reserve > cap + 1e-12:
                if h > 0:
                    return "wait", f"{label} budget: USD {h:.4f} reserved by running attempts"
                return "block", (f"{label} budget: USD {cap - s:.4f} left, one attempt on {name} may cost "
                                 f"up to USD {reserve:.4f}")
        return "ok", None

    def _budget_reason(self, t: sqlite3.Row) -> str | None:
        name = json.loads(t["executors"])[t["exec_index"]]
        status, reason = self._budget(t, name, 0.0)
        return reason if status == "block" else None

    # -------------------------------------------------------------- executors
    def cooling_until(self, name: str) -> float:
        row = self.conn.execute("SELECT cooled_until FROM executor_state WHERE name=?",
                                (self.config.quota_key(name),)).fetchone()
        return float(row["cooled_until"] or 0) if row else 0.0

    def _cool(self, name: str, retry_after: float | None, now: float, reason: str) -> float:
        key = self.config.quota_key(name)
        row = self.conn.execute("SELECT consecutive FROM executor_state WHERE name=?", (key,)).fetchone()
        consecutive = row["consecutive"] if row else 0
        base = float(self.config.executor(name).get("cooldown_s", 900))
        wait = retry_after if retry_after is not None else min(base * (2 ** consecutive), MAX_COOLDOWN_S)
        until = now + wait
        self.conn.execute(
            """INSERT INTO executor_state(name, cooled_until, consecutive, reason) VALUES(?,?,1,?)
               ON CONFLICT(name) DO UPDATE SET cooled_until=MAX(COALESCE(executor_state.cooled_until,0), excluded.cooled_until),
               consecutive=executor_state.consecutive+1, reason=excluded.reason""",
            (key, until, reason[:300]))
        return self.cooling_until(name)

    def _executor_ok(self, name: str) -> None:
        self.conn.execute("UPDATE executor_state SET consecutive=0, cooled_until=NULL, reason=NULL "
                          "WHERE name=? AND COALESCE(cooled_until, 0) <= ?", (self.config.quota_key(name), self.clock()))

    def _failures(self, tid: int, executor: str) -> int:
        marks = ",".join("?" * len(FAILURE_STATUSES))
        q = f"SELECT COUNT(*) n FROM attempts WHERE task_id=? AND executor=? AND status IN ({marks})"
        return self.conn.execute(q, (tid, executor, *FAILURE_STATUSES)).fetchone()["n"]

    def _fault_for(self, tid: int, name: str) -> tuple[float | None, float | None]:
        f = self.config.executor(name).get("fault")
        if not f:
            return None, None
        used = self.conn.execute("SELECT COUNT(*) n FROM attempts WHERE task_id=? AND executor=? AND summary LIKE ?",
                                 (tid, name, FAULT_MARK)).fetchone()["n"]
        if used >= int(f.get("times", 1)):
            return None, None
        after = float(f["rate_limit_after_s"]) if "rate_limit_after_s" in f else None
        return after, float(f.get("retry_after_s", 60))

    def _resume_session(self, tid: int, name: str, before_aid: int) -> str | None:
        """Continue the harness session of the previous attempt if it was interrupted by a rate limit
        on this same executor (the wait-and-resume path); otherwise start fresh with the context packet."""
        if not self.config.executor(name).get("resume", True):
            return None
        row = self.conn.execute("SELECT executor, status, session_id FROM attempts WHERE task_id=? AND id<? "
                                "AND status NOT LIKE 'superseded%' ORDER BY id DESC LIMIT 1", (tid, before_aid)).fetchone()
        if row and row["status"] == "rate_limited" and row["session_id"] and row["executor"] == name:
            return row["session_id"]
        return None

    # ---------------------------------------------------------------- claim
    def claim(self) -> tuple[sqlite3.Row, int] | None:
        """Atomically pick the next runnable task and open its attempt with a budget reservation.
        Tasks sharing a lock_key (default: workdir) never run concurrently, and a checkout stays
        locked while any attempt on it is still marked running (e.g. an agent that has not exited yet)."""
        now = self.clock()
        with db.tx(self.conn):
            rows = self.conn.execute(
                """SELECT * FROM tasks WHERE state='queued' AND (not_before IS NULL OR not_before<=?)
                   AND lock_key NOT IN (SELECT lock_key FROM tasks WHERE state IN ('running','verifying'))
                   AND lock_key NOT IN (SELECT t2.lock_key FROM tasks t2 JOIN attempts a ON a.task_id=t2.id
                                        WHERE a.status='running')
                   ORDER BY priority, id""", (now,)).fetchall()
            for t in rows:
                name = json.loads(t["executors"])[t["exec_index"]]
                ex = self.config.executor(name)
                cool = self.cooling_until(name)
                if cool > now:
                    self.conn.execute("UPDATE tasks SET not_before=? WHERE id=?", (cool, t["id"]))
                    continue
                reserve = self.reserve_for(name, self.context_packet(t))
                if reserve is None:
                    if ex.get("billing") == "api" and not ex.get("allow_unbounded"):
                        db.transition(self.conn, t["id"], "queued", "blocked_budget", at=now,
                                      reason=f"executor {name} is api-billed but has no reserve_usd (and no max_tokens bound); "
                                             "set reserve_usd or allow_unbounded = true")
                        continue
                    reserve = 0.0
                status, reason = self._budget(t, name, reserve)
                if status == "block":
                    db.transition(self.conn, t["id"], "queued", "blocked_budget", at=now, reason=reason)
                    continue
                if status == "wait":
                    continue
                db.transition(self.conn, t["id"], "queued", "running", at=now, lease_owner=self.worker_id,
                              lease_expires=now + self.config.lease_s, not_before=None)
                aid = self.conn.execute(
                    """INSERT INTO attempts(task_id, executor, status, started_at, reserved_usd, reservation_open,
                       quota_key, billing) VALUES(?,?,'running',?,?,?,?,?)""",
                    (t["id"], name, now, reserve, 1 if reserve else 0, self.config.quota_key(name),
                     ex.get("billing", "unknown"))).lastrowid
                log_dir = self.home / "runs" / f"t{t['id']}-a{aid}"
                self.conn.execute("UPDATE attempts SET log_dir=? WHERE id=?", (str(log_dir), aid))
                db.event(self.conn, "attempt_started", t["id"], aid, at=now, executor=name, reserved_usd=reserve)
                if ex.get("billing") == "api" and ex.get("allow_unbounded") and not reserve:
                    db.event(self.conn, "advisory_cap", t["id"], aid, at=now,
                             note="executor cannot bound spend; caps are checked after the attempt only")
                return self.task(t["id"]), aid
        return None

    # -------------------------------------------------------------- context
    def context_packet(self, t: sqlite3.Row) -> str:
        """Handoff for whichever executor runs next: task, what earlier attempts changed in the
        checkout (diff against the baseline snapshot), why they failed, and the checks."""
        parts = [f"# Task {t['id']}: {t['title']}", "", t["prompt"].strip(), ""]
        prior = [a for a in self.attempts(t["id"]) if a["status"] not in ("running",)]
        if prior:
            parts.append("## Previous attempts (hikitsugi handoff; do not repeat the same mistake)")
            for a in prior[-4:]:
                parts.append(f"- attempt {a['id']} on {a['executor']}: {a['status']}"
                             + (f"; changed: {a['diff_stat'].splitlines()[-1].strip()}" if a["diff_stat"] else ""))
                if a["summary"]:
                    parts.append("  " + tail(a["summary"], 1200).replace("\n", "\n  "))
            parts.append("")
            last_post = next((a["post_rev"] for a in reversed(prior) if a["post_rev"]), None)
            if t["baseline_rev"] and last_post:
                try:
                    stat, patch = snapshot.diff(t["workdir"], t["baseline_rev"], last_post, limit=6000)
                except snapshot.SnapshotError:
                    stat, patch = "", ""
                if stat:
                    parts += ["## Changes already in the working tree (made by earlier attempts)",
                              "Build on these; do not revert files you did not need to change. "
                              f"The pre-task state is saved as git ref refs/hikitsugi/t{t['id']}-base.",
                              "", stat, ""]
                    if self.config.handoff in ("diff", "both"):
                        parts += [patch.rstrip(), ""]
            if self.config.handoff in ("trace", "both"):
                last = prior[-1]
                trace = transcript.render(last["log_dir"], self.config.handoff_trace_chars)
                if trace:
                    parts += [f"## Transcript tail of attempt {last['id']} on {last['executor']} "
                              "(historical; verify against the repository before relying on it)", "", trace, ""]
        accept = json.loads(t["accept"])
        if accept:
            parts.append("## Acceptance checks (run independently after you finish; all must exit 0)")
            parts += [f"- {c}" for c in accept]
        protect = json.loads(t["protect"] or "[]")
        if protect:
            parts.append("## Protected paths (any change to these rejects the attempt)")
            parts += [f"- {p}" for p in protect]
        text = "\n".join(parts)
        if len(text) <= CONTEXT_LIMIT:
            return text
        return text[:CONTEXT_LIMIT // 2] + "\n...\n" + text[-CONTEXT_LIMIT // 2:]

    # -------------------------------------------------------------- process
    def _snap(self, t: sqlite3.Row, ref: str) -> str | None:
        if not snapshot.is_git(t["workdir"]):
            return None
        try:
            return snapshot.snapshot(t["workdir"], ref)
        except snapshot.SnapshotError as e:
            with db.tx(self.conn):
                db.event(self.conn, "snapshot_failed", t["id"], at=self.clock(), ref=ref, error=str(e)[:300])
            return None

    def process(self, t: sqlite3.Row, aid: int) -> str:
        tid = t["id"]
        a = self.attempt(aid)
        name = a["executor"]
        ex = self.config.executor(name)
        log_dir = Path(a["log_dir"])
        log_dir.mkdir(parents=True, exist_ok=True)
        packet = self.context_packet(t)
        (log_dir / "context.md").write_text(packet)
        hb = Heartbeat(self.db_path, tid, self.worker_id, self.config.lease_s)
        hb.start()

        def on_spawn(pid: int) -> None:
            hb.pid = pid
            with db.tx(self.conn):
                self.conn.execute("UPDATE attempts SET pid=? WHERE id=?", (pid, aid))
            ident = proc_identity(pid)
            if ident is not None:
                ident["attempt_id"] = aid
                try:
                    (log_dir / "proc.json").write_text(json.dumps(ident))
                except OSError:
                    pass

        try:
            if not t["baseline_rev"]:
                base = self._snap(t, f"t{tid}-base")
                if base:
                    with db.tx(self.conn):
                        self.conn.execute("UPDATE tasks SET baseline_rev=? WHERE id=?", (base, tid))
            pre = self._snap(t, f"t{tid}-a{aid}-pre")
            with db.tx(self.conn):
                self.conn.execute("UPDATE attempts SET pre_rev=? WHERE id=?", (pre, aid))
            fault_after, fault_retry = self._fault_for(tid, name)
            f = self.config.executor(name).get("fault") or {}
            fault_change = (float(f.get("after_first_change_s", 0)) if (fault_after is not None or fault_retry is not None)
                            and "after_first_change_s" in f else None)
            resume = self._resume_session(tid, name, aid)
            try:
                spec = RunSpec(tid, aid, packet, t["workdir"], log_dir, float(t["timeout_s"]),
                               resume_session=resume, max_cost_usd=a["reserved_usd"] or None,
                               fault_after_s=fault_after, fault_retry_after_s=fault_retry,
                               fault_on_change_s=fault_change)
                result = make_adapter(name, ex).run(spec, on_spawn=on_spawn)
            except Exception as e:  # adapter bug: record it, never lose the task
                result = RunResult(outcome="error", summary=f"adapter raised {e!r}", billing=ex.get("billing", "unknown"))
            post = self._snap(self.task(tid), f"t{tid}-a{aid}-post") if pre else None
            return self._finish(tid, aid, name, result, pre, post)
        finally:
            hb.stop()

    def _record_usage(self, tid: int, aid: int, name: str, r: RunResult, now: float) -> None:
        a = self.attempt(aid)
        u = r.usage or {}
        cost, estimated = r.cost_usd, int(bool(r.cost_estimated))
        if cost is None and r.billing == "api" and a["reserved_usd"]:
            cost, estimated = a["reserved_usd"], 1   # unknown actual: charge the reservation, never zero
        self.conn.execute(
            """INSERT OR IGNORE INTO ledger(attempt_id, task_id, executor, model, billing, input_tokens,
               cached_input_tokens, output_tokens, reasoning_tokens, cost_usd, duration_s, at, estimated, quota_key)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (aid, tid, name, r.model, r.billing, u.get("input_tokens"), u.get("cached_input_tokens"),
             u.get("output_tokens"), u.get("reasoning_tokens"), cost, round(r.duration_s, 3), now, estimated,
             self.config.quota_key(name)))
        self.conn.execute("UPDATE attempts SET reservation_open=0 WHERE id=?", (aid,))
        if cost is not None and a["reserved_usd"] and cost > a["reserved_usd"] + 1e-9:
            db.event(self.conn, "reservation_overrun", tid, aid, at=now, reserved=a["reserved_usd"], actual=cost)

    def _finish(self, tid: int, aid: int, name: str, r: RunResult, pre: str | None = None,
                post: str | None = None) -> str:
        now = self.clock()
        stat = None
        log_dir = Path(self.attempt(aid)["log_dir"] or ".")
        if pre and post:
            try:
                stat, patch = snapshot.diff(self.task(tid)["workdir"], pre, post, limit=200000)
                (log_dir / "diff.patch").write_text(patch)
            except snapshot.SnapshotError:
                stat = None
        with db.tx(self.conn):
            self._record_usage(tid, aid, name, r, now)
            self.conn.execute("UPDATE attempts SET post_rev=?, diff_stat=?, session_id=? WHERE id=?",
                              (post, stat, r.session_id, aid))
            t = self.task(tid)
            if t["state"] == "cancelled":
                self.conn.execute("UPDATE attempts SET status='cancelled', ended_at=?, exit_code=?, summary=? WHERE id=?",
                                  (now, r.exit_code, r.summary, aid))
                return "cancelled"
            if t["state"] != "running" or t["lease_owner"] != self.worker_id:
                self.conn.execute("UPDATE attempts SET status='abandoned', ended_at=?, exit_code=?, summary=? WHERE id=?",
                                  (now, r.exit_code, "lease lost before finish; " + r.summary, aid))
                db.event(self.conn, "lease_lost", tid, aid, at=now)
                return "lease_lost"
            status = {"ok": "ok", "rate_limited": "rate_limited", "timeout": "timeout", "stalled": "stalled"}.get(r.outcome, "error")
            self.conn.execute("UPDATE attempts SET status=?, ended_at=?, exit_code=?, summary=? WHERE id=?",
                              (status, now, r.exit_code, r.summary, aid))
            db.event(self.conn, "attempt_finished", tid, aid, at=now, outcome=r.outcome,
                     cost_usd=r.cost_usd, duration_s=round(r.duration_s, 3), session=r.session_id)
            if r.outcome == "rate_limited":
                return self._on_rate_limit(t, name, r, now)
            # An agent that stalled or timed out may already have done the work: verify what it left,
            # but only when there are acceptance checks (without them nothing shows the work is done).
            salvage = (r.outcome in ("stalled", "timeout") and bool(json.loads(t["accept"]))
                       and self._changed_since_pre(t, pre, post))
            if r.outcome != "ok" and not salvage:
                return self._after_failure(t, now)
            if r.outcome == "ok":
                self._executor_ok(name)
            db.transition(self.conn, tid, "running", "verifying", at=now)
        return self._verify(tid, aid, stopped=r.outcome if salvage else None)

    @staticmethod
    def _changed_since_pre(t, pre, post) -> bool:
        """True when the attempt left a git snapshot that differs from its start (needed before salvaging)."""
        if not pre or not post or pre == post:
            return False
        try:
            return bool(snapshot.changed_files(t["workdir"], pre, post))
        except snapshot.SnapshotError:
            return False

    def _verify(self, tid: int, aid: int, stopped: str | None = None) -> str:
        """Independent acceptance: protected-path check, then deterministic commands run by hikitsugi
        (not by the agent) against a pinned copy of the attempt's snapshot when available."""
        t = self.task(tid)
        a = self.attempt(aid)
        checks = json.loads(t["accept"])
        log_dir = Path(a["log_dir"])
        failed = None
        violations: list[str] = []
        protect = json.loads(t["protect"] or "[]")
        if protect and a["pre_rev"] and a["post_rev"] and t["baseline_rev"]:
            changed = snapshot.changed_files(t["workdir"], t["baseline_rev"], a["post_rev"])
            violations = snapshot.protected_violations(changed, protect)
            prefix = snapshot.prefix(t["workdir"])
            if prefix:
                local_paths = [path.removeprefix(prefix) for path in changed if path.startswith(prefix)]
                local_hits = snapshot.protected_violations(local_paths, protect)
                violations = list(dict.fromkeys([*violations, *(prefix + path for path in local_hits)]))
        mode = t["accept_in"]
        pinned_dir = None
        where = t["workdir"]
        if checks and not violations and (mode == "pinned" or (mode == "auto" and a["post_rev"])):
            if not a["post_rev"]:
                failed = ("(pinned copy)", None, "accept_in=pinned but the workdir is not a git checkout")
            else:
                pinned_dir = log_dir / "pinned"
                try:
                    where = snapshot.pinned_copy(t["workdir"], a["post_rev"], str(pinned_dir))
                except (snapshot.SnapshotError, OSError, tarfile.TarError) as e:
                    failed = ("(pinned copy)", None, f"could not build the pinned copy for verification: {e}")
        env = {**os.environ, "HIKITSUGI_DEPTH": "99"}  # checks may not spawn agents
        with (log_dir / "accept.log").open("w") as log:
            log.write(f"# checks run in {where} (accept_in={mode}, rev={a['post_rev']})\n")
            if violations:
                failed = ("protected paths", None, "modified: " + ", ".join(violations[:20]))
                log.write(f"protected paths modified: {violations}\n")
            for cmd in ([] if failed else checks):
                try:
                    p = subprocess.run(cmd, shell=True, cwd=where, capture_output=True, text=True,
                                       timeout=self.config.accept_timeout_s, env=env)
                    code, out = p.returncode, (p.stdout + p.stderr)
                except subprocess.TimeoutExpired:
                    code, out = None, f"timed out after {self.config.accept_timeout_s}s"
                log.write(f"$ {cmd}\n{out}\n[exit {code}]\n")
                if code != 0:
                    failed = (cmd, code, out)
                    break
        if pinned_dir is not None:
            shutil.rmtree(pinned_dir, ignore_errors=True)
        now = self.clock()
        with db.tx(self.conn):
            t = self.task(tid)
            latest = self.conn.execute("SELECT MAX(id) m FROM attempts WHERE task_id=?", (tid,)).fetchone()["m"]
            if t["state"] != "verifying" or t["lease_owner"] != self.worker_id or latest != aid:
                self.conn.execute("UPDATE attempts SET status='abandoned', summary='lost ownership during verification' "
                                  "WHERE id=? AND status='ok'", (aid,))
                db.event(self.conn, "stale_verification_discarded", tid, aid, at=now)
                return "lease_lost"
            if failed is None:
                self.conn.execute("UPDATE attempts SET status='accepted' WHERE id=?", (aid,))
                reason = None if checks else "accepted WITHOUT acceptance checks (unverified)"
                if stopped:
                    reason = f"accepted after the agent stopped ({stopped}): the acceptance checks passed on the work it left"
                db.transition(self.conn, tid, "verifying", "accepted", at=now, reason=reason, lease_owner=None)
                db.event(self.conn, "accepted", tid, aid, at=now, rev=a["post_rev"], where=mode if a["post_rev"] else "workdir")
                return "accepted"
            cmd, code, out = failed
            summary = f"acceptance check failed: {cmd} (exit {code})\n{tail(out, 1200)}"
            self.conn.execute("UPDATE attempts SET status='rejected', summary=? WHERE id=?", (summary, aid))
            db.event(self.conn, "rejected", tid, aid, at=now, check=cmd, exit=code)
            if stopped:  # keep why the agent stopped visible next to the failed check
                self.conn.execute("UPDATE attempts SET summary=? WHERE id=?",
                                  (f"agent {stopped}; " + summary, aid))
            return self._after_failure(self.task(tid), now)

    def _after_failure(self, t: sqlite3.Row, now: float) -> str:
        """Retry on the same executor (capped, with backoff), then escalate along the chain,
        then stop and ask a human. Every branch is bounded."""
        tid, state = t["id"], t["state"]
        chain = json.loads(t["executors"])
        name = chain[t["exec_index"]]
        reason = self._budget_reason(t)
        if reason:
            db.transition(self.conn, tid, state, "blocked_budget", at=now, reason=reason, lease_owner=None)
            return "blocked_budget"
        failures = self._failures(tid, name)
        if failures < t["max_attempts"]:
            delay = min(self.config.retry_backoff_s * (2 ** max(failures - 1, 0)), self.config.retry_backoff_cap_s)
            db.transition(self.conn, tid, state, "queued", at=now, not_before=now + delay, lease_owner=None,
                          reason=f"retry {failures + 1}/{t['max_attempts']} on {name}")
            return "retry"
        if t["exec_index"] + 1 < len(chain):
            nxt = chain[t["exec_index"] + 1]
            db.transition(self.conn, tid, state, "queued", at=now, exec_index=t["exec_index"] + 1, not_before=None,
                          lease_owner=None, reason=f"escalated {name} -> {nxt} after {failures} failures")
            db.event(self.conn, "escalated", tid, at=now, frm=name, to=nxt)
            return "escalated"
        last = self.conn.execute("SELECT status, summary FROM attempts WHERE task_id=? ORDER BY id DESC LIMIT 1",
                                 (tid,)).fetchone()
        cause = ""
        if last is not None and last["status"] == "rejected":
            cause = "; last attempt: the agent finished but " + (last["summary"] or "an acceptance check failed").splitlines()[0]
        elif last is not None and last["status"] in ("error", "timeout"):
            cause = f"; last attempt: agent {last['status']}: " + (last["summary"] or "").splitlines()[0][:120] if last["summary"] else f"; last attempt: agent {last['status']}"
        db.transition(self.conn, tid, state, "needs_human", at=now, lease_owner=None,
                      reason=(cause[2:] + f"; all executors exhausted ({', '.join(chain)}), {name} failed {failures}x")
                      if cause else f"all executors exhausted ({', '.join(chain)}); last: {name} failed {failures}x")
        return "needs_human"

    def _on_rate_limit(self, t: sqlite3.Row, name: str, r: RunResult, now: float) -> str:
        """Rate limits are not failures. Cool the executor's quota group down, hand the task to an
        executor outside that group if one is available, otherwise defer until the cooldown ends."""
        tid = t["id"]
        until = self._cool(name, r.retry_after_s, now, tail(r.summary, 200))
        deferrals = t["deferrals"] + 1
        self.conn.execute("UPDATE tasks SET deferrals=? WHERE id=?", (deferrals, tid))
        if deferrals > t["max_deferrals"]:
            db.transition(self.conn, tid, "running", "needs_human", at=now, lease_owner=None,
                          reason=f"rate limited {deferrals} times; giving up")
            return "needs_human"
        chain = json.loads(t["executors"])
        order = list(range(t["exec_index"] + 1, len(chain))) + list(range(0, t["exec_index"]))
        for i in order:
            alt = chain[i]
            if (alt != name and self.cooling_until(alt) <= now and self._failures(tid, alt) < t["max_attempts"]):
                db.transition(self.conn, tid, "running", "queued", at=now, exec_index=i, not_before=None,
                              lease_owner=None, reason=f"{name} rate limited; handed off to {alt}")
                db.event(self.conn, "handoff", tid, at=now, frm=name, to=alt, cooled_until=until)
                return "handoff"
        wake = min(max(self.cooling_until(c), now) for c in chain)
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(wake))
        db.transition(self.conn, tid, "running", "queued", at=now, not_before=wake, lease_owner=None,
                      reason=f"{name} rate limited; deferred until {when}")
        return "deferred"

    # ------------------------------------------------------------- recovery
    def recover(self, force: bool = False) -> list[int]:
        """Requeue tasks whose worker died (lease expired). Orphaned agent processes are terminated
        only when provably ours; otherwise the task is quarantined. Open reservations of api-billed
        attempts become estimated ledger charges, because the money may already be spent."""
        now = self.clock()
        recovered = []
        rows = self.conn.execute(
            "SELECT id FROM tasks WHERE state IN ('running','verifying') AND (? OR lease_expires < ?)",
            (1 if force else 0, now)).fetchall()
        for row in rows:
            with db.tx(self.conn):
                t = self.task(row["id"])
                if t["state"] not in ACTIVE or (not force and (t["lease_expires"] or 0) >= now):
                    continue
                quarantine = []
                for a in self.conn.execute("SELECT * FROM attempts WHERE task_id=? AND status IN ('running','ok')",
                                           (t["id"],)).fetchall():
                    orphan = terminate_orphan(a["pid"], a["id"], a["log_dir"]) if a["pid"] else "gone"
                    self.conn.execute("UPDATE attempts SET status='abandoned', ended_at=?, summary=? WHERE id=?",
                                      (now, f"worker {t['lease_owner']} lost its lease; orphan {orphan}", a["id"]))
                    if a["reservation_open"]:
                        self._record_usage(t["id"], a["id"], a["executor"],
                                           RunResult(outcome="error", billing=a["billing"] or "unknown"), now)
                    db.event(self.conn, "recovered", t["id"], a["id"], at=now, worker=t["lease_owner"], orphan=orphan)
                    if orphan == "alive_unverified":
                        quarantine.append(a["pid"])
                if quarantine:
                    db.transition(self.conn, t["id"], t["state"], "needs_human", at=now, lease_owner=None,
                                  reason=f"quarantined: agent pid(s) {quarantine} may still be writing to {t['workdir']}; "
                                         "stop them, check the checkout, then 'hikitsugi retry'")
                else:
                    self._after_failure(t, now)
                recovered.append(t["id"])
        return recovered

    # ------------------------------------------------------------------ loop
    def run(self, until_idle: bool = True, max_tasks: int | None = None, wait: bool = False,
            max_wait_s: float = 3600, log=None) -> int:
        """Process tasks. Returns how many attempts were made."""
        done = 0
        self.recover()
        while max_tasks is None or done < max_tasks:
            claimed = self.claim()
            if claimed is None:
                if self.recover():
                    continue
                if not wait:
                    break
                nb = self.conn.execute(
                    """SELECT MIN(w) m FROM (SELECT MIN(not_before) w FROM tasks WHERE state='queued'
                       UNION ALL SELECT MIN(lease_expires) FROM tasks WHERE state IN ('running','verifying'))""").fetchone()["m"]
                if nb is None:
                    queued = self.conn.execute("SELECT COUNT(*) n FROM tasks WHERE state='queued'").fetchone()["n"]
                    if not queued:
                        break
                    nb = self.clock() + 1
                time.sleep(min(max(nb - self.clock(), 0.2), max_wait_s))
                continue
            t, aid = claimed
            outcome = self.process(t, aid)
            done += 1
            if log:
                log(f"task {t['id']} [{self.attempt(aid)['executor']}] -> {outcome}")
            if not until_idle:
                break
        return done


class Heartbeat(threading.Thread):
    """Renews the task lease while an agent runs and while it is verified; kills the agent if the task is cancelled."""

    def __init__(self, db_path: Path, tid: int, worker: str, lease_s: float):
        super().__init__(daemon=True)
        self.db_path, self.tid, self.worker, self.lease_s = db_path, tid, worker, lease_s
        self.pid: int | None = None
        self._halt = threading.Event()

    def run(self) -> None:
        conn = db.connect(self.db_path)
        try:
            while not self._halt.wait(max(self.lease_s / 3, 0.2)):
                with db.tx(conn):
                    cur = conn.execute(
                        "UPDATE tasks SET lease_expires=? WHERE id=? AND lease_owner=? AND state IN ('running','verifying')",
                        (time.time() + self.lease_s, self.tid, self.worker))
                    state = conn.execute("SELECT state FROM tasks WHERE id=?", (self.tid,)).fetchone()["state"]
                if cur.rowcount == 0 and state == "cancelled" and self.pid:
                    kill_group(self.pid)
                    return
        finally:
            conn.close()

    def stop(self) -> None:
        self._halt.set()
        self.join(timeout=5)


def proc_identity(pid: int) -> dict | None:
    """Snapshot a process's kernel identity (pgid, uid, start time) via POSIX ps.
    Used as a non-/proc ownership proof (e.g. macOS) when paired with the record saved at spawn."""
    try:
        r = subprocess.run(
            ["ps", "-p", str(pid), "-o", "pgid=,uid=,lstart="],
            capture_output=True, text=True, timeout=2,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    line = r.stdout.strip()
    if not line:
        return None
    parts = line.split(None, 2)
    if len(parts) < 3:
        return None
    try:
        pgid, uid = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    lstart = parts[2].strip()
    if not lstart:
        return None
    return {"pid": pid, "pgid": pgid, "uid": uid, "lstart": lstart}


def _verify_orphan_via_proc_record(pid: int, attempt_id: int, log_dir: str | Path | None) -> str:
    """Verify ownership without /proc by matching live ps (pgid, uid, lstart) against proc.json."""
    if not log_dir:
        return "alive_unverified"
    rec_path = Path(log_dir) / "proc.json"
    try:
        rec = json.loads(rec_path.read_text())
    except (OSError, ValueError):
        return "alive_unverified"
    if (rec.get("pid") != pid or rec.get("attempt_id") != attempt_id
            or rec.get("pgid") != pid or rec.get("uid") != os.getuid() or not rec.get("lstart")):
        return "alive_unverified"
    cur = proc_identity(pid)
    if cur is None:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return "gone"
        except PermissionError:
            return "not_ours"
        return "alive_unverified"
    if (cur["pgid"] == rec["pgid"] and cur["uid"] == rec["uid"]
            and cur["lstart"] == rec["lstart"]):
        kill_group(pid)
        return "killed"
    return "not_ours"


def terminate_orphan(pid: int, attempt_id: int, log_dir: str | Path | None = None) -> str:
    """Deal with an agent process group left behind by a dead worker.

    Returns "gone", "killed" (proved ours via /proc or spawn-time ps identity and terminated),
    "not_ours" (pid reused) or "alive_unverified" (alive but ownership unprovable: caller quarantines)."""
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "not_ours"
    try:
        data = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return _verify_orphan_via_proc_record(pid, attempt_id, log_dir)
    if f"HIKITSUGI_ATTEMPT={attempt_id}".encode() not in data.split(b"\0"):
        return "not_ours"
    kill_group(pid)
    return "killed"
