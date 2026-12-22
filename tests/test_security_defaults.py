"""rc2 security defaults: agent environment allowlist and ACP permission default deny."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import SRC, Case
from hikitsugi import config as cfgmod
from hikitsugi.acp import AcpAdapter, acp_permission_policy
from hikitsugi.adapters import RunSpec

FIX = Path(__file__).parent / "fixtures"
SECRET = "HK_TEST_UNDECLARED_SECRET"


class EnvAllowlist(Case):
    def dump_executor(self, out: Path, **extra):
        code = f"import os, json; open({str(out)!r}, 'w').write(json.dumps(sorted(os.environ)))"
        return {"kind": "shell", "billing": "local", "command": [sys.executable, "-c", code], **extra}

    def run_one(self, run=None, **extra):
        out = self.tmp / f"env-{len(list(self.tmp.glob('env-*')))}.json"
        cfg = cfgmod.from_dict({"run": run or {}, "executors": {"dump": self.dump_executor(out, **extra)}})
        eng = self.engine_from(cfg)
        tid = eng.add_task("env", "dump env", self.work, ["dump"], accept=["true"])
        eng.run()
        self.assertIn(eng.task(tid)["state"], ("accepted", "needs_human", "failed"))
        return set(json.loads(out.read_text()))

    def engine_from(self, cfg):
        from hikitsugi.engine import Engine
        return Engine(self.home, cfg, clock=self.clock)

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {SECRET: "not-a-real-secret", "HK_TEST_DECLARED": "x",
                                                       "HK_TEST_PASS": "y", "LC_TEST": "z"}))

    def test_undeclared_secret_does_not_reach_agent(self):
        names = self.run_one()
        self.assertNotIn(SECRET, names)
        self.assertNotIn("HK_TEST_DECLARED", names)
        self.assertIn("PATH", names)
        self.assertIn("HOME", names)
        self.assertIn("LC_TEST", names)
        self.assertIn("HIKITSUGI_ATTEMPT", names)
        self.assertNotIn("PYTHONPATH", names)

    def test_declared_and_passthrough_variables_are_passed(self):
        self.assertIn("HK_TEST_DECLARED", self.run_one(env_required=["HK_TEST_DECLARED"]))
        self.assertIn("HK_TEST_PASS", self.run_one(env_passthrough=["HK_TEST_PASS"]))
        self.assertIn("HK_TEST_PASS", self.run_one(run={"env_passthrough": ["HK_TEST_PASS"]}))
        self.assertNotIn(SECRET, self.run_one(run={"env_passthrough": ["HK_TEST_PASS"]}))

    def test_executor_env_table_is_applied_and_can_reference_other_variables(self):
        out = self.tmp / "table.json"
        code = f"import os, json; open({str(out)!r}, 'w').write(json.dumps(dict(os.environ)))"
        cfg = cfgmod.from_dict({"executors": {"dump": {"kind": "shell", "billing": "local",
                               "command": [sys.executable, "-c", code],
                               "env": {"MAPPED_KEY": "$HK_TEST_DECLARED", "LITERAL": "v"}}}})
        eng = self.engine_from(cfg)
        eng.add_task("env", "dump env", self.work, ["dump"], accept=["true"])
        eng.run()
        env = json.loads(out.read_text())
        self.assertEqual((env["MAPPED_KEY"], env["LITERAL"]), ("x", "v"))
        self.assertNotIn(SECRET, env)

    def test_opt_out_inherits_everything(self):
        self.assertIn(SECRET, self.run_one(run={"env_inherit": "all"}))
        self.assertIn(SECRET, self.run_one(env_inherit="all"))
        self.assertNotIn(SECRET, self.run_one(run={"env_inherit": "all"}, env_inherit="allowlist"))

    def test_invalid_values_are_config_errors(self):
        for data in ({"run": {"env_inherit": "some"}}, {"run": {"env_passthrough": "A"}},
                     {"executors": {"a": {"kind": "shell", "command": ["true"], "env_passthrough": [1]}}}):
            with self.assertRaises(cfgmod.ConfigError):
                cfgmod.from_dict(data)


class DoctorShowsSecuritySettings(Case):
    def doctor(self, text):
        import subprocess
        (self.home).mkdir(exist_ok=True)
        (self.home / "config.toml").write_text(text)
        r = subprocess.run([sys.executable, "-m", "hikitsugi", "--home", str(self.home), "doctor", "--json"],
                           capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(SRC)})
        return json.loads(r.stdout)

    def test_doctor_reports_env_policy_and_acp_permissions(self):
        d = self.doctor('[executors.a]\nkind = "shell"\ncommand = ["true"]\n'
                        '[executors.b]\nkind = "acp"\ncommand = ["true"]\nacp_permissions = "allow_read"\n')
        by = {e["name"]: e for e in d["executors"]}
        self.assertEqual(by["a"]["env_inherit"], "allowlist")
        self.assertNotIn("acp_permissions", by["a"])
        self.assertEqual(by["b"]["acp_permissions"], "allow_read")
        self.assertEqual(d["warnings"], [])

    def test_doctor_warns_on_env_inherit_all(self):
        d = self.doctor('[run]\nenv_inherit = "all"\n[executors.a]\nkind = "shell"\ncommand = ["true"]\n')
        self.assertEqual(d["executors"][0]["env_inherit"], "all")
        self.assertTrue(any("env_inherit" in w for w in d["warnings"]))


class AcpPermissionDefaults(unittest.TestCase):
    def choose(self, kind=None, **ex):
        params = {"options": [{"optionId": "a1", "kind": "allow_once"}, {"optionId": "r1", "kind": "reject_once"}]}
        if kind:
            params["toolCall"] = {"toolCallId": "c", "kind": kind}
        return AcpAdapter("x", ex)._permission(params)["outcome"]["optionId"]

    def test_default_is_deny(self):
        self.assertEqual(acp_permission_policy({}), "deny")
        self.assertEqual(self.choose("edit"), "r1")
        self.assertEqual(self.choose("read"), "r1")

    def test_allow_and_allow_read(self):
        self.assertEqual(self.choose("edit", acp_permissions="allow"), "a1")
        self.assertEqual(self.choose("read", acp_permissions="allow_read"), "a1")
        self.assertEqual(self.choose("search", acp_permissions="allow_read"), "a1")
        self.assertEqual(self.choose("edit", acp_permissions="allow_read"), "r1")
        self.assertEqual(self.choose("execute", acp_permissions="allow_read"), "r1")
        self.assertEqual(self.choose(None, acp_permissions="allow_read"), "r1")  # unlabelled: deny

    def test_legacy_permission_key(self):
        self.assertEqual(acp_permission_policy({"permission": "allow"}), "allow")
        self.assertEqual(acp_permission_policy({"permission": "reject"}), "deny")
        self.assertEqual(acp_permission_policy({"permission": "allow", "acp_permissions": "deny"}), "deny")

    def test_invalid_value_is_config_error(self):
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.from_dict({"executors": {"a": {"kind": "acp", "command": ["true"], "acp_permissions": "ask"}}})


if __name__ == "__main__":
    unittest.main()
