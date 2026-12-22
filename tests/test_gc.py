import io
import json
import shutil
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from test_m1 import GitCase, git

from hikitsugi import cli, config, db


class SnapshotGC(GitCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.cli_args = ["--home", str(self.home)]
        self.eng = self.engine({"a": []})
        self.addCleanup(self.eng.close)
        (self.home / "config.toml").write_text(config.SAMPLE)

    def add_task(self, workdir=None):
        return self.eng.add_task("task", "prompt", workdir or self.work, ["a"])

    def gc_json(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main([*self.cli_args, "gc", "--json", *args]), 0)
        return json.loads(output.getvalue())

    def refs(self):
        return git(self.work, "for-each-ref", "--format=%(refname)", "refs/hikitsugi").splitlines()

    def test_collects_only_finished_tasks_and_preserves_user_git_state(self):
        states = ["accepted", "rejected", "cancelled", "running", "verifying",
                  "needs_human", "blocked_budget", *(["queued"] * 5)]
        removed, kept = [], ["refs/hikitsugi/t1", "refs/hikitsugi/t1other-base"]
        # A rejected task can be present in the store even though current workers
        # use rejected for attempts and move their tasks to another state.
        allowed = {"verifying": db.ALLOWED["verifying"] | {"rejected"}}
        with patch.dict(db.ALLOWED, allowed):
            for state in states:
                task_id = self.add_task()
                current = "queued"
                path = {
                    "accepted": ["running", "verifying", "accepted"],
                    "rejected": ["running", "verifying", "rejected"],
                    "verifying": ["running", "verifying"],
                    "queued": [],
                }.get(state, [state])
                for target in path:
                    db.transition(self.eng.conn, task_id, current, target)
                    current = target
                refs = removed if state in {"accepted", "rejected", "cancelled"} else kept
                refs.append(f"refs/hikitsugi/t{task_id}-base")
        self.assertIn("refs/hikitsugi/t12-base", kept)
        removed.append("refs/hikitsugi/t1-attempts/post")
        for ref in removed + kept:
            git(self.work, "update-ref", ref, "HEAD")
        git(self.work, "pack-refs", "--all")

        branch = git(self.work, "symbolic-ref", "HEAD").strip()
        symbolic = "refs/hikitsugi/t1-symbolic"
        git(self.work, "symbolic-ref", symbolic, branch)
        removed.append(symbolic)
        (self.work / "app.py").write_text("staged change\n")
        git(self.work, "add", "app.py")
        (self.work / "app.py").write_text("unstaged change\n")
        (self.work / "untracked").write_text("untracked change\n")
        index = (self.work / ".git" / "index").read_bytes()
        head = git(self.work, "rev-parse", "HEAD")
        branches = git(self.work, "show-ref", "--heads")

        self.assertEqual(self.gc_json("--dry-run"), {"deleted": sorted(removed), "dry_run": True})
        self.assertEqual(self.refs(), sorted(removed + kept))
        self.assertEqual(self.gc_json(), {"deleted": sorted(removed), "dry_run": False})
        self.assertEqual(self.refs(), sorted(kept))
        self.assertEqual(self.gc_json(), {"deleted": [], "dry_run": False})
        self.assertEqual(git(self.work, "symbolic-ref", "HEAD").strip(), branch)
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.work, "show-ref", "--heads"), branches)
        self.assertEqual((self.work / ".git" / "index").read_bytes(), index)
        self.assertEqual((self.work / "app.py").read_text(), "unstaged change\n")
        self.assertEqual((self.work / "untracked").read_text(), "untracked change\n")

    def test_skips_missing_and_non_git_workdirs(self):
        missing = self.tmp / "missing"
        plain = self.tmp / "plain"
        for workdir in (missing, plain):
            workdir.mkdir()
            self.eng.cancel(self.add_task(workdir))
        missing.rmdir()
        finished = self.add_task(self.work / "1")
        self.eng.cancel(finished)
        ref = f"refs/hikitsugi/t{finished}-base"
        git(self.work, "update-ref", ref, "HEAD")
        self.assertEqual(self.gc_json(), {"deleted": [ref], "dry_run": False})
        self.assertEqual(self.refs(), [])

    def test_ref_lock_failure_leaves_the_transaction_retryable(self):
        task_id = self.add_task()
        self.eng.cancel(task_id)
        refs = [f"refs/hikitsugi/t{task_id}-{name}" for name in ("base", "post")]
        for ref in refs:
            git(self.work, "update-ref", ref, "HEAD")
        lock = self.work / ".git" / f"{refs[1]}.lock"
        lock.touch()
        error = io.StringIO()
        with redirect_stderr(error), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([*self.cli_args, "gc", "--json"]), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("gc failed", error.getvalue())
        self.assertIn("cannot lock ref", error.getvalue())
        self.assertEqual(self.refs(), refs)
        lock.unlink()
        self.assertEqual(self.gc_json(), {"deleted": refs, "dry_run": False})
