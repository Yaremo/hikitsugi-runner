"""Injected rate limit after the agent's first workdir change (benchmark cohort 2 mechanism)."""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import Case  # noqa: E402

from hikitsugi.adapters import run_process  # noqa: E402


class FaultAfterChange(Case):
    def test_fires_after_first_change_and_keeps_the_partial_file(self):
        t0 = time.monotonic()
        p = run_process(["sh", "-c", "sleep 1.5; echo partial > out.txt; sleep 30"], "", str(self.work),
                        self.tmp / "log", 60, dict(os.environ), fault_on_change_s=0.5)
        self.assertTrue(p.faulted)
        self.assertEqual(p.fault_trigger, "change")
        self.assertGreaterEqual(p.change_at_s, 1.3)
        self.assertLess(time.monotonic() - t0, 4.0)
        self.assertEqual((self.work / "out.txt").read_text(), "partial\n")

    def test_no_change_means_no_fault(self):
        p = run_process(["sh", "-c", "sleep 0.5; echo done"], "", str(self.work), self.tmp / "log", 60,
                        dict(os.environ), fault_on_change_s=0.5)
        self.assertFalse(p.faulted)
        self.assertEqual(p.code, 0)

    def test_ignored_dirs_do_not_count_as_change(self):
        p = run_process(["sh", "-c", "mkdir -p __pycache__ && echo x > __pycache__/a.pyc; sleep 1"], "", str(self.work),
                        self.tmp / "log", 60, dict(os.environ), fault_on_change_s=0.2)
        self.assertFalse(p.faulted)

    def test_engine_passes_change_trigger_to_codex_spec(self):
        eng = self.engine({"a": [{"do": "ok"}]}, extra={"a": {"fault": {"after_first_change_s": 2, "retry_after_s": 5}}})
        tid = eng.add_task("t", "p", self.work, ["a"])
        self.assertEqual(eng._fault_for(tid, "a"), (None, 5.0))


if __name__ == "__main__":
    unittest.main()
