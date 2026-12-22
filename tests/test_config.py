import tempfile
import tomllib
import unittest
from pathlib import Path

from helpers import ROOT, cfgmod


class ConfigKeys(unittest.TestCase):
    def test_typos_report_key_location_and_suggestion(self):
        cases = (
            ({"budegt": {}}, "budegt", "top level", "budget"),
            ({"budget": {"total_uds": 1}}, "total_uds", "budget", "total_usd"),
            ({"run": {"lease_sec": 1}}, "lease_sec", "run", "lease_s"),
            ({"groups": {"shared": {"budget_uds": 1}}}, "budget_uds", "groups.shared", "budget_usd"),
            ({"executors": {"fast": {"kind": "shell", "comand": ["true"]}}},
             "comand", "executors.fast", "command"),
            ({"executors": {"fast": {"knd": "shell", "command": ["true"]}}},
             "knd", "executors.fast", "kind"),
        )
        for data, key, location, known in cases:
            with self.subTest(location=location, key=key):
                with self.assertRaises(cfgmod.ConfigError) as error:
                    cfgmod.from_dict(data)
                message = str(error.exception)
                self.assertIn(repr(key), message)
                self.assertIn(f"in {location}", message)
                self.assertIn(f"did you mean '{known}'?", message)

    def test_load_rejects_key_from_another_executor_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hikitsugi.toml"
            path.write_text('[executors.fast]\nkind = "shell"\ncommand = ["true"]\nworst_case_factor = 4\n')
            with self.assertRaises(cfgmod.ConfigError) as error:
                cfgmod.load(path)
        message = str(error.exception)
        self.assertIn("'worst_case_factor' in executors.fast", message)
        self.assertNotIn("did you mean", message)

    def test_sample_and_benchmark_configs_load(self):
        cfg = cfgmod.from_dict(tomllib.loads(cfgmod.SAMPLE))
        self.assertIn("fake", cfg.executors)
        for path in sorted((ROOT / "bench" / "configs").glob("*.toml")):
            with self.subTest(path=path.name):
                self.assertTrue(cfgmod.load(path).executors)
