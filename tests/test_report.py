import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import SRC
from hikitsugi import db


class ReportCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.home = self.work / ".hikitsugi"
        self.cli("init")
        self.conn = db.connect(self.home / "state.db")
        self.addCleanup(self.conn.close)

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "hikitsugi", "--home", str(self.home), *args],
            cwd=self.work, env={**os.environ, "PYTHONPATH": str(SRC)},
            capture_output=True, text=True, check=True,
        ).stdout

    def task(self, title):
        return json.loads(self.cli("add", title, "--prompt", "fixture", "-x", "fake", "--json"))["id"]

    def attempt(self, task_id, executor, at, *, ledger=False, cost=None):
        attempt_id = self.conn.execute(
            "INSERT INTO attempts(task_id, executor, status, started_at) VALUES (?, ?, 'running', ?)",
            (task_id, executor, at),
        ).lastrowid
        if ledger:
            self.conn.execute("UPDATE attempts SET status='error', ended_at=? WHERE id=?", (at, attempt_id))
            self.conn.execute(
                """INSERT INTO ledger(attempt_id, task_id, executor, billing, cost_usd, at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (attempt_id, task_id, executor, "subscription" if cost is None else "api", cost, at),
            )

    def test_empty_report(self):
        report = json.loads(self.cli("report", "--json"))
        self.assertEqual(report, {"tasks": [], "by_executor": {}, "total_usd": 0.0})
        self.assertIsInstance(report["total_usd"], float)

    def test_json_report_and_inclusive_since(self):
        old = self.task("Earlier task")
        current = self.task("Overnight task")
        queued = self.task("Queued task")
        db.transition(self.conn, old, "queued", "running", at=100)
        self.attempt(old, "zeta", 100, ledger=True, cost=0.125)
        db.transition(self.conn, old, "running", "needs_human", at=199, reason="Stopped")
        self.attempt(current, "zeta", 150, ledger=True, cost=0.25)
        self.attempt(current, "alpha", 160, ledger=True)
        self.attempt(current, "zeta", 180, ledger=True, cost=0.5)
        self.attempt(current, "beta", 200)
        db.transition(self.conn, current, "queued", "running", at=200, reason="Retrying")

        expected = {
            "tasks": [
                dict(id=old, title="Earlier task", state="needs_human", attempts=1,
                     executors=["zeta"], cost_usd=0.125, reason="Stopped"),
                dict(id=current, title="Overnight task", state="running", attempts=4,
                     executors=["zeta", "alpha", "beta"], cost_usd=0.75, reason="Retrying"),
                dict(id=queued, title="Queued task", state="queued", attempts=0,
                     executors=[], cost_usd=0.0, reason=None),
            ],
            "by_executor": {
                "alpha": {"attempts": 1, "cost_usd": 0.0},
                "zeta": {"attempts": 3, "cost_usd": 0.875},
            },
            "total_usd": 0.875,
        }
        report = json.loads(self.cli("report", "--json"))
        self.assertEqual(report, expected)
        self.assertIsInstance(report["tasks"][2]["cost_usd"], float)
        self.assertIsInstance(report["by_executor"]["alpha"]["cost_usd"], float)
        filtered = json.loads(self.cli("report", "--since", "200", "--json"))
        self.assertEqual(filtered, {**expected, "tasks": expected["tasks"][1:]})

    def test_text_report_uses_one_line_per_task(self):
        tid = self.task("Overnight\ntask")
        db.transition(self.conn, tid, "queued", "running", reason="Retry\npending")
        self.attempt(tid, "zeta", 100, ledger=True, cost=0.25)

        header, task, executor_total, total = self.cli("report").splitlines()
        self.assertIn("STATE", header)
        self.assertIn("running", task)
        self.assertIn("Overnight task", task)
        self.assertIn("Retry pending", task)
        self.assertIn("zeta", task)
        self.assertEqual(executor_total, "zeta: 1 att, USD 0.250000")
        self.assertEqual(total, "Total metered: USD 0.250000")
