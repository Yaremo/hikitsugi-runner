"""Command line interface. Human-readable by default, --json for machines and other agents."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import tomllib
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from . import __version__, config as cfgmod, snapshot
from .engine import Engine, TaskNotFoundError

STATE_MARK = {"queued": "·", "running": "▶", "verifying": "?", "accepted": "✓",
              "needs_human": "!", "blocked_budget": "$", "cancelled": "×"}


def find_home(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    if os.environ.get("HIKITSUGI_HOME"):
        return Path(os.environ["HIKITSUGI_HOME"])
    cur = Path.cwd()
    for d in (cur, *cur.parents):
        if (d / ".hikitsugi").is_dir():
            return d / ".hikitsugi"
    return cur / ".hikitsugi"


def load_config(home: Path) -> cfgmod.Config:
    cfg_path = home / "config.toml"
    if not cfg_path.exists():
        sys.exit(f"hikitsugi: no config at {cfg_path}; run 'hikitsugi init' first")
    try:
        return cfgmod.load(cfg_path)
    except tomllib.TOMLDecodeError as e:
        raise cfgmod.ConfigError(f"{cfg_path}: {e}") from e


def load_engine(args) -> Engine:
    home = find_home(args.home)
    return Engine(home, load_config(home))


def ts(t: float | None) -> str:
    return time.strftime("%m-%d %H:%M:%S", time.localtime(t)) if t else "-"


def rows_to_dicts(rows) -> list[dict]:
    return [dict(r) for r in rows]


_JSON_LIST_COLUMNS = {"executors", "accept", "protect"}


def _decode_json_columns(d: dict, keys) -> dict:
    """Stored JSON arrays/objects become native JSON values in --json output."""
    for k in keys:
        if isinstance(d.get(k), str):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


def task_to_dict(t) -> dict:
    return _decode_json_columns(dict(t), _JSON_LIST_COLUMNS)


def events_to_dicts(evs) -> list[dict]:
    return [_decode_json_columns(dict(e), {"data"}) for e in evs]


def cmd_init(args) -> int:
    home = find_home(args.home) if args.home else Path.cwd() / ".hikitsugi"
    home.mkdir(parents=True, exist_ok=True)
    cfg = home / "config.toml"
    if cfg.exists():
        print(f"exists: {cfg} (left unchanged)")
    else:
        cfg.write_text(cfgmod.SAMPLE)
        print(f"created {cfg}")
    gi = home / ".gitignore"
    if not gi.exists():
        gi.write_text("state.db*\nruns/\n")
    Engine(home, cfgmod.load(cfg))
    print(f"store: {home / 'state.db'}")
    print('next: hikitsugi add "my task" --prompt "..." -x fake --accept "<check>"')
    return 0


def cmd_add(args) -> int:
    eng = load_engine(args)
    try:
        prompt = Path(args.prompt_file).read_text() if args.prompt_file else (args.prompt or "")
    except OSError as e:
        sys.exit(f"hikitsugi: cannot read prompt file {args.prompt_file!r}: {e.strerror or e}")
    if not prompt.strip():
        sys.exit("hikitsugi: a prompt is required (--prompt or --prompt-file)")
    tid = eng.add_task(args.title, prompt, args.workdir, args.executor, accept=args.accept,
                       budget_usd=args.budget_usd, max_attempts=args.max_attempts, timeout_s=args.timeout,
                       priority=args.priority, lock_key=args.lock, protect=args.protect, accept_in=args.accept_in,
                       auto_protect=args.auto_protect)
    if not args.accept:
        print("warning: no --accept given; the result will be accepted without checks (unverified)", file=sys.stderr)
    print(json.dumps({"id": tid}) if args.json else f"task {tid} queued ({' -> '.join(args.executor)})")
    return 0


def cmd_run(args) -> int:
    eng = load_engine(args)
    n = eng.run(until_idle=not args.once, max_tasks=1 if args.once else args.max_tasks, wait=args.wait,
                log=None if args.json else print)
    if args.json:
        print(json.dumps({"attempts": n}))
    elif n == 0:
        print("nothing runnable")
    stuck = eng.conn.execute("SELECT COUNT(*) FROM tasks WHERE state IN ('needs_human', 'blocked_budget')").fetchone()[0]
    return 3 if stuck else 0


def cmd_status(args) -> int:
    eng = load_engine(args)
    rows = eng.conn.execute(
        """SELECT t.*, (SELECT COUNT(*) FROM attempts a WHERE a.task_id=t.id) n_attempts,
           (SELECT SUM(cost_usd) FROM ledger l WHERE l.task_id=t.id) cost,
           (SELECT COALESCE(SUM(output_tokens),0) FROM ledger l WHERE l.task_id=t.id) out_tok
           FROM tasks t ORDER BY t.id DESC LIMIT ?""", (args.limit,)).fetchall()
    if args.json:
        print(json.dumps([task_to_dict(r) for r in rows], default=str))
        return 0
    if not rows:
        print("no tasks")
        return 0
    for r in rows:
        chain = json.loads(r["executors"])
        ex = chain[r["exec_index"]]
        line = (f"{STATE_MARK.get(r['state'], ' ')} {r['id']:>4}  {r['state']:<14} {ex:<14} "
                f"att {r['n_attempts']:<2} {'usd ' + format(r['cost'], '.4f') if r['cost'] is not None else 'usd -     '}  {r['title'][:48]}")
        if r["state"] == "accepted" and (r["reason"] or "").startswith("accepted WITHOUT"):
            line += "  (unverified: no acceptance checks)"
        print(line)
        if r["reason"] and r["state"] != "accepted":
            print(f"        {r['reason'][:110]}")
        if r["state"] == "queued" and r["not_before"] and r["not_before"] > time.time():
            print(f"        waits until {ts(r['not_before'])}")
    return 0


def cmd_report(args) -> int:
    eng = load_engine(args)
    tasks = {}
    unmetered_attempts = {}
    with closing(eng.conn) as conn, conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            """SELECT t.id, t.title, t.state, t.reason, a.executor,
                      COALESCE(l.cost_usd, 0.0) cost_usd, l.cost_usd cost_usd_raw
               FROM tasks t
               LEFT JOIN attempts a ON a.task_id = t.id
               LEFT JOIN ledger l ON l.attempt_id = a.id
               WHERE ? IS NULL OR t.updated_at >= ?
               ORDER BY t.id, a.id""", (args.since, args.since))
        for row in rows:
            tid = row["id"]
            if tid not in tasks:
                tasks[tid] = dict(id=tid, title=row["title"], state=row["state"],
                                  attempts=0, executors=[], cost_usd=0.0, reason=row["reason"])
            task = tasks[tid]
            executor = row["executor"]
            if executor is not None:
                task["attempts"] += 1
                if executor not in task["executors"]:
                    task["executors"].append(executor)
            task["cost_usd"] += row["cost_usd"]
            if row["cost_usd_raw"] is None and row["executor"] is not None:
                unmetered_attempts[tid] = unmetered_attempts.get(tid, 0) + 1

        unmetered_execs = {row["executor"] for row in conn.execute(
            "SELECT executor FROM ledger GROUP BY executor HAVING COUNT(cost_usd) = 0")}
        by_executor = {
            row["executor"]: {"attempts": row["attempts"], "cost_usd": row["cost_usd"]}
            for row in conn.execute(
                """SELECT executor, COUNT(*) attempts, COALESCE(SUM(cost_usd), 0.0) cost_usd
                   FROM ledger GROUP BY executor ORDER BY executor""")
        }
        total_usd = eng.spent()

    if args.json:
        print(json.dumps({"tasks": list(tasks.values()), "by_executor": by_executor,
                          "total_usd": total_usd}))
        return 0

    print(f"{'ID':>4}  {'STATE':<14}  {'ATT':>3}  {'USD':>12}  TASK")
    for task in tasks.values():
        title = " ".join(task["title"].split())
        reason = " ".join((task["reason"] or "").split())
        executors = " -> ".join(task["executors"])
        details = "  ".join(part for part in (title, executors, reason) if part)
        usd = "-" if task["attempts"] and unmetered_attempts.get(task["id"]) == task["attempts"] else f"{task['cost_usd']:.6f}"
        print(f"{task['id']:>4}  {task['state']:<14}  {task['attempts']:>3}  "
              f"{usd:>12}  {details}")
    for name, summary in by_executor.items():
        unmetered = name in unmetered_execs
        print(f"{name}: {summary['attempts']} att, " + ("USD - (not metered)" if unmetered else f"USD {summary['cost_usd']:.6f}"))
    print(f"Total metered: USD {total_usd:.6f}")
    return 0


def cmd_show(args) -> int:
    eng = load_engine(args)
    t = eng.task(args.id)
    atts = eng.attempts(args.id)
    evs = eng.conn.execute("SELECT * FROM events WHERE task_id=? ORDER BY id", (args.id,)).fetchall()
    ledger = eng.conn.execute("SELECT * FROM ledger WHERE task_id=? ORDER BY id", (args.id,)).fetchall()
    if args.json:
        print(json.dumps({"task": task_to_dict(t), "attempts": rows_to_dicts(atts), "events": events_to_dicts(evs),
                          "ledger": rows_to_dicts(ledger)}, default=str))
        return 0
    print(f"task {t['id']}  {t['state']}  {t['title']}")
    print(f"  chain    {' -> '.join(json.loads(t['executors']))} (at {t['exec_index']})")
    print(f"  workdir  {t['workdir']}")
    print(f"  protect  {', '.join(json.loads(t['protect'])) or '(none)'}")
    print(f"  accept   {'; '.join(json.loads(t['accept'])) or '(none: result will be unverified)'}")
    if t["reason"]:
        print(f"  reason   {t['reason']}")
    print("attempts")
    for a in atts:
        dur = (a["ended_at"] - a["started_at"]) if a["ended_at"] else None
        print(f"  #{a['id']:<4} {a['executor']:<14} {a['status']:<13} exit {a['exit_code'] if a['exit_code'] is not None else '-'}  "
              f"{f'{dur:.1f}s' if dur is not None else '-'}  {a['log_dir'] or ''}")
        extra = []
        if a["reserved_usd"]:
            extra.append(f"reserved USD {a['reserved_usd']:.4f}")
        if a["session_id"]:
            extra.append(f"session {a['session_id']}")
        if a["diff_stat"]:
            extra.append("diff: " + a["diff_stat"].splitlines()[-1].strip())
        if extra:
            print("        " + "; ".join(extra))
    print("ledger")
    for l in ledger:
        cost = "-" if l["cost_usd"] is None else f"{l['cost_usd']:.6f}"
        print(f"  #{l['attempt_id']:<4} {l['billing']:<12} in {l['input_tokens'] or 0} cached {l['cached_input_tokens'] or 0} "
              f"out {l['output_tokens']}  usd {cost}")
    print("events")
    for e in evs:
        print(f"  {ts(e['at'])}  {e['kind']:<16} {e['data'] or ''}"[:160])
    return 0


def cmd_export(args) -> int:
    eng = load_engine(args)
    with closing(eng.conn), eng.conn:
        eng.conn.execute("BEGIN")
        task = eng.task(args.id)
        packet = eng.context_packet(task)
        attempts = eng.conn.execute(
            """SELECT a.id, a.executor, a.status, a.started_at, l.cost_usd
               FROM attempts a LEFT JOIN ledger l ON l.attempt_id = a.id
               WHERE a.task_id = ? ORDER BY a.id""", (args.id,)).fetchall()

    if args.out or not args.json:
        executors = [
            name + (" (current)" if index == task["exec_index"] else "")
            for index, name in enumerate(json.loads(task["executors"]))
        ]
        lines = [packet, "", "## Task state", "", f"- State: {task['state']}",
                 f"- Reason: {task['reason'] or '-'}",
                 f"- Executors: {' → '.join(executors)}", "", "### Attempts", ""]
        for attempt in attempts:
            started = datetime.fromtimestamp(attempt["started_at"], UTC).isoformat()
            cost = attempt["cost_usd"]
            line = f"- #{attempt['id']} {attempt['executor']} — {attempt['status']}, started {started}"
            lines.append(line if cost is None else f"{line}, USD {cost}")
        if not attempts:
            lines.append("No attempts yet.")
        markdown = "\n".join(lines) + "\n"
        if args.out:
            try:
                args.out.write_text(markdown, encoding="utf-8", newline="\n")
            except OSError as e:
                print(f"hikitsugi: cannot write export: {e}", file=sys.stderr)
                return 2
        else:
            print(markdown, end="")
    if args.json:
        keys = ("id", "executor", "status", "cost_usd")
        print(json.dumps({"task_id": task["id"], "packet": packet, "state": task["state"],
                          "attempts": [{key: a[key] for key in keys} for a in attempts]}))
    return 0


def cmd_ledger(args) -> int:
    eng = load_engine(args)
    rows = eng.conn.execute(
        """SELECT executor, billing, COUNT(*) attempts, COALESCE(SUM(input_tokens),0) input_tokens,
           COALESCE(SUM(cached_input_tokens),0) cached, COALESCE(SUM(output_tokens),0) output_tokens,
           SUM(cost_usd) cost_usd, ROUND(COALESCE(SUM(duration_s),0),1) seconds
           FROM ledger GROUP BY executor, billing ORDER BY executor""").fetchall()
    if args.json:
        print(json.dumps({"by_executor": rows_to_dicts(rows), "total_usd": eng.spent(),
                          "cap_usd": eng.config.total_usd}))
        return 0
    for r in rows:
        cost = "not metered" if r["cost_usd"] is None else f"USD {r['cost_usd']:.6f}"
        print(f"{r['executor']:<14} {r['billing']:<12} {r['attempts']:>3} att  in {r['input_tokens']:>9}  "
              f"cached {r['cached']:>9}  out {r['output_tokens']:>7}  {r['seconds']:>7}s  {cost}")
    cap = eng.config.total_usd
    print(f"total metered: USD {eng.spent():.6f}" + (f" of cap USD {cap:.2f}" if cap is not None else ""))
    return 0


def cmd_executors(args) -> int:
    eng = load_engine(args)
    out = []
    for name, ex in sorted(eng.config.executors.items()):
        binary = {"codex": ex.get("binary", "codex"), "claude": ex.get("binary", "claude"),
                  "sakana": ex.get("binary", "sakana"), "http": "(http)"}.get(ex["kind"]) or ex["command"][0]
        st = eng.conn.execute("SELECT * FROM executor_state WHERE name=?", (eng.config.quota_key(name),)).fetchone()
        cooled = st["cooled_until"] if st and st["cooled_until"] and st["cooled_until"] > time.time() else None
        out.append({"name": name, "kind": ex["kind"], "billing": ex["billing"], "binary": binary,
                    "quota_group": eng.config.quota_key(name),
                    "found": True if binary == "(http)" else shutil.which(binary) is not None, "cooled_until": cooled,
                    "reason": st["reason"] if st and cooled else None})
    if args.json:
        print(json.dumps(out))
        return 0
    for e in out:
        state = f"cooling until {ts(e['cooled_until'])}" if e["cooled_until"] else "ready"
        found = "" if e["found"] or e["binary"] == "(http)" else f"  ({e['binary']} not on PATH)"
        group = f" [group {e['quota_group']}]" if e["quota_group"] != e["name"] else ""
        print(f"{e['name']:<16} {e['kind']:<6} {e['billing']:<12} {state}{group}{found}")
    return 0


def cmd_ui(args) -> int:
    from .tui import run_tui
    eng = load_engine(args)
    try:
        return run_tui(
            eng,
            once=args.once,
            width=args.width,
            height=args.height,
            tab=args.tab,
            task_id=args.task,
            log_file=args.log_file,
            interval=args.interval,
            no_color=args.no_color,
            theme=args.theme,
        )
    finally:
        eng.close()


def cmd_doctor(args) -> int:
    config = load_config(find_home(args.home))
    executors = []
    for name, ex in sorted(config.executors.items()):
        kind = ex["kind"]
        if kind == "http":
            binary = None
        elif kind in ("shell", "acp"):
            binary = ex["command"][0]
        else:
            binary = ex.get("binary", kind)

        found = binary is None or shutil.which(binary) is not None
        env_names = list(ex.get("env_required", []))
        if "api_key_env" in ex:
            env_names.append(ex["api_key_env"])
        env = {var: bool(os.environ.get(var)) for var in sorted(set(env_names))}
        problems = []
        if not found:
            problems.append(f"executable {binary!r} unavailable")
        problems.extend(f"environment variable {var!r} is missing or empty"
                        for var, present in env.items() if not present)
        inherit = ex.get("env_inherit", config.env_inherit)
        passed = sorted(set(config.env_passthrough) | set(ex.get("env_passthrough", [])))
        entry = {"name": name, "kind": kind, "binary": binary, "found": found,
                 "env": env, "env_inherit": inherit, "env_passthrough": passed,
                 "ok": not problems, "problems": problems}
        if kind == "acp":
            from .acp import acp_permission_policy
            entry["acp_permissions"] = acp_permission_policy(ex)
        executors.append(entry)

    ok = all(ex["ok"] for ex in executors)
    warnings = [f"warning: {ex['name']} has env_inherit = 'all': the agent sees every environment variable "
                "of hikitsugi, including keys meant for other executors" for ex in executors if ex["env_inherit"] == "all"]
    if args.json:
        print(json.dumps({"ok": ok, "executors": executors, "warnings": warnings}))
    else:
        for ex in executors:
            status = "ok" if ex["ok"] else ", ".join(ex["problems"])
            envp = "env: all (inherit)" if ex["env_inherit"] == "all" else "env: allowlist"
            if ex["env_passthrough"] and ex["env_inherit"] != "all":
                envp += " + " + ",".join(ex["env_passthrough"])
            acp = f"  acp_permissions: {ex['acp_permissions']}" if "acp_permissions" in ex else ""
            print(f"{ex['name']} ({ex['kind']})  {status}  [{envp}]{acp}")
        for w in warnings:
            print(w)
    return 0 if ok else 1


def cmd_recover(args) -> int:
    eng = load_engine(args)
    ids = eng.recover(force=args.force)
    print(json.dumps({"recovered": ids}) if args.json else (f"recovered {ids}" if ids else "nothing to recover"))
    return 0


def cmd_cancel(args) -> int:
    eng = load_engine(args)
    print("cancelled" if eng.cancel(args.id) else "already finished")
    return 0


def cmd_gc(args) -> int:
    eng = load_engine(args)
    try:
        refs = eng.gc(dry_run=args.dry_run)
    except snapshot.SnapshotError as e:
        print(f"hikitsugi: gc failed: {e}", file=sys.stderr)
        return 1
    finally:
        eng.close()
    if args.json:
        print(json.dumps({"deleted": refs, "dry_run": args.dry_run}))
    elif refs:
        action = "would delete" if args.dry_run else "deleted"
        for ref in refs:
            print(f"{action} {ref}")
    else:
        print("no finished-task snapshot refs to delete")
    return 0


def cmd_retry(args) -> int:
    eng = load_engine(args)
    eng.requeue(args.id, executor_index=args.executor_index)
    print(f"task {args.id} requeued")
    return 0


def _finite(minimum: float, what: str, strict: bool = False):
    def parse(text: str) -> float:
        try:
            v = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{what} must be a number, got {text!r}") from None
        if v != v or v in (float("inf"), float("-inf")) or v < minimum or (strict and v == minimum):
            bound = f"> {minimum:g}" if strict else f">= {minimum:g}"
            raise argparse.ArgumentTypeError(f"{what} must be a finite number {bound}, got {text!r}")
        return v
    return parse


def _check_command(text: str) -> str:
    if not text.strip():
        raise argparse.ArgumentTypeError("acceptance command must not be empty")
    return text


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hikitsugi", description="Durable, budget-aware task runner for coding agents.")
    p.add_argument("--version", action="version", version=f"hikitsugi {__version__}")
    p.add_argument("--home", help="state directory (default: nearest .hikitsugi/ or $HIKITSUGI_HOME)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_)
        json_help = "print machine-readable JSON" if name not in ("init", "cancel", "retry") else "ignored by this command"
        sp.add_argument("--json", action="store_true", help=json_help)
        sp.set_defaults(fn=fn)
        return sp

    add("init", cmd_init, "create .hikitsugi/ with a sample config")
    a = add("add", cmd_add, "queue a task")
    a.add_argument("title", help="short task title")
    a.add_argument("--prompt", help="task instructions (required without --prompt-file)")
    a.add_argument("--prompt-file", help="read instructions from a file, overriding --prompt")
    a.add_argument("-x", "--executor", action="append", required=True,
                   help="executor name; repeat to build an escalation chain (first = cheapest)")
    a.add_argument("--accept", action="append", default=[], type=_check_command, help="shell check that must exit 0; repeatable")
    a.add_argument("--workdir", default=".", help="agent working directory (default: current directory)")
    a.add_argument("--budget-usd", type=_finite(0, "--budget-usd"), help="task budget in USD (default: no per-task cap)")
    a.add_argument("--max-attempts", type=int, default=2, help="failed attempts per executor before escalating")
    a.add_argument("--timeout", type=_finite(0, "--timeout", strict=True), default=1800, help="seconds per attempt (default: %(default)s)")
    a.add_argument("--priority", type=int, default=100, help="lower numbers run first (default: %(default)s)")
    a.add_argument("--lock", help="lock key; tasks sharing it never run at once (default: workdir)")
    a.add_argument("--protect", action="append", default=[],
                   help="path or glob the agent must not modify (e.g. tests/); repeatable")
    a.add_argument("--no-auto-protect", dest="auto_protect", action="store_false",
                   help="disable automatic protection of files named in acceptance commands")
    a.add_argument("--accept-in", choices=["auto", "pinned", "workdir"], default="auto",
                   help="where checks run: pinned copy of the attempt's git snapshot (auto: when the workdir is git)")
    r = add("run", cmd_run, "process queued tasks")
    r.add_argument("--once", action="store_true", help="run at most one attempt")
    r.add_argument("--max-tasks", type=int, help="maximum attempts, including retries (default: unlimited)")
    r.add_argument("--wait", action="store_true", help="sleep through backoffs/cooldowns instead of exiting")
    s = add("status", cmd_status, "list tasks")
    s.add_argument("--limit", type=int, default=30, help="number of newest tasks to show (default: %(default)s)")
    report = add("report", cmd_report, "summarize tasks and ledger costs after a run")
    report.add_argument("--since", type=float, metavar="EPOCH_SECONDS",
                        help="include tasks updated at or after this Unix timestamp")
    sh = add("show", cmd_show, "one task: attempts, ledger, events")
    sh.add_argument("id", type=int, help="ID of the task to show")
    ex = add("export", cmd_export, "export the next executor's handoff and task state")
    ex.add_argument("id", type=int, help="ID of the task to export")
    ex.add_argument("--out", type=Path, metavar="FILE", help="write Markdown to FILE")
    add("ledger", cmd_ledger, "tokens and money by executor")
    add("executors", cmd_executors, "configured executors and cooldowns")
    add("doctor", cmd_doctor, "check executor binaries and required environment variables")
    ui = sub.add_parser("ui", aliases=["watch"], help="interactive terminal UI (queue, executors, budget, logs)")
    ui.set_defaults(fn=cmd_ui)
    ui.add_argument("--once", action="store_true", help="render one snapshot frame to stdout and exit")
    ui.add_argument("--tab", choices=["overview", "attempts", "logs"], default="overview",
                    help="initial detail tab (default: %(default)s)")
    ui.add_argument("--task", type=int, metavar="ID", help="initially selected task ID")
    ui.add_argument("--log-file", metavar="NAME", help="initial log file in the Logs tab (e.g. accept.log)")
    ui.add_argument("--width", type=int, help="override terminal width")
    ui.add_argument("--height", type=int, help="override terminal height")
    ui.add_argument("--interval", type=float, default=1.0, help="refresh interval in seconds (default: %(default)s)")
    ui.add_argument("--theme", choices=["auto", "dark", "light"], default="auto",
                    help="color theme: auto (env/terminal), dark, or light (default: %(default)s)")
    ui.add_argument("--no-color", action="store_true", help="disable ANSI colors")
    rc = add("recover", cmd_recover, "requeue tasks whose worker died")
    rc.add_argument("--force", action="store_true", help="also take over tasks with a live lease")
    c = add("cancel", cmd_cancel, "cancel a task (kills its running agent)")
    c.add_argument("id", type=int, help="ID of the task to cancel")
    gc = add("gc", cmd_gc, "delete git snapshot refs for finished tasks")
    gc.add_argument("--dry-run", action="store_true", help="list refs without deleting them")
    rt = add("retry", cmd_retry, "requeue a needs_human / blocked_budget task")
    rt.add_argument("id", type=int, help="ID of the task to retry")
    rt.add_argument("--executor-index", type=int, help="zero-based position in the executor chain (default: current)")
    return p


def _fail(args, message: str, code: int) -> int:
    """Print an error; with --json, print {"error": message} on stdout so callers can parse it."""
    if getattr(args, "json", False):
        print(json.dumps({"error": message}))
    else:
        print(f"hikitsugi: {message}", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except TaskNotFoundError as e:
        return _fail(args, str(e.args[0]), 1)
    except cfgmod.ConfigError as e:
        return _fail(args, f"config error: {e}", 2)
    except ValueError as e:  # invalid user input, e.g. a workdir that does not exist
        return _fail(args, str(e), 2)
