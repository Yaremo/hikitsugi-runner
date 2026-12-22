"""Terminal output: unverified acceptance, failure cause first, and 'exit -' for attempts without an exit code."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import unittest

from helpers import SRC, Case


class TerminalOutput(Case):
    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "hikitsugi", "--home", str(self.home), *args], cwd=self.work,
                              capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(SRC)})

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.work, check=True, capture_output=True)

    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        (self.work / "f").write_text("a")
        self.git("add", "-A")
        self.git("-c", "user.email=e@l", "-c", "user.name=e", "commit", "-qm", "i")
        self.cli("init").check_returncode()
        cfg = self.home / "config.toml"
        cfg.write_text(cfg.read_text().replace('"-m", "hikitsugi.fake_agent"]', '"-m", "hikitsugi.fake_agent"]\nenv = { PYTHONPATH = ' + json.dumps(str(SRC)) + " }", 1))

    def test_unverified_acceptance_is_marked_in_status(self):
        self.cli("add", "checked", "--prompt", "x", "-x", "fake", "--accept", "true").check_returncode()
        self.cli("add", "unchecked", "--prompt", "x", "-x", "fake").check_returncode()
        self.cli("run")
        lines = {next(t for t in ln.split() if t in ("checked", "unchecked")): ln for ln in self.cli("status").stdout.splitlines() if "accepted" in ln}
        self.assertIn("(unverified: no acceptance checks)", lines["unchecked"])
        self.assertNotIn("unverified", lines["checked"])

    def test_needs_human_reason_names_the_failed_check_first(self):
        self.cli("add", "broken", "--prompt", "x", "-x", "fake", "--accept", "false", "--max-attempts", "1").check_returncode()
        self.cli("run")
        status = self.cli("status").stdout
        reason = [ln.strip() for ln in status.splitlines() if ln.startswith("        ")]
        self.assertTrue(reason, status)
        self.assertTrue(reason[0].startswith("last attempt: the agent finished but acceptance check failed"), reason)
        show = self.cli("show", "1").stdout
        self.assertIn("reason   last attempt: the agent finished but acceptance check failed", show)

    def test_attempt_without_exit_code_prints_dash(self):
        self.cli("add", "t", "--prompt", "x", "-x", "fake", "--accept", "true").check_returncode()
        self.cli("run")
        conn = sqlite3.connect(self.home / "state.db")
        conn.execute("UPDATE attempts SET exit_code=NULL")
        conn.commit()
        conn.close()
        out = self.cli("show", "1").stdout
        self.assertIn("exit -", out)
        self.assertNotIn("exit None", out)


if __name__ == "__main__":
    unittest.main()
