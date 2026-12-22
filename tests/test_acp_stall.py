"""ACP stall handling (regression for the lab2 DeepSeek arm d, 2026-12-17):
a stall is labelled as a stall, and work left behind by a stalled or timed-out agent is still verified."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from helpers import SRC, Case
from hikitsugi.acp import AcpAdapter
from hikitsugi.adapters import RunSpec

FAKE = Path(__file__).parent / "fixtures" / "fake_acp_agent.py"


class AcpStall(Case):
    def adapter_run(self, mode, timeout=30, **ex):
        os.environ["FAKE_ACP"] = mode
        try:
            ad = AcpAdapter("oc", {"kind": "acp", "command": [sys.executable, str(FAKE)], "billing": "free",
                                   "env_passthrough": ["FAKE_ACP"], **ex})
            return ad.run(RunSpec(1, 1, "do it", str(self.work), self.tmp / "log", timeout))
        finally:
            os.environ.pop("FAKE_ACP", None)

    def test_thought_and_tool_updates_reset_the_stall_timer(self):
        # the agent keeps working for ~3 s, sending only thought chunks and tool updates, longer than stall_s
        r = self.adapter_run("busy_quiet_updates", stall_s=1)
        self.assertEqual(r.outcome, "ok", r.summary)

    def test_stall_is_labelled_stalled_not_rate_limited(self):
        r = self.adapter_run("silent", stall_s=1)
        self.assertEqual(r.outcome, "stalled")
        self.assertIn("stalled", r.summary)

    # ---- engine level: a task whose agent stops after doing the work
    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "hikitsugi", "--home", str(self.home), *args], cwd=self.work,
                              capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(SRC), "FAKE_ACP": self.mode})

    def setup_repo(self, mode, timeout=30, stall_s=1):
        self.mode = mode
        for args in (("init", "-q"),):
            subprocess.run(["git", *args], cwd=self.work, check=True)
        (self.work / "f").write_text("a")
        subprocess.run(["git", "add", "-A"], cwd=self.work, check=True)
        subprocess.run(["git", "-c", "user.email=e@l", "-c", "user.name=e", "commit", "-qm", "i"], cwd=self.work, check=True)
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "config.toml").write_text(
            "[run]\nretry_backoff_s = 0\n\n[executors.oc]\nkind = \"acp\"\nbilling = \"free\"\n"
            f"command = [{json.dumps(sys.executable)}, {json.dumps(str(FAKE))}]\n"
            f"stall_s = {stall_s}\nenv_passthrough = [\"FAKE_ACP\"]\n")

    def state(self):
        return json.loads(self.cli("status", "--json").stdout)[0]

    def test_stalled_agent_that_did_the_work_is_accepted_with_a_note(self):
        self.setup_repo("work_then_silent")
        self.cli("add", "t", "--prompt", "x", "-x", "oc", "--accept", "test -f out.txt", "--max-attempts", "1")
        self.cli("run")
        t = self.state()
        self.assertEqual(t["state"], "accepted", t)
        self.assertIn("stall", (t["reason"] or "").lower())
        show = self.cli("show", "1").stdout
        self.assertIn("stalled", show)
        self.assertNotIn("rate_limited", show)

    def test_stalled_agent_without_the_work_is_not_accepted(self):
        self.setup_repo("silent")
        self.cli("add", "t", "--prompt", "x", "-x", "oc", "--accept", "test -f out.txt", "--max-attempts", "1")
        self.cli("run")
        self.assertNotEqual(self.state()["state"], "accepted")

    def test_timed_out_agent_that_did_the_work_is_accepted_with_a_note(self):
        self.setup_repo("work_then_silent", timeout=3, stall_s=60)
        self.cli("add", "t", "--prompt", "x", "-x", "oc", "--accept", "test -f out.txt", "--max-attempts", "1", "--timeout", "3")
        self.cli("run")
        t = self.state()
        self.assertEqual(t["state"], "accepted", t)
        self.assertIn("timeout", (t["reason"] or "").lower())

    def test_stopped_agent_that_changed_nothing_is_not_salvaged(self):
        # "true" would pass on the untouched tree; without a change there is nothing to salvage
        self.setup_repo("silent")
        self.cli("add", "t", "--prompt", "x", "-x", "oc", "--accept", "true", "--max-attempts", "1")
        self.cli("run")
        self.assertNotEqual(self.state()["state"], "accepted")


if __name__ == "__main__":
    unittest.main()
