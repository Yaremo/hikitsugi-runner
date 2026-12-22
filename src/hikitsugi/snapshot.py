"""Non-destructive git snapshots of a checkout.

A snapshot is a commit object built from a temporary index (HEAD + every non-ignored file in the
working tree), stored under refs/hikitsugi/. The user's index, HEAD, branches and working tree are
never touched, so pre-existing user edits stay recoverable from the baseline ref."""
from __future__ import annotations

import fnmatch
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path

IDENT = {"GIT_AUTHOR_NAME": "hikitsugi", "GIT_AUTHOR_EMAIL": "hikitsugi@localhost",
         "GIT_COMMITTER_NAME": "hikitsugi", "GIT_COMMITTER_EMAIL": "hikitsugi@localhost"}


class SnapshotError(RuntimeError):
    pass


def _git(workdir: str, *args: str, env: dict | None = None, check: bool = True, binary: bool = False,
         input: bytes | None = None):
    p = subprocess.run(["git", "-C", workdir, *args], capture_output=True, text=not binary,
                       env={**os.environ, **(env or {})}, input=input)
    if check and p.returncode != 0:
        err = p.stderr if not binary else p.stderr.decode(errors="replace")
        raise SnapshotError(f"git {' '.join(args)}: {err.strip()[:300]}")
    return p


def is_git(workdir: str) -> bool:
    p = _git(workdir, "rev-parse", "--is-inside-work-tree", check=False)
    return p.returncode == 0 and p.stdout.strip() == "true"


def toplevel(workdir: str) -> str:
    return _git(workdir, "rev-parse", "--show-toplevel").stdout.strip()


def prefix(workdir: str) -> str:
    return _git(workdir, "rev-parse", "--show-prefix").stdout.strip()


# Harness state that lands in the workdir (session transcripts etc.) is not part of the agent's change.
EXCLUDE = (".sakana", ".hikitsugi", ".claude/projects")
EXCLUDE_GLOB = ("**/__pycache__/**", "**/*.pyc")   # interpreter caches are never task output


def snapshot(workdir: str, ref: str, message: str = "") -> str:
    """Commit the current working tree (incl. untracked, excl. ignored) to refs/hikitsugi/<ref>."""
    top = toplevel(workdir)
    head = _git(top, "rev-parse", "--verify", "-q", "HEAD", check=False).stdout.strip()
    with tempfile.TemporaryDirectory(prefix="hikitsugi-idx-") as d:
        env = {**IDENT, "GIT_INDEX_FILE": str(Path(d) / "index")}
        if head:
            _git(top, "read-tree", head, env=env)
        _git(top, "add", "-A", "--", ".", *[f":(exclude){p}" for p in EXCLUDE],
             *[f":(exclude,glob){p}" for p in EXCLUDE_GLOB], env=env)
        tree = _git(top, "write-tree", env=env).stdout.strip()
    args = ["commit-tree", tree, "-m", message or f"hikitsugi snapshot {ref}"]
    if head:
        args[2:2] = ["-p", head]
    rev = _git(top, *args, env=IDENT).stdout.strip()
    _git(top, "update-ref", f"refs/hikitsugi/{ref}", rev)
    return rev


def gc_refs(workdir: str, task_ids: set[int], *, dry_run: bool) -> list[str]:
    """List or remove snapshot refs for these tasks in one workdir."""
    if _git(workdir, "rev-parse", "--git-dir", check=False).returncode != 0:
        return []
    namespace = "refs/hikitsugi/"
    prefixes = {f"t{task_id}" for task_id in task_ids}
    out = _git(workdir, "for-each-ref", "--format=%(refname)", namespace, binary=True).stdout
    refs = []
    for ref in os.fsdecode(out).split("\n"):
        task, separator, _ = ref.removeprefix(namespace).partition("-")
        if separator and task in prefixes:
            refs.append(ref)
    if refs and not dry_run:
        # Delete symbolic refs themselves and keep repository hooks out of the ref transaction.
        commands = "".join(f"option no-deref\ndelete {ref}\n" for ref in refs)
        _git(workdir, "-c", "core.hooksPath=/dev/null", "update-ref", "--stdin",
             binary=True, input=os.fsencode(commands))
    return refs


def changed_files(workdir: str, a: str, b: str) -> list[str]:
    out = _git(workdir, "diff", "--name-only", "--no-renames", "-z", a, b, binary=True).stdout
    return [os.fsdecode(path) for path in out.split(b"\0") if path]


def diff(workdir: str, a: str, b: str, limit: int = 4000) -> tuple[str, str]:
    """(stat, patch) between two revisions; the patch is truncated to limit characters."""
    stat = _git(workdir, "diff", "--stat=100", a, b).stdout.strip()
    patch = _git(workdir, "diff", "--no-color", a, b).stdout
    if len(patch) > limit:
        patch = patch[:limit] + f"\n... [patch truncated, {len(patch) - limit} more characters]\n"
    return stat, patch


def protected_violations(files: list[str], patterns: list[str]) -> list[str]:
    hits = []
    for f in files:
        for pat in patterns:
            if fnmatch.fnmatch(f, pat) or f == pat.rstrip("/") or f.startswith(pat.rstrip("/") + "/"):
                hits.append(f)
                break
    return hits


def _has_no_files(data: bytes) -> bool:
    """True for an archive with no entries: git archive of an empty tree writes a pax global header
    followed by zero blocks, which tarfile rejects as 'end of file header'."""
    offset = 0
    while offset + 512 <= len(data):
        block = data[offset:offset + 512]
        if block.strip(b"\0"):
            name = block[:100].rstrip(b"\0")
            if name != b"pax_global_header" and not name.startswith(b"././@"):
                return False
            size = int(block[124:136].strip(b"\0 ") or b"0", 8)
            offset += 512 * (1 + (size + 511) // 512)
        else:
            offset += 512
    return True


def pinned_copy(workdir: str, rev: str, dest: str) -> str:
    """Extract exactly <rev> into dest (git archive, no repo metadata) and return the directory
    that corresponds to workdir inside it. Acceptance checks run there, so a lingering agent
    cannot change files under the checks and the accepted revision is identified."""
    top = toplevel(workdir)
    data = _git(top, "archive", "--format=tar", rev, binary=True).stdout
    tar_path = Path(dest).with_suffix(".tar")
    Path(dest).mkdir(parents=True, exist_ok=True)
    if _has_no_files(data):  # an empty tree (fresh 'git init', nothing committed): git archive writes only a pax header
        return str(Path(dest) / prefix(workdir))
    tar_path.write_bytes(data)
    with tarfile.open(tar_path) as tf:
        tf.extractall(dest, filter="data")
    tar_path.unlink()
    return str(Path(dest) / prefix(workdir))
