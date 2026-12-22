from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
os.environ["PYTHONPATH"] = str(SRC) + os.pathsep + os.environ.get("PYTHONPATH", "")
os.environ.pop("HIKITSUGI_DEPTH", None)

from hikitsugi import config as cfgmod  # noqa: E402
from hikitsugi.engine import Engine  # noqa: E402


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


class Case(unittest.TestCase):
    """Temp home + workdir; executors are fake agents each with their own plan file."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hikitsugi-test-"))
        self.home = self.tmp / ".hikitsugi"
        self.work = self.tmp / "work"
        self.work.mkdir()
        for sub in ("1", "2", "other"):
            (self.work / sub).mkdir()
        self.clock = Clock()

    def plan(self, name, steps):
        p = self.tmp / f"plan-{name}.json"
        p.write_text(json.dumps(steps))
        return p

    def config(self, plans: dict, billing="local", total_usd=None, reserve_usd=None, groups=None, extra=None, **run):
        data = {"budget": {"total_usd": total_usd} if total_usd is not None else {},
                "run": {"retry_backoff_s": 0, "lease_s": 2, **run}, "executors": {}, "groups": groups or {}}
        for name, steps in plans.items():
            data["executors"][name] = {"kind": "shell", "billing": billing, "cooldown_s": 60,
                                       "command": [sys.executable, "-m", "hikitsugi.fake_agent", str(self.plan(name, steps))],
                                       "env": {"PYTHONPATH": str(SRC)}}  # tests run from src/, which the allowlist does not pass
            if reserve_usd is not None:
                data["executors"][name]["reserve_usd"] = reserve_usd
            data["executors"][name].update((extra or {}).get(name, {}))
        return cfgmod.from_dict(data)

    def engine(self, plans, **kw):
        return Engine(self.home, self.config(plans, **kw), clock=self.clock)

    def statuses(self, eng, tid):
        return [a["status"] for a in eng.attempts(tid)]
