"""The benchmark harness itself must work end to end (scripted executors, no model calls)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bench"))

try:
    import run_bench  # noqa: E402
except ImportError:  # the release sdist ships without bench/
    run_bench = None


@unittest.skipIf(run_bench is None, "bench/ not present (release sdist)")
class BenchHarness(unittest.TestCase):
    def test_fake_run_covers_all_scenarios(self):
        with tempfile.TemporaryDirectory(prefix="hikitsugi-bench-") as d:
            rc = run_bench.main(["--fake", "--out", d])
            rows = json.loads((Path(d) / "results.json").read_text())
        self.assertEqual(rc, 0)
        by = {r["scenario"]: r for r in rows}
        self.assertEqual(len({r["baseline"] for r in rows}), 1)  # identical starting snapshot
        self.assertEqual([a["status"] for a in by["single"]["attempts"]], ["accepted"])
        self.assertEqual([(a["executor"], a["status"]) for a in by["wait_resume"]["attempts"]],
                         [("fake-primary", "rate_limited"), ("fake-primary", "accepted")])
        self.assertEqual([(a["executor"], a["status"]) for a in by["handoff"]["attempts"]],
                         [("fake-primary", "rate_limited"), ("fake-fallback", "accepted")])
        self.assertLess(by["handoff"]["wall_s"], by["wait_resume"]["wall_s"])
        self.assertTrue(all(r["recheck_pass"] for r in rows))


if __name__ == "__main__":
    unittest.main()
