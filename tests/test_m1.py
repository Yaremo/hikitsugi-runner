"""M1: checkout snapshots, protected paths, pinned acceptance, reservations, quota groups,
fault injection, session resume, Claude/HTTP/ACP adapters, schema migration."""
from __future__ import annotations

import http.server
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

from helpers import Case, ROOT
from hikitsugi import db, snapshot
from hikitsugi.adapters import (ClaudeAdapter, CodexAdapter, HttpAdapter, RunSpec, normalize_openai_usage,
                                parse_claude_stream, parse_codex_jsonl, peak_multiplier, price, worst_case_cost)
from hikitsugi.acp import AcpAdapter
from hikitsugi.engine import Engine

FIX = ROOT / "tests" / "fixtures"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout


class GitCase(Case):
    def setUp(self):
        super().setUp()
        git(self.work, "init", "-q")
        (self.work / "app.py").write_text("x = 1\n")
        (self.work / "tests").mkdir(exist_ok=True)
        (self.work / "tests" / "test_app.py").write_text("assert True\n")
        (self.work / ".gitignore").write_text("1/\n2/\nother/\n")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-qm", "init")


class Snapshots(GitCase):
    def test_snapshot_diff_flows_into_next_attempt_and_user_state_untouched(self):
        (self.work / "app.py").write_text("x = 1\n# user's uncommitted edit\n")
        head = git(self.work, "rev-parse", "HEAD").strip()
        rec = self.tmp / "prompts.txt"
        eng = self.engine({"a": [{"do": "ok", "write": {"feature.py": "def f():\n    return 41\n"}},
                                 {"do": "ok", "record_prompt": str(rec), "write": {"feature.py": "def f():\n    return 42\n"}}]})
        tid = eng.add_task("t", "make f return 42", self.work, ["a"],
                           accept=["python3 -c 'import feature; assert feature.f() == 42'"])
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "accepted")
        a1, a2 = eng.attempts(tid)
        self.assertEqual(a1["status"], "rejected")
        self.assertIn("feature.py", a1["diff_stat"])
        self.assertTrue((Path(a1["log_dir"]) / "diff.patch").read_text().count("return 41"))
        prompt2 = rec.read_text()
        self.assertIn("Changes already in the working tree", prompt2)
        self.assertIn("+    return 41", prompt2)
        # user's HEAD, branch and uncommitted edit are untouched; baseline ref preserves the edit
        self.assertEqual(git(self.work, "rev-parse", "HEAD").strip(), head)
        self.assertIn("user's uncommitted edit", (self.work / "app.py").read_text())
        base = eng.task(tid)["baseline_rev"]
        self.assertIn("user's uncommitted edit", git(self.work, "show", f"{base}:app.py"))
        self.assertIn("refs/hikitsugi/t1-base", git(self.work, "for-each-ref", "refs/hikitsugi"))
        self.assertEqual(git(self.work, "status", "--porcelain", "--untracked-files=no").strip(), "M app.py")

    def test_protected_path_change_is_rejected(self):
        eng = self.engine({"a": [{"do": "ok", "write": {"tests/test_app.py": "pass  # weakened\n"}}]})
        tid = eng.add_task("t", "p", self.work, ["a"], accept=["true"], protect=["tests/"], max_attempts=1)
        eng.run()
        t = eng.task(tid)
        self.assertEqual(t["state"], "needs_human")
        self.assertIn("protected paths", eng.attempts(tid)[0]["summary"])

    def test_auto_protect_collects_existing_relative_files(self):
        (self.work / "check.sh").touch()
        (self.tmp / "outside.sh").touch()
        (self.work / "outside-link").symlink_to("../outside.sh")
        (self.work / "loop").symlink_to("loop")
        (self.work / "check-link").symlink_to("check.sh")
        eng = self.engine({"a": []})
        tid = eng.add_task(
            "t", "p", self.work, ["a"],
            accept=[f"sh\t./check.sh tests/test_app.py tests missing ../outside.sh {self.work / 'app.py'}",
                    "sh check.sh outside-link loop check-link"],
            protect=["manual/", "check.sh", "manual/"],
        )
        self.assertEqual(json.loads(eng.task(tid)["protect"]),
                         ["manual/", "check.sh", "tests/test_app.py", "check-link"])

    def test_auto_protected_check_cannot_be_changed_in_git_subdirectory(self):
        workdir = self.work / "tests"
        (workdir / "chëck.sh").write_text("exit 1\n")
        eng = self.engine({"a": [{"do": "ok", "write": {"chëck.sh": "exit 0\n"}}]})
        tid = eng.add_task("t", "p", workdir, ["a"], accept=["sh ./chëck.sh"], max_attempts=1)
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "needs_human")
        attempt, = eng.attempts(tid)
        self.assertEqual(attempt["status"], "rejected")
        self.assertIn("protected paths", attempt["summary"])
        self.assertIn("tests/chëck.sh", attempt["summary"])

    def test_auto_protect_can_be_disabled(self):
        (self.work / "check.sh").write_text("exit 1\n")
        eng = self.engine({"a": [{"do": "ok", "write": {"check.sh": "exit 0\n"}}]})
        tid = eng.add_task("t", "p", self.work, ["a"], accept=["sh check.sh"],
                           protect=["app.py"], auto_protect=False)
        self.assertEqual(json.loads(eng.task(tid)["protect"]), ["app.py"])
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "accepted")

    def test_checks_run_in_pinned_copy_of_snapshot(self):
        where = self.tmp / "where.txt"
        eng = self.engine({"a": [{"do": "ok", "write": {"out.txt": "1"}}]})
        tid = eng.add_task("t", "p", self.work, ["a"], accept=[f"test -f out.txt && pwd > {where}"])
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "accepted")
        self.assertIn("/pinned", where.read_text())
        self.assertFalse((Path(eng.attempts(tid)[0]["log_dir"]) / "pinned").exists())  # cleaned up

    def test_accept_in_workdir_opt_out(self):
        where = self.tmp / "where.txt"
        eng = self.engine({"a": [{"do": "ok"}]})
        eng.add_task("t", "p", self.work, ["a"], accept=[f"pwd > {where}"], accept_in="workdir")
        eng.run()
        self.assertEqual(where.read_text().strip(), str(self.work.resolve()))

    def test_pinned_required_but_not_git(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        eng = self.engine({"a": [{"do": "ok"}]})
        tid = eng.add_task("t", "p", plain, ["a"], accept=["true"], accept_in="pinned", max_attempts=1)
        eng.run()
        self.assertIn("not a git checkout", eng.attempts(tid)[0]["summary"])


class Reservations(Case):
    def test_reservation_blocks_concurrent_overshoot_then_blocks_when_spent(self):
        eng = self.engine({"a": [{"do": "ok", "cost_usd": 0.06}]}, billing="api", reserve_usd=0.06, total_usd=0.10)
        t1 = eng.add_task("t1", "p", self.work / "1", ["a"])
        t2 = eng.add_task("t2", "p", self.work / "2", ["a"])
        first = eng.claim()
        self.assertEqual(first[0]["id"], t1)
        self.assertIsNone(eng.claim())                       # would overshoot while t1 holds 0.06
        self.assertEqual(eng.task(t2)["state"], "queued")    # waits, not blocked
        eng.process(*first)
        eng.run()
        self.assertEqual(eng.task(t2)["state"], "blocked_budget")
        self.assertLessEqual(eng.spent(), 0.10)

    def test_unknown_api_cost_is_charged_at_reservation(self):
        eng = self.engine({"a": [{"do": "ok", "usage": {}}]}, billing="api", reserve_usd=0.04)
        tid = eng.add_task("t", "p", self.work, ["a"])
        eng.run()
        row = eng.conn.execute("SELECT cost_usd, estimated FROM ledger WHERE task_id=?", (tid,)).fetchone()
        self.assertEqual((row["cost_usd"], row["estimated"]), (0.04, 1))

    def test_api_executor_without_bound_is_blocked_unless_allowed(self):
        eng = self.engine({"a": [{"do": "ok"}]}, billing="api")
        tid = eng.add_task("t", "p", self.work, ["a"])
        eng.run()
        self.assertIn("no reserve_usd", eng.task(tid)["reason"])
        eng2 = Engine(self.tmp / "h2", self.config({"b": [{"do": "ok"}]}, billing="api",
                                                    extra={"b": {"allow_unbounded": True}}))
        t2 = eng2.add_task("t", "p", self.work, ["b"])
        eng2.run()
        kinds = [r["kind"] for r in eng2.conn.execute("SELECT kind FROM events WHERE task_id=?", (t2,))]
        self.assertIn("advisory_cap", kinds)

    def test_crash_with_open_reservation_becomes_estimated_charge(self):
        eng = self.engine({"a": [{"do": "ok"}]}, billing="api", reserve_usd=0.05)
        tid = eng.add_task("t", "p", self.work, ["a"])
        t, aid = eng.claim()
        with db.tx(eng.conn):
            eng.conn.execute("UPDATE tasks SET lease_expires=0 WHERE id=?", (tid,))
        eng.recover()
        row = eng.conn.execute("SELECT cost_usd, estimated FROM ledger WHERE attempt_id=?", (aid,)).fetchone()
        self.assertEqual((row["cost_usd"], row["estimated"]), (0.05, 1))
        self.assertEqual(eng.held(), 0)

    def test_group_budget(self):
        eng = self.engine({"a": [{"do": "ok", "cost_usd": 0.03}], "b": [{"do": "ok", "cost_usd": 0.03}]},
                          billing="api", reserve_usd=0.03, groups={"g": {"budget_usd": 0.05}},
                          extra={"a": {"quota_group": "g"}, "b": {"quota_group": "g"}})
        t1 = eng.add_task("t1", "p", self.work / "1", ["a"])
        t2 = eng.add_task("t2", "p", self.work / "2", ["b"])
        eng.run()
        self.assertEqual(eng.task(t1)["state"], "accepted")
        self.assertEqual(eng.task(t2)["state"], "blocked_budget")
        self.assertIn("group g", eng.task(t2)["reason"])


class QuotaGroupsAndFaults(Case):
    def test_shared_quota_group_cools_together(self):
        eng = self.engine({"a": [{"do": "rate_limit", "retry_after": 300}], "b": [{"do": "ok"}], "c": [{"do": "ok"}]},
                          extra={"a": {"quota_group": "plan"}, "b": {"quota_group": "plan"}})
        tid = eng.add_task("t", "p", self.work, ["a", "b", "c"], accept=["true"])
        eng.run()
        self.assertEqual([x["executor"] for x in eng.attempts(tid)], ["a", "c"])  # b shares a's exhausted plan
        self.assertGreater(eng.cooling_until("b"), self.clock())

    def test_injected_fault_hands_off_once(self):
        eng = self.engine({"a": [{"do": "sleep", "seconds": 30}], "b": [{"do": "ok"}]},
                          extra={"a": {"fault": {"rate_limit_after_s": 0.5, "retry_after_s": 60, "times": 1}}})
        tid = eng.add_task("t", "p", self.work, ["a", "b"], accept=["true"])
        eng.run()
        a1, a2 = eng.attempts(tid)
        self.assertEqual((a1["status"], a2["executor"], a2["status"]), ("rate_limited", "b", "accepted"))
        self.assertIn("[injected fault]", a1["summary"])
        self.assertIsNone(eng._fault_for(tid, "a")[0])  # times=1 used up


class Resume(Case):
    def test_same_executor_resumes_harness_session_after_rate_limit(self):
        calls = self.tmp / "calls.txt"
        fake = self.tmp / "codex"
        fake.write_text("#!/bin/sh\n"
                        f"echo \"$*\" >> {calls}\ncat >/dev/null\n"
                        "echo '{\"type\":\"thread.started\",\"thread_id\":\"th-123\"}'\n"
                        f"if [ $(wc -l < {calls}) -eq 1 ]; then echo '{{\"type\":\"error\",\"message\":\"usage limit reached, try again in 30 seconds\"}}'; exit 1; fi\n"
                        "echo '{\"type\":\"turn.completed\",\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}'\n")
        fake.chmod(0o755)
        from hikitsugi import config as cfgmod
        cfg = cfgmod.from_dict({"run": {"retry_backoff_s": 0, "lease_s": 2},
                                "executors": {"cx": {"kind": "codex", "binary": str(fake), "billing": "subscription"}}})
        eng = Engine(self.home, cfg, clock=self.clock)
        tid = eng.add_task("t", "p", self.work, ["cx"], accept=["true"])
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "queued")
        self.clock.advance(31)
        eng.run()
        self.assertEqual(eng.task(tid)["state"], "accepted")
        lines = calls.read_text().splitlines()
        self.assertNotIn("resume", lines[0])
        self.assertIn("exec resume th-123", lines[1])


class ClaudeAdapterTests(Case):
    def test_recorded_not_logged_in_run_is_an_error(self):
        r = parse_claude_stream((FIX / "claude-2.1.351-not-logged-in.jsonl").read_text())
        self.assertTrue(r["is_error"])
        self.assertIn("Not logged in", r["result"])
        self.assertFalse(r["rate_limited"])
        self.assertEqual(r["model"], "claude-opus-5-5")

    def test_documented_shapes(self):
        now = 1_800_000_000
        ok = "\n".join([
            '{"type":"system","subtype":"init","session_id":"s1","model":"m"}',
            '{"type":"result","subtype":"success","is_error":false,"result":"done","session_id":"s1","total_cost_usd":0.12,'
            '"usage":{"input_tokens":10,"cache_read_input_tokens":90,"cache_creation_input_tokens":5,"output_tokens":7}}'])
        r = parse_claude_stream(ok, now)
        self.assertEqual(r["usage"], {"input_tokens": 105, "cached_input_tokens": 90, "output_tokens": 7})
        self.assertEqual(r["session_id"], "s1")
        rl = '{"type":"rate_limit_event","rate_limit_info":{"status":"rejected","resetsAt":%d,"rateLimitType":"five_hour"}}' % (now + 600)
        self.assertEqual(parse_claude_stream(rl, now)["retry_after_s"], 600)
        overage = '{"type":"rate_limit_event","rate_limit_info":{"status":"rejected","resetsAt":1,"isUsingOverage":true}}'
        self.assertFalse(parse_claude_stream(overage, now)["rate_limited"])
        retry = '{"type":"system","subtype":"api_retry","error":"rate_limit","usage_limit":{"resets_at":%d}}' % (now + 60)
        self.assertEqual(parse_claude_stream(retry, now)["retry_after_s"], 60)

    def test_bare_only_with_api_key(self):
        spec = RunSpec(1, 1, "p", str(self.work), self.tmp / "log", 10, max_cost_usd=0.5)
        env_backup = os.environ.pop("ANTHROPIC_API_KEY", None)
        try:
            argv = ClaudeAdapter("c", {"billing": "subscription"}).argv(spec)
            self.assertNotIn("--bare", argv)
            self.assertIn("--strict-mcp-config", argv)
            self.assertNotIn("--max-budget-usd", argv)  # subscription: no money flag
            argv = ClaudeAdapter("c", {"billing": "api", "env": {"ANTHROPIC_API_KEY": "x"}}).argv(spec)
            self.assertIn("--bare", argv)
            self.assertIn("--max-budget-usd", argv)
        finally:
            if env_backup is not None:
                os.environ["ANTHROPIC_API_KEY"] = env_backup

    def test_codex_recorded_fixture(self):
        p = parse_codex_jsonl((FIX / "codex-0.177.3-exec-smoke.jsonl").read_text())
        self.assertTrue(p["completed"])
        self.assertEqual(p["usage"]["input_tokens"], 12241)


class _Handler(http.server.BaseHTTPRequestHandler):
    mode = "ok"
    seen: list = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Handler.seen.append((self.headers.get("Authorization"), body))
        if _Handler.mode == "429":
            self.send_response(429)
            self.send_header("Retry-After", "42")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"Too Many Requests"}}')
            return
        data = {"model": body["model"], "choices": [{"message": {"content": "hello"}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 100,
                          "prompt_tokens_details": {"cached_tokens": 200, "orchestration_input_tokens": 3000,
                                                    "orchestration_input_cached_tokens": 1000},
                          "completion_tokens_details": {"orchestration_output_tokens": 400}}}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def log_message(self, *a):
        pass


class HttpAdapterTests(Case):
    def setUp(self):
        super().setUp()
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.ex = {"kind": "http", "base_url": f"http://127.0.0.1:{self.srv.server_port}/v1", "model": "fugu-max",
                   "api_key_env": "HK_TEST_KEY", "max_tokens": 1000, "billing": "api",
                   "price_in": 1.0, "price_out": 4.5, "price_cached_in": 0.1, "output_file": "answer.md"}
        os.environ["HK_TEST_KEY"] = "test-key"

    def tearDown(self):
        self.srv.shutdown()
        os.environ.pop("HK_TEST_KEY", None)

    def spec(self):
        return RunSpec(1, 1, "hi", str(self.work), self.tmp / "log", 10)

    def test_usage_includes_orchestration_tokens_and_cost(self):
        _Handler.mode = "ok"
        r = HttpAdapter("s", self.ex).run(self.spec())
        self.assertEqual(r.outcome, "ok")
        self.assertEqual(r.usage["input_tokens"], 4000)
        self.assertEqual(r.usage["cached_input_tokens"], 1200)
        self.assertEqual(r.usage["output_tokens"], 500)
        self.assertAlmostEqual(r.cost_usd, (2800 * 1.0 + 1200 * 0.1 + 500 * 4.5) / 1e6)
        self.assertEqual((self.work / "answer.md").read_text(), "hello")
        self.assertEqual(_Handler.seen[-1][1]["max_tokens"], 1000)

    def test_429_is_rate_limited_and_free(self):
        _Handler.mode = "429"
        r = HttpAdapter("s", self.ex).run(self.spec())
        self.assertEqual((r.outcome, r.retry_after_s, r.cost_usd), ("rate_limited", 42.0, 0.0))

    def test_missing_key(self):
        os.environ.pop("HK_TEST_KEY")
        r = HttpAdapter("s", self.ex).run(self.spec())
        self.assertIn("HK_TEST_KEY is not set", r.summary)

    def test_deepseek_peak_pricing_and_worst_case(self):
        ex = {"billing": "api", "kind": "http", "price_in": 0.15, "price_out": 0.6, "price_cached_in": 0.003,
              "max_tokens": 1000, "peak_utc": ["01:00-04:00", "06:00-10:00"], "peak_days": "mon-fri", "peak_multiplier": 2}
        import datetime as dtm
        peak = dtm.datetime(2026, 12, 17, 2, 0, tzinfo=dtm.timezone.utc).timestamp()     # Thu 11:00 JST
        offpeak = dtm.datetime(2026, 12, 17, 5, 0, tzinfo=dtm.timezone.utc).timestamp()  # Thu 14:00 JST
        weekend = dtm.datetime(2026, 12, 19, 2, 0, tzinfo=dtm.timezone.utc).timestamp()
        self.assertEqual((peak_multiplier(ex, peak), peak_multiplier(ex, offpeak), peak_multiplier(ex, weekend)), (2.0, 1.0, 1.0))
        u = {"input_tokens": 1_000_000, "cached_input_tokens": 0, "output_tokens": 0}
        self.assertAlmostEqual(price(ex, u, peak), 0.30)
        self.assertAlmostEqual(worst_case_cost(ex, 3000), ((1000 + 200) * 0.15 + 1000 * 0.6) / 1e6 * 2)
        self.assertIsNone(price(ex, {}))  # unknown usage is not zero


class AcpAdapterTests(Case):
    def ex(self, **kw):
        kw.setdefault("permission", "allow")  # the fake agent writes only when its permission request is allowed
        return {"kind": "acp", "command": [sys.executable, str(FIX / "fake_acp_agent.py")], "billing": "api",
                "config_options": {"model": "m1"}, "env_passthrough": ["FAKE_ACP", "FAKE_ACP_LOG"], **kw}

    def run_acp(self, mode, timeout=20, **kw):
        log = self.tmp / f"acp-{mode}.log"
        os.environ["FAKE_ACP"], os.environ["FAKE_ACP_LOG"] = mode, str(log)
        try:
            r = AcpAdapter("acp", self.ex(**kw)).run(RunSpec(1, 1, "do it", str(self.work), self.tmp / f"l-{mode}", timeout))
        finally:
            os.environ.pop("FAKE_ACP")
            os.environ.pop("FAKE_ACP_LOG")
        return r, log.read_text() if log.exists() else ""

    def test_prompt_turn_permission_usage(self):
        r, log = self.run_acp("ok")
        self.assertEqual(r.outcome, "ok")
        self.assertIn("done: allow-once", r.summary)
        self.assertEqual(r.cost_usd, 0.0123)
        self.assertEqual(r.usage["context_tokens"], 1234)
        self.assertEqual(r.session_id, "sess_fake_1")
        self.assertTrue((self.work / "out.txt").exists())
        self.assertIn('"configId": "model"', log)
        self.assertIn("not supported by client", log)  # fs request refused

    def test_reject_policy(self):
        r, _ = self.run_acp("ok", permission="reject")
        self.assertIn("done: reject-once", r.summary)
        self.assertFalse((self.work / "out.txt").exists())

    def test_rate_limit_error(self):
        r, _ = self.run_acp("rate_limit")
        self.assertEqual((r.outcome, r.retry_after_s), ("rate_limited", 120))

    def test_refusal_is_error(self):
        r, _ = self.run_acp("refuse")
        self.assertEqual(r.outcome, "error")

    def test_timeout_sends_cancel(self):
        r, log = self.run_acp("hang", timeout=2)
        self.assertEqual(r.outcome, "timeout")
        self.assertIn("CANCELLED", log)


class Migration(Case):
    def test_v1_database_is_upgraded(self):
        path = self.tmp / "v1.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY, title TEXT NOT NULL, prompt TEXT NOT NULL, workdir TEXT NOT NULL, "
                     "lock_key TEXT NOT NULL, executors TEXT NOT NULL, exec_index INTEGER NOT NULL DEFAULT 0, accept TEXT NOT NULL DEFAULT '[]', "
                     "state TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0, priority INTEGER NOT NULL DEFAULT 100, max_attempts INTEGER NOT NULL DEFAULT 2, "
                     "max_deferrals INTEGER NOT NULL DEFAULT 20, deferrals INTEGER NOT NULL DEFAULT 0, budget_usd REAL, timeout_s REAL NOT NULL DEFAULT 1800, "
                     "not_before REAL, lease_owner TEXT, lease_expires REAL, reason TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)")
        conn.execute("INSERT INTO tasks(title,prompt,workdir,lock_key,executors,state,created_at,updated_at) VALUES('t','p','/','/','[]','queued',0,0)")
        conn.commit()
        conn.close()
        c = db.connect(path)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(tasks)")}
        self.assertTrue({"protect", "accept_in", "baseline_rev"} <= cols)
        self.assertEqual(c.execute("SELECT protect FROM tasks").fetchone()["protect"], "[]")
        self.assertEqual(c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"], "2")


if __name__ == "__main__":
    unittest.main()


class SakanaAndFuguTests(Case):
    """Sakana Code CLI adapter against a recorded real 'sakana exec --json' stream (v0.2.1)."""

    def fake_cli(self, code=0, stderr=""):
        fx = Path(__file__).parent / "fixtures" / "sakana-0.2.1-exec-smoke.jsonl"
        script = self.tmp / "fake-sakana"
        script.write_text("#!/bin/sh\n"
                          f"printf '%s\\n' \"$*\" > {self.tmp}/argv.txt\n"
                          "cat > /dev/null\n"
                          f"cat {fx}\n"
                          f"printf '%s' '{stderr}' >&2\n"
                          f"exit {code}\n")
        script.chmod(0o755)
        return script

    def ex(self, **kw):
        return {"kind": "sakana", "binary": str(self.fake_cli(**kw.pop("cli", {}))), "billing": "api",
                "price_in": 1.0, "price_cached_in": 0.1, "price_out": 4.5, **kw}

    def test_recorded_stream_is_priced_and_marked_estimated(self):
        from hikitsugi.adapters import SakanaAdapter
        r = SakanaAdapter("sakana", self.ex()).run(RunSpec(1, 1, "hi", str(self.work), self.tmp / "log", 30))
        self.assertEqual(r.outcome, "ok")
        self.assertEqual((r.usage["input_tokens"], r.usage["cached_input_tokens"], r.usage["output_tokens"]),
                         (8403, 4046, 61))
        self.assertAlmostEqual(r.cost_usd, (4357 * 1.0 + 4046 * 0.1 + 61 * 4.5) / 1e6, places=6)
        self.assertTrue(r.cost_estimated)
        self.assertEqual(r.session_id, "1797477599559-cb55f577")
        argv = (self.tmp / "argv.txt").read_text()
        self.assertIn("--no-web-search", argv)
        self.assertIn("--permission-mode workspace-write", argv)

    def test_rate_limit_on_stderr(self):
        from hikitsugi.adapters import SakanaAdapter
        ex = self.ex(cli={"code": 1, "stderr": "429 Too Many Requests, retry after 30 seconds"})
        r = SakanaAdapter("sakana", ex).run(RunSpec(1, 1, "hi", str(self.work), self.tmp / "log", 30))
        self.assertEqual(r.outcome, "rate_limited")

    def test_estimated_cost_is_flagged_in_ledger(self):
        eng = self.engine({"sakana": []}, billing="api", reserve_usd=0.5, total_usd=1.0,
                          extra={"sakana": self.ex()})
        tid = eng.add_task("t", "do it", self.work, ["sakana"], accept=["true"])
        eng.run()
        row = eng.conn.execute("SELECT cost_usd, estimated FROM ledger WHERE task_id=?", (tid,)).fetchone()
        self.assertEqual(row["estimated"], 1)
        self.assertGreater(row["cost_usd"], 0)
        self.assertEqual(eng.task(tid)["state"], "accepted")

    def test_extract_code_and_worst_case_factor(self):
        from hikitsugi.adapters import extract_code, worst_case_cost
        fence = chr(96) * 3
        self.assertEqual(extract_code(f"Here:\n{fence}python\nx = 1\n{fence}\nbye"), "x = 1\n")
        self.assertEqual(extract_code("plain"), "plain\n")
        ex = {"kind": "http", "price_in": 1.0, "price_out": 4.5, "max_tokens": 1000}
        base = worst_case_cost(ex, 300)
        self.assertAlmostEqual(worst_case_cost({**ex, "worst_case_factor": 4}, 300), base * 4)


class SnapshotExclude(GitCase):
    def test_harness_session_dirs_are_not_part_of_the_change(self):
        from hikitsugi import snapshot
        a = snapshot.snapshot(str(self.work), "t-a")
        (self.work / ".sakana" / "sessions").mkdir(parents=True)
        (self.work / ".sakana" / "sessions" / "x.jsonl").write_text("{}")
        (self.work / "real.txt").write_text("x")
        b = snapshot.snapshot(str(self.work), "t-b")
        self.assertEqual(snapshot.changed_files(str(self.work), a, b), ["real.txt"])


class SampleConfig(unittest.TestCase):
    def test_sample_parses_with_every_commented_block_enabled(self):
        import re
        from hikitsugi import config as cfgmod
        import tomllib
        text = re.sub(r"^# (?=\[|[a-z_]+ = )", "", cfgmod.SAMPLE, flags=re.M)
        cfg = cfgmod.from_dict(tomllib.loads(text))
        self.assertTrue({"fake", "codex", "opencode-free", "claude", "fugu", "sakana"} <= set(cfg.executors))
        self.assertEqual(cfg.quota_key("fugu"), cfg.quota_key("sakana"))


class KillLatency(Case):
    def test_injected_fault_stops_the_agent_promptly(self):
        from hikitsugi.adapters import run_process
        t0 = time.monotonic()
        p = run_process(["sleep", "30"], "", str(self.work), self.tmp / "log", 60, dict(os.environ), fault_after_s=0.3)
        self.assertTrue(p.faulted)
        self.assertLess(time.monotonic() - t0, 2.0)  # was ~6 s: zombie leader kept the group alive


class SakanaRejected(Case):
    def test_auth_failure_before_any_turn_costs_nothing(self):
        from hikitsugi.adapters import SakanaAdapter
        line = json.dumps({"type": "turn.failed", "error": {"message": "api error 401: Invalid API key"}})
        script = self.tmp / "fake-sakana"
        script.write_text(f"#!/bin/sh\ncat > /dev/null\necho '{line}'\nexit 1\n")
        script.chmod(0o755)
        ex = {"kind": "sakana", "binary": str(script), "billing": "api", "price_in": 1.0, "price_out": 4.5}
        r = SakanaAdapter("s", ex).run(RunSpec(1, 1, "hi", str(self.work), self.tmp / "log", 30))
        self.assertEqual((r.outcome, r.cost_usd, r.cost_estimated), ("error", 0.0, False))
        self.assertIn("401", r.summary)


class AcpSilentProvider(Case):
    """Regression for a real failure (2026-12-17): OpenCode free models at their usage limit hang over ACP
    with no error and finally end_turn with 0 tokens. That must hand off, not burn the full timeout."""

    def run_mode(self, mode, **ex):
        fake = Path(__file__).parent / "fixtures" / "fake_acp_agent.py"
        os.environ["FAKE_ACP"] = mode
        try:
            ad = AcpAdapter("oc", {"kind": "acp", "command": [sys.executable, str(fake)], "billing": "free",
                                   "env_passthrough": ["FAKE_ACP"], **ex})
            t0 = time.monotonic()
            r = ad.run(RunSpec(1, 1, "do it", str(self.work), self.tmp / "log", 30))
            return r, time.monotonic() - t0
        finally:
            os.environ.pop("FAKE_ACP", None)

    def test_silence_is_detected_and_labelled_stalled(self):
        r, dt = self.run_mode("silent", stall_s=1)
        self.assertEqual(r.outcome, "stalled")
        self.assertIn("stalled", r.summary)
        self.assertLess(dt, 10)

    def test_empty_turn_is_not_success(self):
        r, _ = self.run_mode("empty")
        self.assertEqual(r.outcome, "stalled")

    def test_stall_as_rate_limited_keeps_old_behaviour(self):
        r, _ = self.run_mode("silent", stall_s=1, stall_as="rate_limited")
        self.assertEqual(r.outcome, "rate_limited")
        self.assertIn("stalled", r.summary)

    def test_stall_as_error(self):
        r, _ = self.run_mode("empty", stall_as="error")
        self.assertEqual(r.outcome, "error")


class AcpPromptUsage(Case):
    def test_prompt_usage_is_recorded(self):
        fake = Path(__file__).parent / "fixtures" / "fake_acp_agent.py"
        os.environ["FAKE_ACP"] = "ok"
        try:
            r = AcpAdapter("oc", {"kind": "acp", "command": [sys.executable, str(fake)], "billing": "free",
                                   "env_passthrough": ["FAKE_ACP"]}).run(
                RunSpec(1, 1, "do it", str(self.work), self.tmp / "log", 30))
        finally:
            os.environ.pop("FAKE_ACP", None)
        self.assertEqual((r.usage["input_tokens"], r.usage["cached_input_tokens"], r.usage["output_tokens"]), (9218, 8960, 12))


class RetryAtClockTime(unittest.TestCase):
    """Real Codex usage-limit message seen 2026-12-17 15:17 JST; hikitsugi had fallen back to the default cooldown."""
    MSG = ("You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
           "https://chatgpt.com/settings/usage to purchase more credits or try again at 4:26 PM.")

    def test_clock_time_later_today(self):
        import datetime as dt
        from hikitsugi.adapters import parse_retry_after
        now = dt.datetime(2026, 12, 17, 15, 17, 30).timestamp()
        self.assertAlmostEqual(parse_retry_after(self.MSG, now=now), 69 * 60 - 30, places=3)

    def test_clock_time_passed_means_tomorrow_and_24h(self):
        import datetime as dt
        from hikitsugi.adapters import parse_retry_after
        now = dt.datetime(2026, 12, 17, 23, 0, 0).timestamp()
        self.assertAlmostEqual(parse_retry_after("try again at 1:05 AM", now=now), 2 * 3600 + 5 * 60, places=3)
        self.assertAlmostEqual(parse_retry_after("try again at 23:30", now=now), 30 * 60, places=3)
        self.assertIsNone(parse_retry_after("try again later", now=now))
        self.assertEqual(parse_retry_after("Please retry after 20s", now=now), 20.0)


class HandoffTraceMode(Case):
    """run.handoff = trace: the successor gets the diff stat and the predecessor's transcript tail, not the patch."""

    def _git(self):
        for c in (["git", "init", "-q"], ["git", "config", "user.email", "t@t"], ["git", "config", "user.name", "t"]):
            subprocess.run(c, cwd=self.work, check=True)
        (self.work / "README").write_text("x\n")
        subprocess.run(["git", "add", "-A"], cwd=self.work, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=self.work, check=True)

    def packet(self, mode):
        self._git()
        eng = self.engine({"a": [{"do": "fail", "write": {"half.py": "x = 1\n"}}], "b": [{"do": "ok"}]},
                          handoff=mode, handoff_trace_chars=500)
        tid = eng.add_task("t", "p", self.work, ["a", "b"], accept=["false"], max_attempts=1)
        got = eng.claim()
        eng.process(*got)
        return eng.context_packet(eng.task(tid))

    def test_trace_mode_has_transcript_not_patch(self):
        p = self.packet("trace")
        self.assertIn("Transcript tail of attempt", p)
        self.assertIn("half.py", p)            # diff stat stays
        self.assertNotIn("+x = 1", p)          # the patch does not

    def test_default_diff_mode_unchanged(self):
        p = self.packet("diff")
        self.assertIn("+x = 1", p)
        self.assertNotIn("Transcript tail", p)

    def test_render_codex_jsonl_keeps_tail(self):
        import shutil, tempfile
        from hikitsugi import transcript
        d = Path(tempfile.mkdtemp())
        shutil.copy(ROOT / "tests" / "fixtures" / "codex-0.177.3-exec-smoke.jsonl", d / "stdout.log")
        full = transcript.render(d, 10**6)
        self.assertTrue(full)
        self.assertNotIn('"type"', full)       # rendered, not raw JSON
        short = transcript.render(d, 20)
        self.assertTrue(short.endswith(full[-20:]))
        self.assertEqual(transcript.render(d / "missing", 100), "")

    def test_bad_mode_rejected(self):
        from hikitsugi import config as cfgmod
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.from_dict({"run": {"handoff": "notes"}})


class SnapshotExcludesCaches(Case):
    """Found in the real Codex E2E (2026-12-17): __pycache__/*.pyc showed up as changed files in the diff."""

    def test_pycache_not_in_snapshot(self):
        for c in (["git", "init", "-q"], ["git", "config", "user.email", "t@t"], ["git", "config", "user.name", "t"]):
            subprocess.run(c, cwd=self.work, check=True)
        (self.work / "a.py").write_text("x = 1\n")
        subprocess.run(["git", "add", "-A"], cwd=self.work, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=self.work, check=True)
        base = snapshot.snapshot(str(self.work), "t1-base")
        (self.work / "__pycache__").mkdir()
        (self.work / "__pycache__" / "a.cpython-313.pyc").write_bytes(b"\0")
        (self.work / "sub").mkdir()
        (self.work / "sub" / "b.pyc").write_bytes(b"\0")
        (self.work / "a.py").write_text("x = 2\n")
        post = snapshot.snapshot(str(self.work), "t1-post")
        self.assertEqual(snapshot.changed_files(str(self.work), base, post), ["a.py"])
