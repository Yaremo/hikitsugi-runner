"""Regressions from the independent product review before rc3."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest

from helpers import SRC, Case


class ReviewRegressions(Case):
    def cli(self, *args, cwd=None):
        return subprocess.run([sys.executable, "-m", "hikitsugi", "--home", str(self.home), *args], cwd=cwd or self.work,
                              capture_output=True, text=True, env={**__import__("os").environ, "PYTHONPATH": str(SRC)})

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.work, check=True, capture_output=True)

    def test_fresh_empty_git_repo_can_be_verified(self):
        import shutil
        shutil.rmtree(self.work / ".git", ignore_errors=True)
        self.git("init", "-q")
        self.cli("init").check_returncode()
        cfg = self.home / "config.toml"  # tests run from src/; the allowlist does not pass PYTHONPATH
        cfg.write_text(cfg.read_text().replace('"-m", "hikitsugi.fake_agent"]', '"-m", "hikitsugi.fake_agent"]\nenv = { PYTHONPATH = ' + json.dumps(str(SRC)) + " }", 1))
        self.cli("add", "smoke", "--prompt", "hi", "-x", "fake", "--accept", "true").check_returncode()
        self.cli("run")
        status = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(status[0]["state"], "accepted")

    def test_empty_accept_is_rejected(self):
        self.cli("init").check_returncode()
        for bad in ("", "   "):
            r = self.cli("add", "blank", "--prompt", "x", "-x", "fake", "--accept", bad)
            self.assertEqual(r.returncode, 2)
            self.assertIn("must not be empty", r.stderr)
        self.assertEqual(json.loads(self.cli("status", "--json").stdout), [])

    def test_invalid_numbers_are_rejected(self):
        self.cli("init").check_returncode()
        for flag, value in (("--budget-usd", "nan"), ("--budget-usd", "-1"), ("--budget-usd", "inf"),
                            ("--timeout", "nan"), ("--timeout", "0")):
            r = self.cli("add", "n", "--prompt", "x", "-x", "fake", flag, value)
            self.assertEqual(r.returncode, 2, (flag, value, r.stderr))
        self.assertEqual(json.loads(self.cli("status", "--json").stdout), [])

    def test_bad_config_numbers_and_input_files(self):
        self.cli("init").check_returncode()
        cfg = self.home / "config.toml"
        good = cfg.read_text()
        for text, msg in (("[run]\nretry_backoff_s = \"five\"\n", "run.retry_backoff_s must be"),
                          ("[budget]\ntotal_usd = nan\n", "budget.total_usd must be")):
            cfg.write_text(text)
            r = self.cli("status")
            self.assertEqual(r.returncode, 2)
            self.assertIn(msg, r.stderr)
            self.assertNotIn("Traceback", r.stderr)
        cfg.write_text(good)
        r = self.cli("add", "p", "-x", "fake", "--prompt-file", "missing.md")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot read prompt file", r.stderr)
        r = self.cli("add", "p", "-x", "fake", "--prompt", "x", "--workdir", "nonexistent")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stderr, "hikitsugi: workdir does not exist: nonexistent\n")

    def test_sample_config_is_portable(self):
        self.cli("init").check_returncode()
        text = (self.home / "config.toml").read_text()
        self.assertIn('command = ["python3", "-m", "hikitsugi.fake_agent"]', text)
        self.assertNotIn(sys.executable + '"', text)
        self.assertNotIn('permission = "allow"', text)


if __name__ == "__main__":
    unittest.main()
