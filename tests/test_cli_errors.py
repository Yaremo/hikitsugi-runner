"""Exit codes and JSON errors: run exits 3 when tasks need a human; errors with --json are JSON."""
from __future__ import annotations

import json
import unittest

from test_json_and_report import JsonAndReport


class CliErrors(JsonAndReport):
    def setUp(self):
        super().setUp()  # one accepted task "t"

    def test_run_exit_code_reflects_needs_human(self):
        self.assertEqual(self.cli("run").returncode, 0)
        self.cli("add", "broken", "--prompt", "x", "-x", "fake", "--accept", "false", "--max-attempts", "1").check_returncode()
        self.assertEqual(self.cli("run").returncode, 3)
        self.assertEqual(self.cli("run").returncode, 3)  # still needs a human
        self.cli("cancel", "2").check_returncode()
        self.assertEqual(self.cli("run").returncode, 0)

    def test_errors_are_json_with_json_flag(self):
        r = self.cli("show", "999", "--json")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout), {"error": "task 999 not found"})
        r = self.cli("show", "999")
        self.assertEqual(r.stderr, "hikitsugi: task 999 not found\n")


if __name__ == "__main__":
    unittest.main()
