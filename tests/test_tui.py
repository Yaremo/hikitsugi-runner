"""Tests for the editorial zero-dependency terminal UI (hikitsugi ui / watch)."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from hikitsugi import config as cfgmod, db
from hikitsugi.engine import Engine
from hikitsugi.tui import (
    THEMES,
    UiState,
    _disp_w,
    build_canvas,
    build_handoff_rows,
    collect_snapshot,
    handle_key,
    render_ansi,
    render_frame,
    resolve_theme,
    should_use_color,
)

CFG_TOML = """
[budget]
total_usd = 5.0

[executors.primary]
kind = "shell"
command = ["true"]
billing = "subscription"
cooldown_s = 600

[executors.fallback]
kind = "shell"
command = ["true"]
billing = "api"
price_in = 1.0
price_out = 2.0
reserve_usd = 0.25
"""


class TuiTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / ".hikitsugi"
        self.home.mkdir()
        (self.home / "config.toml").write_text(CFG_TOML)
        self.work = self.root / "repo"
        self.work.mkdir()
        self.now = 1_700_000_000.0
        self.eng = Engine(self.home, cfgmod.load(self.home / "config.toml"), clock=lambda: self.now)

    def tearDown(self):
        self.eng.close()
        self._tmp.cleanup()

    def _seed_multi_state(self) -> dict[str, int]:
        ids: dict[str, int] = {}
        # 1. Accepted task after crash recovery
        t_ok = self.eng.add_task(
            "fix-parser-edge", "Fix CSV parser blank-line handling.", self.work,
            ["primary", "fallback"], accept=["python3 -m unittest"], protect=["tests/"],
            budget_usd=1.0, max_attempts=3,
        )
        ids["accepted"] = t_ok
        log_dir = self.home / "runs" / f"t{t_ok}-a2"
        log_dir.mkdir(parents=True)
        (log_dir / "accept.log").write_text("Ran 6 tests in 0.02s\n\nOK\n[exit 0]\n")
        (log_dir / "stdout.log").write_text("Patched parser.py cleanly.\n")
        (log_dir / "stderr.log").write_text("")
        with db.tx(self.eng.conn):
            db.transition(self.eng.conn, t_ok, "queued", "running", at=self.now - 90)
            self.eng.conn.execute(
                """INSERT INTO attempts(task_id, executor, status, pid, started_at, ended_at,
                   summary, pre_rev, reserved_usd, reservation_open, quota_key, billing)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (t_ok, "primary", "abandoned", 41203, self.now - 90, self.now - 75,
                 "orphan reaped", "1111aaaa", 0.0, 0, "primary", "subscription"),
            )
            db.event(self.eng.conn, "recovered", t_ok, at=self.now - 74, orphan="killed", pid=41203)
            cur = self.eng.conn.execute(
                """INSERT INTO attempts(task_id, executor, status, pid, started_at, ended_at, exit_code,
                   summary, log_dir, pre_rev, post_rev, diff_stat, session_id, reserved_usd,
                   reservation_open, quota_key, billing)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (t_ok, "primary", "accepted", 4242, self.now - 40, self.now - 12, 0,
                 "All 6 tests passed", str(log_dir), "1111aaaa", "2222bbbb",
                 "parser.py | 12 +++++---", "sess-abc123", 0.0, 0, "primary", "subscription"),
            )
            aid = cur.lastrowid
            self.eng.conn.execute(
                """INSERT INTO ledger(attempt_id, task_id, executor, model, billing,
                   input_tokens, cached_input_tokens, output_tokens, reasoning_tokens,
                   cost_usd, duration_s, at, quota_key)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (aid, t_ok, "primary", "gpt-test", "subscription", 12400, 4000, 620, 0,
                 None, 28.0, self.now - 12, "primary"),
            )
            db.transition(self.eng.conn, t_ok, "running", "verifying", at=self.now - 12)
            db.transition(self.eng.conn, t_ok, "verifying", "accepted", at=self.now - 11)

        # 2. Running task after 429 rate-limit failover with open budget reservation
        t_run = self.eng.add_task(
            "refactor-scheduler", "Simplify retry backoff.", self.work,
            ["primary", "fallback"], accept=["true"], budget_usd=2.0,
        )
        ids["running"] = t_run
        with db.tx(self.eng.conn):
            db.transition(self.eng.conn, t_run, "queued", "running", at=self.now - 15, exec_index=1,
                          lease_owner="worker-live", lease_expires=self.now + 120)
            self.eng.conn.execute(
                """INSERT INTO attempts(task_id, executor, status, pid, started_at, ended_at, exit_code,
                   summary, reserved_usd, reservation_open, quota_key, billing)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (t_run, "primary", "rate_limited", 98001, self.now - 30, self.now - 28, 1,
                 "429 cooldown", 0.0, 0, "primary", "subscription"),
            )
            self.eng.conn.execute(
                """INSERT INTO attempts(task_id, executor, status, pid, started_at, reserved_usd,
                   reservation_open, quota_key, billing)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (t_run, "fallback", "running", 98765, self.now - 15, 0.25, 1, "fallback", "api"),
            )

        # 3. Blocked budget task
        t_bud = self.eng.add_task(
            "expensive-audit", "Deep audit.", self.work, ["fallback"], budget_usd=0.05,
        )
        ids["blocked_budget"] = t_bud
        with db.tx(self.eng.conn):
            db.transition(self.eng.conn, t_bud, "queued", "blocked_budget", at=self.now - 5,
                          reason="task budget: USD 0.05 left, reserve USD 0.25")

        # 4. Needs human task
        t_hum = self.eng.add_task(
            "ambiguous-spec", "Resolve conflict.", self.work, ["primary"],
        )
        ids["needs_human"] = t_hum
        with db.tx(self.eng.conn):
            db.transition(self.eng.conn, t_hum, "queued", "needs_human", at=self.now - 3,
                          reason="protected path tests/ modified")

        # 5. Queued task
        ids["queued"] = self.eng.add_task("queued-followup", "Next item.", self.work, ["primary"])

        # Active cooldown on primary executor
        with db.tx(self.eng.conn):
            self.eng.conn.execute(
                "INSERT INTO executor_state(name, cooled_until, consecutive, reason) VALUES(?,?,?,?)",
                ("primary", self.now + 325.0, 1, "HTTP 429 rate limited"),
            )
        return ids

    def test_theme_resolution_and_color_degradation(self):
        self.assertEqual(resolve_theme("light", env={}), "light")
        self.assertEqual(resolve_theme("dark", env={"HIKITSUGI_THEME": "light"}), "dark")
        self.assertEqual(resolve_theme("auto", env={"HIKITSUGI_THEME": "light"}), "light")
        self.assertEqual(resolve_theme("auto", env={"HIKITSUGI_THEME": "dark"}), "dark")
        self.assertEqual(resolve_theme("auto", env={"COLORFGBG": "0;15"}), "light")
        self.assertEqual(resolve_theme("auto", env={"COLORFGBG": "15;0"}), "dark")
        self.assertEqual(resolve_theme("auto", env={"COLORFGBG": "7;8"}), "dark")
        self.assertEqual(resolve_theme("auto", env={}), "dark")

        self.assertFalse(should_use_color(no_color=True, env={}))
        self.assertFalse(should_use_color(no_color=False, env={"NO_COLOR": "1"}))
        self.assertFalse(should_use_color(no_color=False, env={"TERM": "dumb"}))
        self.assertTrue(should_use_color(no_color=False, env={"TERM": "xterm-256color"}))

    def test_empty_db_renders_wide_and_narrow_without_overflow(self):
        wide = render_frame(self.eng, width=120, height=30, color=False, now=self.now)
        narrow = render_frame(self.eng, width=80, height=24, color=False, now=self.now)
        self.assertIn("hikitsugi", wide)
        self.assertIn("No tasks yet.", wide)
        self.assertIn("all clear", wide)
        self.assertNotIn("\x1b[", wide)
        self.assertEqual(len(wide.splitlines()), 30)
        self.assertEqual(len(narrow.splitlines()), 24)
        for ln in wide.splitlines():
            self.assertLessEqual(_disp_w(ln), 120)
        for ln in narrow.splitlines():
            self.assertLessEqual(_disp_w(ln), 80)

    def test_triage_order_handoff_trace_and_light_dark_themes(self):
        ids = self._seed_multi_state()
        snap = collect_snapshot(self.eng, now=self.now)
        # Triage-first order: needs_human, blocked_budget, running, queued, accepted
        self.assertEqual(snap.tasks[0].id, ids["needs_human"])
        self.assertEqual(snap.tasks[1].id, ids["blocked_budget"])
        self.assertEqual(snap.tasks[2].id, ids["running"])

        # Handoff trace on crash-recovered accepted task
        st = UiState(selected_id=ids["accepted"], tab="overview", theme="dark")
        out_dark = render_ansi(build_canvas(snap, st, 120, 34), color=True, theme="dark")
        out_light = render_ansi(build_canvas(snap, st, 120, 34), color=True, theme="light")
        out_plain = render_ansi(build_canvas(snap, st, 120, 34), color=False)

        self.assertIn(THEMES["dark"]["brand"], out_dark)
        self.assertIn(THEMES["light"]["brand"], out_light)
        self.assertNotEqual(out_dark, out_light)
        self.assertNotIn("\x1b[", out_plain)

        self.assertIn("2 need attention", out_plain)
        self.assertIn("cool 5m25s", out_plain)
        self.assertIn("pid 98765", out_plain)
        self.assertIn("$0.25 held", out_plain)
        self.assertIn("HANDOFF TRACE", out_plain)
        self.assertIn("orphan pid 41203 reaped", out_plain)
        self.assertIn("1111aaaa → 2222bbbb", out_plain)

        # Handoff trace on 429 failover task
        run_task = [t for t in snap.tasks if t.id == ids["running"]][0]
        self.assertEqual(run_task.handoff_badge, "primary→fallback")
        handoff_text = "\n".join("".join(s for s, _ in r) for r in build_handoff_rows(run_task))
        self.assertIn("429 cooldown → handoff to fallback", handoff_text)

        # Handoff tab + Logs tab + file cycling
        st.tab = "attempts"
        out_att = render_ansi(build_canvas(snap, st, 120, 30), color=False)
        self.assertIn("12.4k/620", out_att)
        self.assertIn("STATE & RECOVERY EVENTS", out_att)

        st.tab = "logs"
        out_log = render_ansi(build_canvas(snap, st, 120, 30), color=False)
        self.assertIn("accept.log", out_log)
        self.assertIn("Ran 6 tests", out_log)
        handle_key(st, snap, self.eng, "f")
        self.assertEqual(st.log_file, "stderr.log")
        handle_key(st, snap, self.eng, "f")
        self.assertEqual(st.log_file, "stdout.log")

    def test_keyboard_navigation_theme_toggle_help_recover_and_cancel(self):
        t_stale = self.eng.add_task("stale-worker-task", "Will be recovered.", self.work, ["primary"])
        t_queued = self.eng.add_task("cancel-me", "Will be cancelled.", self.work, ["primary"])
        with db.tx(self.eng.conn):
            db.transition(self.eng.conn, t_stale, "queued", "running", at=self.now - 300,
                          lease_owner="dead-worker", lease_expires=self.now - 60)

        snap = collect_snapshot(self.eng, now=self.now)
        st = UiState(theme="dark")
        self.assertEqual(snap.tasks[0].id, t_stale)
        self.assertEqual(snap.tasks[1].id, t_queued)

        # Theme toggle via 't'
        handle_key(st, snap, self.eng, "t")
        self.assertEqual(st.theme, "light")
        self.assertIn("theme: light", st.toast or "")
        handle_key(st, snap, self.eng, "t")
        self.assertEqual(st.theme, "dark")

        # Navigate, switch tab, toggle help
        handle_key(st, snap, self.eng, "j")
        self.assertEqual(st.selected_id, t_queued)
        handle_key(st, snap, self.eng, "\t")
        self.assertEqual(st.tab, "attempts")
        handle_key(st, snap, self.eng, "?")
        self.assertTrue(st.show_help)
        help_frame = render_ansi(build_canvas(snap, st, 100, 28), color=False)
        self.assertIn("Keybindings", help_frame)
        handle_key(st, snap, self.eng, "x")
        self.assertFalse(st.show_help)

        # Real cancel via 'c'
        self.assertTrue(handle_key(st, snap, self.eng, "c"))
        self.assertEqual(self.eng.task(t_queued)["state"], "cancelled")

        # Real recover via 'R'
        snap = collect_snapshot(self.eng, now=self.now)
        self.assertTrue(handle_key(st, snap, self.eng, "R"))
        self.assertEqual(self.eng.task(t_stale)["state"], "queued")

        handle_key(st, snap, self.eng, "q")
        self.assertTrue(st.quit)

    def test_cjk_alignment_narrow_80x24_and_log_scroll(self):
        ids = self._seed_multi_state()
        t_cjk = self.eng.add_task("修复中文边界对齐测试", "中文说明内容", self.work, ["primary"])
        log_dir = self.home / "runs" / f"t{ids['accepted']}-a2"
        (log_dir / "accept.log").write_text("\n".join(f"line-{i}" for i in range(1, 31)) + "\n")
        snap = collect_snapshot(self.eng, now=self.now)
        st = UiState(selected_id=t_cjk, tab="overview")
        narrow = render_ansi(build_canvas(snap, st, 80, 24), color=False)
        self.assertEqual(len(narrow.splitlines()), 24)
        for ln in narrow.splitlines():
            self.assertLessEqual(_disp_w(ln), 80)
        self.assertIn("修复中文", narrow)

        st = UiState(selected_id=ids["accepted"], tab="logs")
        frame_tail = render_ansi(build_canvas(snap, st, 100, 20), color=False)
        self.assertIn("line-30", frame_tail)
        handle_key(st, snap, self.eng, "d")
        self.assertGreater(st.log_scroll, 0)
        frame_up = render_ansi(build_canvas(snap, st, 100, 20), color=False)
        self.assertNotIn("line-30", frame_up)
        handle_key(st, snap, self.eng, "u")
        self.assertEqual(st.log_scroll, 0)

    def test_cli_ui_themes_and_watch_once_modes(self):
        self._seed_multi_state()
        base_env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}

        p_light = subprocess.run(
            [sys.executable, "-m", "hikitsugi", "--home", str(self.home),
             "ui", "--once", "--theme", "light", "--width", "100", "--height", "26"],
            capture_output=True, text=True, env=base_env, check=False,
        )
        self.assertEqual(p_light.returncode, 0, p_light.stderr)
        self.assertIn(THEMES["light"]["brand"], p_light.stdout)

        p_nocolor = subprocess.run(
            [sys.executable, "-m", "hikitsugi", "--home", str(self.home),
             "watch", "--once", "--no-color", "--tab", "logs", "--width", "80", "--height", "24"],
            capture_output=True, text=True, env=base_env, check=False,
        )
        self.assertEqual(p_nocolor.returncode, 0, p_nocolor.stderr)
        self.assertNotIn("\x1b[", p_nocolor.stdout)
        self.assertIn("3 Logs", p_nocolor.stdout)

        p_env = subprocess.run(
            [sys.executable, "-m", "hikitsugi", "--home", str(self.home),
             "ui", "--once", "--width", "100", "--height", "24"],
            capture_output=True, text=True, env={**base_env, "NO_COLOR": "1"}, check=False,
        )
        self.assertEqual(p_env.returncode, 0, p_env.stderr)
        self.assertNotIn("\x1b[", p_env.stdout)


if __name__ == "__main__":
    unittest.main()
