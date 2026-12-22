"""Regression tests for the issues raised by the independent Astra review (docs/runs/2026-12-17-astra-critique.md)."""
from __future__ import annotations

import sys
import threading
import time
import unittest
from unittest import mock

from helpers import Case
from hikitsugi import db, engine as engmod
from hikitsugi.adapters import ShellAdapter, RunSpec, parse_codex_jsonl, parse_retry_after
from hikitsugi.engine import Engine


class Classification(Case):
    def test_test_output_mentioning_429_is_not_a_rate_limit(self):
        script = self.tmp / "agent.sh"
        script.write_text("#!/bin/sh\ncat >/dev/null\necho 'AssertionError: expected 429, got 200' >&2\nexit 1\n")
        script.chmod(0o755)
        r = ShellAdapter("s", {"command": [str(script)], "billing": "local"}).run(
            RunSpec(1, 1, "p", str(self.work), self.tmp / "log", 10))
        self.assertEqual(r.outcome, "error")

    def test_retry_after_header(self):
        self.assertEqual(parse_retry_after("HTTP 429\nRetry-After: 120\n"), 120)

    def test_codex_transient_error_then_completed_turn_is_ok(self):
        p = parse_codex_jsonl('{"type":"error","message":"stream disconnected, retrying"}\n'
                              '{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}')
        self.assertTrue(p["completed"])


class Ownership(Case):
    def test_running_attempt_keeps_checkout_locked_after_cancel(self):
        eng = self.engine({"a": [{"do": "ok"}]})
        t1 = eng.add_task("t1", "p", self.work, ["a"])
        t2 = eng.add_task("t2", "p", self.work, ["a"])
        with db.tx(eng.conn):
            eng.conn.execute("INSERT INTO attempts(task_id, executor, status, started_at) VALUES(?,?,'running',?)",
                             (t1, "a", time.time()))
        eng.cancel(t1)
        self.assertIsNone(eng.claim(), "t2 must wait until t1's agent has actually exited")

    def test_success_does_not_erase_newer_cooldown(self):
        eng = self.engine({"a": [{"do": "ok"}]})
        with db.tx(eng.conn):
            eng._cool("a", 300, self.clock(), "limit")
            eng._executor_ok("a")
        self.assertGreater(eng.cooling_until("a"), self.clock())

    def test_long_verification_keeps_lease(self):
        eng = Engine(self.home, self.config({"a": [{"do": "ok"}]}, lease_s=0.6))
        tid = eng.add_task("t", "p", self.work, ["a"], accept=["sleep 2"])
        th = threading.Thread(target=eng.run)
        th.start()
        other = Engine(self.home, eng.config, worker_id="other")
        stolen = []
        deadline = time.time() + 6
        while th.is_alive() and time.time() < deadline:
            stolen += other.recover()
            time.sleep(0.2)
        th.join(timeout=10)
        self.assertEqual(stolen, [])
        self.assertEqual(eng.task(tid)["state"], "accepted")

    def test_stale_verifier_cannot_accept(self):
        eng = self.engine({"a": [{"do": "ok"}]})
        tid = eng.add_task("t", "p", self.work, ["a"], accept=["true"])
        t = eng.claim()
        with db.tx(eng.conn):
            aid = eng.conn.execute("INSERT INTO attempts(task_id, executor, status, started_at, log_dir) "
                                   "VALUES(?,?,'ok',?,?)", (tid, "a", time.time(), str(self.tmp))).lastrowid
            db.transition(eng.conn, tid, "running", "verifying")
            eng.conn.execute("UPDATE tasks SET lease_owner='someone-else' WHERE id=?", (tid,))
        self.assertEqual(eng._verify(tid, aid), "lease_lost")
        self.assertEqual(eng.task(tid)["state"], "verifying")

    def test_superseded_attempt_cannot_accept_even_with_same_owner(self):
        eng = self.engine({"a": [{"do": "ok"}]})
        tid = eng.add_task("t", "p", self.work, ["a"], accept=["true"])
        eng.claim()
        with db.tx(eng.conn):
            old = eng.conn.execute("INSERT INTO attempts(task_id, executor, status, started_at, log_dir) "
                                   "VALUES(?,?,'ok',?,?)", (tid, "a", time.time(), str(self.tmp))).lastrowid
            eng.conn.execute("INSERT INTO attempts(task_id, executor, status, started_at, log_dir) "
                             "VALUES(?,?,'running',?,?)", (tid, "a", time.time(), str(self.tmp)))
            db.transition(eng.conn, tid, "running", "verifying")
        self.assertEqual(eng._verify(tid, old), "lease_lost")

    def test_wait_mode_recovers_a_lone_stranded_task(self):
        eng = Engine(self.home, self.config({"a": [{"do": "ok"}]}, lease_s=1))
        tid = eng.add_task("t", "p", self.work, ["a"], max_attempts=2)
        with db.tx(eng.conn):
            db.transition(eng.conn, tid, "queued", "running", lease_owner="dead-worker", lease_expires=time.time() + 0.5)
        eng.run(wait=True, max_wait_s=2)
        self.assertEqual(eng.task(tid)["state"], "accepted")

    def test_unverifiable_orphan_quarantines_the_task(self):
        eng = self.engine({"a": [{"do": "ok"}]})
        tid = eng.add_task("t", "p", self.work, ["a"])
        with db.tx(eng.conn):
            db.transition(eng.conn, tid, "queued", "running", lease_owner="dead", lease_expires=0)
            eng.conn.execute("INSERT INTO attempts(task_id, executor, status, started_at, pid) VALUES(?,?,'running',?,?)",
                             (tid, "a", time.time(), 999999))
        with mock.patch.object(engmod, "terminate_orphan", return_value="alive_unverified"):
            eng.recover()
        t = eng.task(tid)
        self.assertEqual(t["state"], "needs_human")
        self.assertIn("quarantined", t["reason"])


if __name__ == "__main__":
    unittest.main()
