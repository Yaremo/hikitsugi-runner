"""--json returns stored arrays as JSON arrays; report shows '-' for unmetered cost."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

from helpers import SRC, Case


class JsonAndReport(Case):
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
        self.cli("add", "t", "--prompt", "x", "-x", "fake", "--accept", "true").check_returncode()
        self.cli("run")

    def test_status_and_show_json_have_native_arrays(self):
        st = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(st[0]["executors"], ["fake"])
        self.assertEqual(st[0]["accept"], ["true"])
        self.assertIsInstance(st[0]["protect"], list)
        sh = json.loads(self.cli("show", "1", "--json").stdout)
        self.assertEqual(sh["task"]["executors"], ["fake"])
        self.assertIsInstance(sh["events"][0]["data"], (dict, list))

    def test_report_shows_dash_for_unmetered_cost(self):
        line = [ln for ln in self.cli("report").stdout.splitlines() if ln.strip().startswith("1 ")][0]
        self.assertNotIn("0.000000", line)
        self.assertIn(" - ", line)
        js = json.loads(self.cli("report", "--json").stdout)
        self.assertEqual(js["tasks"][0]["cost_usd"], 0.0)


if __name__ == "__main__":
    unittest.main()
