import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import helpers  # sets up the local package import
from hikitsugi.cli import main


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.enterContext(patch.dict(os.environ, {"PATH": str(self.bin)}, clear=True))

    def executable(self, name):
        path = self.bin / name
        path.write_text("#!/bin/sh\nprintf 'unexpected launch\\n'\n")
        path.chmod(0o755)

    def doctor(self, *flags):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--home", str(self.home), "doctor", *flags])
        self.assertFalse((self.home / "state.db").exists())
        return code, output.getvalue()

    def test_json_success_resolves_every_executor_kind(self):
        for name in ("codex", "claude", "sakana", "custom-codex", "runner", "acp-agent"):
            self.executable(name)
        (self.home / "config.toml").write_text("""
[executors.shell]
kind = "shell"
command = ["runner", "ignored"]
[executors.sakana]
kind = "sakana"
[executors.http]
kind = "http"
base_url = "https://example.invalid"
model = "test"
api_key_env = "DOCTOR_KEY"
max_tokens = 1
price_in = 0
price_out = 0
[executors.custom]
kind = "codex"
binary = "custom-codex"
[executors.codex]
kind = "codex"
[executors.claude]
kind = "claude"
[executors.acp]
kind = "acp"
command = ["acp-agent", "acp"]
""")
        os.environ["DOCTOR_KEY"] = "dummy-doctor-test-value"
        code, output = self.doctor("--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output), {
            "ok": True,
            "executors": [
                {"name": name, "kind": kind, "binary": binary, "found": True,
                 "env": env, "ok": True, "problems": [], "env_inherit": "allowlist", "env_passthrough": [],
                 **({"acp_permissions": "deny"} if kind == "acp" else {})}
                for name, kind, binary, env in (
                    ("acp", "acp", "acp-agent", {}),
                    ("claude", "claude", "claude", {}),
                    ("codex", "codex", "codex", {}),
                    ("custom", "codex", "custom-codex", {}),
                    ("http", "http", None, {"DOCTOR_KEY": True}),
                    ("sakana", "sakana", "sakana", {}),
                    ("shell", "shell", "runner", {}),
                )
            ],
            "warnings": [],
        })

    def test_reports_unavailable_binary_and_missing_or_empty_environment(self):
        self.executable("runner")
        (self.home / "config.toml").write_text("""
[executors.ready]
kind = "shell"
command = ["runner"]
[executors.broken]
kind = "shell"
command = ["missing-runner"]
env_required = ["DOCTOR_EMPTY", "DOCTOR_MISSING", "DOCTOR_SET"]
[executors.env_only]
kind = "shell"
command = ["runner"]
env_required = ["DOCTOR_MISSING"]
""")
        os.environ.update(DOCTOR_EMPTY="", DOCTOR_SET="dummy-doctor-test-value")
        code, output = self.doctor("--json")
        self.assertEqual(code, 1)
        report = json.loads(output)
        self.assertFalse(report["ok"])
        broken, env_only, ready = report["executors"]
        self.assertEqual(broken["name"], "broken")
        self.assertFalse(broken["found"])
        self.assertFalse(broken["ok"])
        self.assertEqual(broken["env"], {
            "DOCTOR_EMPTY": False, "DOCTOR_MISSING": False, "DOCTOR_SET": True,
        })
        self.assertEqual(len(broken["problems"]), 3)
        for item in ("missing-runner", "DOCTOR_EMPTY", "DOCTOR_MISSING"):
            self.assertTrue(any(item in problem for problem in broken["problems"]))
        self.assertTrue(env_only["found"])
        self.assertFalse(env_only["ok"])
        self.assertTrue(ready["ok"])
        self.assertNotIn(os.environ["DOCTOR_SET"], output)

        code, output = self.doctor()
        self.assertEqual(code, 1)
        lines = output.splitlines()
        self.assertEqual([line.split()[0] for line in lines], ["broken", "env_only", "ready"])
        for item in ("missing-runner", "DOCTOR_EMPTY", "DOCTOR_MISSING"):
            self.assertIn(item, lines[0])
        self.assertIn("ok", lines[2])
        self.assertNotIn(os.environ["DOCTOR_SET"], output)
