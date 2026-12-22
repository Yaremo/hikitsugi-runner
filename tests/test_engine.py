from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import unittest
from datetime import UTC, datetime
from pathlib import Path

from helpers import Case, SRC
from hikitsugi.engine import Engine
from hikitsugi import db
from hikitsugi.adapters import parse_codex_jsonl, parse_retry_after, CodexAdapter, RunSpec


class StateMachine(Case):
    def test_transition_is_idempotent_and_guarded(self):
        eng = self.engine({"a": [{"do": "ok"}]})
        tid = eng.add_task("t", "p", self.work, ["a"])
        self.assertTrue(db.transition(eng.conn, tid, "queued", "running"))
        self.assertFalse(db.transition(eng.conn, tid, "queued", "running"))  # replay = no-op
        with self.assertRaises(db.TransitionError):
            db.transition(eng.conn, tid, "queued", "accepted")  # illegal edge
        with self.assertRaises(db.TransitionError):
            db.transition(eng.conn, tid, "verifying", "accepted")  # wrong current state
        self.assertEqual(eng.task(tid)["version"], 1)


class HappyPathAndAcceptance(Case):
    def test_accepted_only_after_independent_check(self):
        eng = self.engine({"a": [{"do": "ok", "write": {"out.txt": "hi"}, "cost_usd": 0.01}]})
        tid = eng.add_task("t", "write out.txt", self.work, ["a"], accept=["test -f out.txt"])
        eng.run()
        t = eng.task(tid)
        self.assertEqual(t["state"], "accepted")
        self.assertIsNone(t["reason"])
        self.assertAlmostEqual(eng.spent(tid), 0.01)
        self.assertEqual(self.statuses(eng, tid), ["accepted"])

    def test_no_checks_is_marked_unverified(self):
        eng = self.engine({"a": [{"do": "ok"}]})
        tid = eng.add_task("t", "p", self.work, ["a"])
        eng.run()
        self.assertIn("unverified", eng.task(tid)["reason"])

    def test_rejection_feeds_next_attempt(self):
        rec = self.tmp / "prompts.txt"
        eng = self.engine({"a": [{"do": "ok", "record_prompt": str(rec)},
                                 {"do": "ok", "record_prompt": str(rec), "write": {"out.txt": "x"}}]})
        tid = eng.add_task("t", "make out.txt", self.work, ["a"], accept=["test -f out.txt"])
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "accepted")
        self.assertEqual(self.statuses(eng, tid), ["rejected", "accepted"])
        second = rec.read_text().split("=====")[1]
        self.assertIn("acceptance check failed: test -f out.txt", second)


class RetryAndEscalation(Case):
    def test_retry_cap_then_escalate(self):
        eng = self.engine({"cheap": [{"do": "fail"}], "strong": [{"do": "ok"}]})
        tid = eng.add_task("t", "p", self.work, ["cheap", "strong"], accept=["true"], max_attempts=2)
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "accepted")
        self.assertEqual([(a["executor"], a["status"]) for a in eng.attempts(tid)],
                         [("cheap", "error"), ("cheap", "error"), ("strong", "accepted")])
        kinds = [e["kind"] for e in eng.conn.execute("SELECT kind FROM events WHERE task_id=?", (tid,))]
        self.assertIn("escalated", kinds)

    def test_chain_exhausted_needs_human(self):
        eng = self.engine({"a": [{"do": "fail"}], "b": [{"do": "fail"}]})
        tid = eng.add_task("t", "p", self.work, ["a", "b"], max_attempts=1)
        eng.run()
        t = eng.task(tid)
        self.assertEqual(t["state"], "needs_human")
        self.assertIn("exhausted", t["reason"])
        self.assertEqual(len(eng.attempts(tid)), 2)

    def test_backoff_delays_retry(self):
        eng = Engine(self.home, self.config({"a": [{"do": "fail"}, {"do": "ok"}]}, retry_backoff_s=30), clock=self.clock)
        tid = eng.add_task("t", "p", self.work, ["a"], accept=["true"])
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "queued")
        self.assertEqual(eng.run(), 0)  # still backing off
        self.clock.advance(31)
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "accepted")

    def test_timeout_counts_as_failure(self):
        eng = self.engine({"a": [{"do": "sleep", "seconds": 30}], "b": [{"do": "ok"}]})
        tid = eng.add_task("t", "p", self.work, ["a", "b"], accept=["true"], max_attempts=1, timeout_s=1)
        eng.run()
        self.assertEqual([a["status"] for a in eng.attempts(tid)], ["timeout", "accepted"])


class RateLimits(Case):
    def test_rate_limit_hands_off_without_counting_failure(self):
        eng = self.engine({"a": [{"do": "rate_limit", "retry_after": 120}], "b": [{"do": "ok"}]})
        tid = eng.add_task("t", "p", self.work, ["a", "b"], accept=["true"], max_attempts=1)
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "accepted")
        self.assertEqual(self.statuses(eng, tid), ["rate_limited", "accepted"])
        self.assertAlmostEqual(eng.cooling_until("a") - self.clock(), 120, delta=1)

    def test_single_executor_defers_until_cooldown(self):
        eng = self.engine({"a": [{"do": "rate_limit", "retry_after": 300}, {"do": "ok"}]})
        tid = eng.add_task("t", "p", self.work, ["a"], accept=["true"])
        eng.run()
        t = eng.task(tid)
        self.assertEqual(t["state"], "queued")
        self.assertIn("deferred", t["reason"])
        self.assertEqual(eng.run(), 0)
        self.clock.advance(301)
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "accepted")

    def test_cooldown_blocks_other_tasks_on_same_executor(self):
        eng = self.engine({"a": [{"do": "rate_limit", "retry_after": 300}, {"do": "ok"}]})
        t1 = eng.add_task("t1", "p", self.work / "1", ["a"])
        t2 = eng.add_task("t2", "p", self.work / "2", ["a"])
        eng.run()
        self.assertEqual(len(eng.attempts(t1)) + len(eng.attempts(t2)), 1)  # second task never hammered the limit

    def test_deferral_cap(self):
        eng = self.engine({"a": [{"do": "rate_limit", "retry_after": 1}]})
        tid = eng.add_task("t", "p", self.work, ["a"], max_deferrals=2)
        for _ in range(4):
            eng.run()
            self.clock.advance(2)
        self.assertEqual(eng.task(tid)["state"], "needs_human")
        self.assertEqual(len(eng.attempts(tid)), 3)


class Budgets(Case):
    def test_task_budget_stops_retries(self):
        eng = self.engine({"a": [{"do": "fail", "cost_usd": 0.03}]}, billing="api", reserve_usd=0.03)
        tid = eng.add_task("t", "p", self.work, ["a"], budget_usd=0.07, max_attempts=5)
        eng.run()
        t = eng.task(tid)
        self.assertEqual(t["state"], "blocked_budget")
        self.assertEqual(len(eng.attempts(tid)), 2)  # a third attempt could overshoot 0.07, so it never starts
        self.assertIn("may cost up to", t["reason"])
        self.assertLessEqual(eng.spent(tid), 0.07)

    def test_global_budget_blocks_new_api_work(self):
        eng = self.engine({"a": [{"do": "ok", "cost_usd": 0.2}]}, total_usd=0.15, billing="api", reserve_usd=0.1)
        t1 = eng.add_task("t1", "p", self.work / "1", ["a"])
        t2 = eng.add_task("t2", "p", self.work / "2", ["a"])
        eng.run()
        self.assertEqual(eng.task(t1)["state"], "accepted")
        self.assertEqual(eng.task(t2)["state"], "blocked_budget")
        self.assertEqual(len(eng.attempts(t2)), 0)

    def test_ledger_write_is_idempotent(self):
        eng = self.engine({"a": [{"do": "ok", "cost_usd": 0.01}]}, billing="api", reserve_usd=0.05)
        tid = eng.add_task("t", "p", self.work, ["a"])
        eng.run()
        aid = eng.attempts(tid)[0]["id"]
        from hikitsugi.adapters import RunResult
        with db.tx(eng.conn):
            eng._record_usage(tid, aid, "a", RunResult(outcome="ok", cost_usd=0.01, billing="api"), 0)
        self.assertAlmostEqual(eng.spent(), 0.01)


class Concurrency(Case):
    def test_only_one_worker_claims_a_task(self):
        cfg = self.config({"a": [{"do": "ok"}]})
        from hikitsugi.engine import Engine
        e0 = Engine(self.home, cfg)
        e0.add_task("t", "p", self.work, ["a"])
        claims, barrier = [], threading.Barrier(8)

        def worker(i):
            e = Engine(self.home, cfg, worker_id=f"w{i}")
            barrier.wait()
            claims.append(e.claim() is not None)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(claims), 1)

    def test_same_workdir_is_serialized(self):
        eng = self.engine({"a": [{"do": "ok"}]})
        eng.add_task("t1", "p", self.work, ["a"])
        eng.add_task("t2", "p", self.work, ["a"])
        eng.add_task("t3", "p", self.work / "other", ["a"])
        first = eng.claim()
        second = eng.claim()
        self.assertEqual(first[0]["title"], "t1")
        self.assertEqual(second[0]["title"], "t3")  # t2 shares t1's checkout
        self.assertIsNone(eng.claim())


class CrashRecovery(Case):
    def test_kill_worker_mid_run_then_resume(self):
        steps = [{"do": "sleep", "seconds": 60}, {"do": "ok", "write": {"done.txt": "1"}}]
        cfg_path = self.home / "config.toml"
        self.home.mkdir(parents=True)
        plan = self.plan("a", steps)
        cfg_path.write_text(
            '[run]\nretry_backoff_s = 0\nlease_s = 1\n[executors.a]\nkind = "shell"\nbilling = "local"\n'
            f'command = [{json.dumps(sys.executable)}, "-m", "hikitsugi.fake_agent", {json.dumps(str(plan))}]\n'
            f'env = {{ PYTHONPATH = {json.dumps(str(SRC))} }}\n')
        from hikitsugi import config as cfgmod
        from hikitsugi.engine import Engine
        eng = Engine(self.home, cfgmod.load(cfg_path))
        tid = eng.add_task("t", "p", self.work, ["a"], accept=["test -f done.txt"], max_attempts=3)
        worker = subprocess.Popen([sys.executable, "-m", "hikitsugi", "--home", str(self.home), "run", "--once"],
                                  env={**os.environ, "PYTHONPATH": str(SRC)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pid = None
        for _ in range(100):
            row = eng.conn.execute("SELECT pid FROM attempts WHERE task_id=?", (tid,)).fetchone()
            if row and row["pid"]:
                pid = row["pid"]
                break
            time.sleep(0.1)
        self.assertIsNotNone(pid, "agent never started")
        worker.send_signal(signal.SIGKILL)  # crash the worker, not the agent
        worker.wait()
        os.kill(pid, 0)  # the agent is now an orphan and still alive
        self.assertEqual(eng.task(tid)["state"], "running")
        time.sleep(1.5)  # lease (1s) expires
        self.assertEqual(eng.recover(), [tid])
        time.sleep(0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)  # orphan was identified via /proc and killed
        self.assertEqual(eng.task(tid)["state"], "queued")
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "accepted")
        self.assertEqual(self.statuses(eng, tid), ["abandoned", "accepted"])


    def test_cancel_kills_running_agent(self):
        eng = self.engine({"a": [{"do": "sleep", "seconds": 60}]}, lease_s=0.6)
        tid = eng.add_task("t", "p", self.work, ["a"])
        th = threading.Thread(target=eng.run)
        th.start()
        other = Engine(self.home, eng.config)
        for _ in range(100):
            if other.attempts(tid) and other.attempts(tid)[0]["pid"]:
                break
            time.sleep(0.1)
        self.assertTrue(other.cancel(tid))
        th.join(timeout=10)
        self.assertFalse(th.is_alive())
        self.assertEqual(eng.task(tid)["state"], "cancelled")
        self.assertEqual(self.statuses(eng, tid), ["cancelled"])


class CodexParsing(Case):
    FIXTURE_OK = "\n".join([
        '{"type":"thread.started","thread_id":"t-1"}', '{"type":"turn.started"}',
        '{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"OK"}}',
        '{"type":"turn.completed","usage":{"input_tokens":12241,"cached_input_tokens":9472,"output_tokens":12,"reasoning_output_tokens":0}}'])

    def test_parse_usage_from_real_shape(self):
        p = parse_codex_jsonl(self.FIXTURE_OK)
        self.assertEqual(p["usage"]["input_tokens"], 12241)
        self.assertEqual(p["usage"]["cached_input_tokens"], 9472)
        self.assertEqual(p["last_message"], "OK")
        self.assertEqual(p["thread_id"], "t-1")

    def test_retry_after_parsing(self):
        self.assertEqual(parse_retry_after("rate limit, try again in 90 seconds"), 90)
        self.assertEqual(parse_retry_after("You've hit your usage limit. Try again in 2 hours."), 7200)
        self.assertIsNone(parse_retry_after("unrelated"))

    def test_codex_rate_limit_classified(self):
        fake = self.tmp / "codex"
        fake.write_text("#!/bin/sh\ncat >/dev/null\necho '{\"type\":\"error\",\"message\":\"You have hit your usage limit. Try again in 15 minutes.\"}'\nexit 1\n")
        fake.chmod(0o755)
        ad = CodexAdapter("cx", {"kind": "codex", "binary": str(fake), "billing": "subscription"})
        r = ad.run(RunSpec(1, 1, "p", str(self.work), self.tmp / "log", 10))
        self.assertEqual(r.outcome, "rate_limited")
        self.assertEqual(r.retry_after_s, 900)

    def test_codex_nesting_refused(self):
        os.environ["HIKITSUGI_DEPTH"] = "1"
        try:
            r = CodexAdapter("cx", {"kind": "codex", "billing": "subscription"}).run(
                RunSpec(1, 1, "p", str(self.work), self.tmp / "log", 10))
        finally:
            os.environ.pop("HIKITSUGI_DEPTH")
        self.assertEqual(r.outcome, "error")
        self.assertIn("nested", r.summary)


class CLI(Case):
    def test_add_auto_protect_and_show(self):
        def run(*args):
            return subprocess.run([sys.executable, "-m", "hikitsugi", "--home", str(self.home), *args],
                                  cwd=self.work, capture_output=True, text=True, check=True).stdout

        run("init")
        (self.work / "check.sh").touch()
        add = ("add", "check", "--prompt", "say hi", "-x", "fake",
               "--accept", "sh check.sh", "--protect", "manual/", "--json")
        enabled = str(json.loads(run(*add))["id"])
        disabled = str(json.loads(run(*add, "--no-auto-protect"))["id"])
        self.assertIn("protect  manual/, check.sh", run("show", enabled))
        self.assertIn("protect  manual/\n", run("show", disabled))
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "hikitsugi", "--home", str(self.home), *args],
                              cwd=self.work, capture_output=True, text=True)

    def test_init_next_step(self):
        result = self.run_cli("init")
        result.check_returncode()
        self.assertEqual(result.stdout.splitlines(), [
            f"created {self.home / 'config.toml'}",
            f"store: {self.home / 'state.db'}",
            'next: hikitsugi add "my task" --prompt "..." -x fake --accept "<check>"',
        ])

    def test_add_warns_only_without_accept(self):
        self.run_cli("init").check_returncode()
        args = ("add", "demo", "--prompt", "say hi", "-x", "fake")
        warning = "warning: no --accept given; the result will be accepted without checks (unverified)\n"
        plain = self.run_cli(*args)
        plain.check_returncode()
        self.assertEqual(plain.stdout, "task 1 queued (fake)\n")
        self.assertEqual(plain.stderr, warning)
        machine = self.run_cli(*args, "--json")
        machine.check_returncode()
        self.assertEqual(json.loads(machine.stdout), {"id": 2})
        self.assertEqual(machine.stderr, warning)
        checked = self.run_cli(*args, "--accept", "true")
        checked.check_returncode()
        self.assertEqual(checked.stderr, "")

    def test_add_help(self):
        result = self.run_cli("add", "--help")
        result.check_returncode()
        help_text = " ".join(result.stdout.split())
        self.assertIn("--timeout TIMEOUT seconds per attempt (default: 1800)", help_text)
        self.assertIn("--priority PRIORITY lower numbers run first (default: 100)", help_text)

    def test_missing_task(self):
        self.run_cli("init").check_returncode()
        for command in ("show", "cancel", "retry"):
            with self.subTest(command=command):
                result = self.run_cli(command, "99")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, "hikitsugi: task 99 not found\n")

    def test_invalid_toml(self):
        self.run_cli("init").check_returncode()
        path = self.home / "config.toml"
        invalid = "[run"
        path.write_text(invalid)
        with self.assertRaises(tomllib.TOMLDecodeError) as error:
            tomllib.loads(invalid)
        result = self.run_cli("status")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, f"hikitsugi: config error: {path}: {error.exception}\n")

    def test_no_subcommand(self):
        result = self.run_cli()
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage: hikitsugi", result.stderr)

    def test_export_handoff_and_complete_attempt_history(self):
        self.run_cli("init").check_returncode()
        plans = {"a": [{"do": "fail", "cost_usd": 0.01}] + [{"do": "fail"}] * 4, "b": []}
        eng = self.engine(plans)
        self.addCleanup(eng.conn.close)
        tid = eng.add_task("handoff", "Continue the work", self.work, ["a", "b"],
                           accept=["true"], protect=["tests/"], max_attempts=5)
        eng.run(max_tasks=5)
        self.assertIsNotNone(eng.claim())
        task = eng.task(tid)
        packet = eng.context_packet(task)
        attempts = eng.attempts(tid)
        self.assertEqual(len(attempts), 6)
        self.assertNotIn(f"attempt {attempts[0]['id']} on a", packet)

        args = ("export", str(tid))
        result = self.run_cli(*args)
        result.check_returncode()
        self.assertEqual(result.stderr, "")
        self.assertTrue(result.stdout.startswith(packet + "\n\n## Task state\n"))
        state = result.stdout[len(packet):]
        self.assertIn("- State: running", state)
        self.assertIn(f"- Reason: {task['reason'] or '-'}", state)
        self.assertIn("- Executors: a → b (current)", state)
        for attempt in attempts:
            started = datetime.fromtimestamp(attempt["started_at"], UTC).isoformat()
            self.assertIn(f"- #{attempt['id']} {attempt['executor']} — {attempt['status']}, started {started}", state)
        self.assertEqual(state.count("USD "), 1)
        self.assertIn("USD 0.01", state)

        out = self.tmp / "handoff.md"
        file_result = self.run_cli(*args, "--out", str(out))
        file_result.check_returncode()
        self.assertEqual(file_result.stdout, "")
        self.assertEqual(out.read_bytes(), result.stdout.encode("utf-8"))

        expected = {"task_id": tid, "packet": packet, "state": "running", "attempts": [
            {"id": a["id"], "executor": a["executor"], "status": a["status"],
             "cost_usd": 0.01 if i == 0 else None}
            for i, a in enumerate(attempts)
        ]}
        for options in [(), ("--out", str(out))]:
            json_result = self.run_cli(*args, "--json", *options)
            json_result.check_returncode()
            self.assertEqual(json.loads(json_result.stdout), expected)
        self.assertEqual(out.read_bytes(), result.stdout.encode("utf-8"))

    def test_export_unknown_task(self):
        self.run_cli("init").check_returncode()
        out = self.tmp / "handoff.md"
        result = self.run_cli("export", "999", "--out", str(out), "--json")
        self.assertEqual(result.returncode, 1)  # same as show/cancel/retry for a missing task
        self.assertEqual(json.loads(result.stdout), {"error": "task 999 not found"})  # --json: error as JSON
        self.assertFalse(out.exists())

    def test_export_cannot_write_output(self):
        self.run_cli("init").check_returncode()
        added = self.run_cli("add", "t", "--prompt", "p", "-x", "fake", "--json")
        added.check_returncode()
        tid = str(json.loads(added.stdout)["id"])
        result = self.run_cli("export", tid, "--out", str(self.tmp / "missing" / "handoff.md"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("cannot write export", result.stderr)

    def test_init_add_run_status(self):
        env = {**os.environ, "PYTHONPATH": str(SRC)}
        run = lambda *a: subprocess.run([sys.executable, "-m", "hikitsugi", "--home", str(self.home), *a],
                                        cwd=self.work, env=env, capture_output=True, text=True, check=True).stdout
        run("init")
        # the sample fake executor runs "python -m hikitsugi.fake_agent"; from src/ it needs PYTHONPATH,
        # which the agent allowlist does not pass, so declare it in the executor env table
        cfgp = self.home / "config.toml"
        cfgp.write_text(cfgp.read_text().replace('"-m", "hikitsugi.fake_agent"]',
                        '"-m", "hikitsugi.fake_agent"]\nenv = { PYTHONPATH = ' + json.dumps(str(SRC)) + " }", 1))
        out = json.loads(run("add", "hello", "--prompt", "say hi", "-x", "fake", "--accept", "true", "--json"))
        run("run")
        status = json.loads(run("status", "--json"))
        self.assertEqual(status[0]["id"], out["id"])
        self.assertEqual(status[0]["state"], "accepted")
        self.assertIn("fake", run("ledger"))



    def test_orphan_fallback_without_proc(self):
        from unittest import mock
        from hikitsugi import engine as engmod

        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        try:
            ident = engmod.proc_identity(p.pid)
            self.assertIsNotNone(ident)
            log_dir = self.tmp / "orphan-fallback"
            log_dir.mkdir(parents=True, exist_ok=True)
            # Missing proc.json -> alive_unverified, process still alive
            with mock.patch.object(Path, "read_bytes", side_effect=FileNotFoundError):
                self.assertEqual(engmod.terminate_orphan(p.pid, 42, log_dir), "alive_unverified")
            os.kill(p.pid, 0)
            # Mismatched lstart (simulated PID reuse) -> not_ours, process still alive
            bad = dict(ident, attempt_id=42, lstart="Thu Jan  1 00:00:00 1970")
            (log_dir / "proc.json").write_text(json.dumps(bad))
            with mock.patch.object(Path, "read_bytes", side_effect=FileNotFoundError):
                self.assertEqual(engmod.terminate_orphan(p.pid, 42, log_dir), "not_ours")
            os.kill(p.pid, 0)
            # Matching identity -> killed
            good = dict(ident, attempt_id=42)
            (log_dir / "proc.json").write_text(json.dumps(good))
            with mock.patch.object(Path, "read_bytes", side_effect=FileNotFoundError):
                self.assertEqual(engmod.terminate_orphan(p.pid, 42, log_dir), "killed")
            p.wait(timeout=5)
            with self.assertRaises(ProcessLookupError):
                os.kill(p.pid, 0)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()

if __name__ == "__main__":
    unittest.main()
