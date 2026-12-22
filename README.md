<p align="center">
  <img src="docs/assets/repo-cover.png" alt="hikitsugi (引き継ぎ) — Durable task runner for CLI coding agents" width="100%" />
</p>

# hikitsugi

**Experimental (`v0.1.0`) — Durable, budget-aware task runner for CLI coding agents.**  
引き継ぎ (*hikitsugi*) means "handoff".

Zero runtime dependencies. Python 3.11+ standard library + SQLite (WAL) + Git.

---

## Problem & Use Cases

Running CLI coding agents (such as Codex CLI or custom shell/ACP agents) unattended breaks in repeatable operational ways:
- **Rate / usage limits**: a subscription or API hits a cooldown window mid-queue and stalls the whole batch.
- **Unverified "done" claims**: an agent exits `0` without actually fixing the bug, or edits the test script to make checks pass.
- **Worker crashes**: `SIGKILL`, terminal disconnects, or reboots leave orphaned child agent processes writing to your checkout.
- **Runaway API spend**: metered executors exceed your intended budget before anyone notices.
- **Concurrent checkout corruption**: two tasks mutate the same repository at the same time.

**Good fit:**
- Overnight or background queues of well-scoped coding tasks with deterministic `--accept` checks (unit tests, linters, build commands).
- Switching from a rate-limited primary executor to a fallback executor with automatic cooldown tracking.
- Teams or solo developers wanting an inspectable SQLite audit trail (attempts, pinned git snapshots, token usage, logs) without standing up a server.

**Not a fit (what it is not):**
- Not an OS sandbox or container runtime (agents run under your OS user).
- Not a multi-agent chat UI, IDE extension, or distributed cluster scheduler.

---

## Architecture

```text
CLI / TUI (hikitsugi add | run | ui | recover | report)
        │
        ▼
SQLite WAL Store (.hikitsugi/state.db)
  ├── tasks & lock_key serialization (one active attempt per workdir)
  ├── attempts, leases & worker heartbeats
  ├── executor_state (per-executor / quota_group cooldowns)
  └── ledger (token usage & pre-attempt worst-case USD reservations)
        │
        ▼
Executor Adapters (codex | claude | sakana | acp | http | shell)
        │  allowlisted env + process-group isolation + spawn-time PID identity
        ▼
Independent Acceptance (git snapshot pre_rev → post_rev)
  ├── protected-path check (--protect + auto-protected --accept files)
  └── runs --accept commands inside a pinned copy of post_rev
```

---

## Installation

Requires **Python 3.11+** and **git**. No third-party runtime packages are installed (`dependencies = []`).

```sh
# Install from source
git clone https://github.com/Yaremo/hikitsugi-runner.git
cd hikitsugi-runner
python3 -m venv .venv && . .venv/bin/activate
pip install .

hikitsugi --version
```

Or install a release wheel directly from the GitHub Releases page:

```sh
pip install hikitsugi-0.1.0-py3-none-any.whl
```

---

## Real Usage Example (Codex CLI)

Initialize a git repository and configure a subscription-billed `codex` executor in `.hikitsugi/config.toml`:

```sh
hikitsugi init
```

```toml
[run]
lease_s = 120
env_inherit = "allowlist"

[budget]
total_usd = 0.0

[executors.codex_sub]
kind = "codex"
model = "gpt-6.3-astra"
effort = "low"
billing = "subscription"
sandbox = "workspace-write"
```

Queue a real code fix with an independent unittest acceptance command and run it:

```sh
hikitsugi doctor
hikitsugi add "Fix slugify edge cases" \
  --prompt "Fix slugify() in slugify.py so all tests in test_slugify.py pass. Do not edit test_slugify.py." \
  -x codex_sub \
  --accept "python3 -m unittest test_slugify.py" \
  --timeout 120

hikitsugi run --wait
hikitsugi show 1 --json
hikitsugi report
```

In v0.1.0 acceptance testing with `codex-cli 0.177.3` (`gpt-6.3-astra`, ChatGPT Plus subscription):
- **Normal run**: Codex fixed `slugify.py` in 15.3s (42,212 input / 37,426 cached / 205 output tokens); independent acceptance verified 3/3 unit tests in the pinned git snapshot → `accepted`.
- **Rate-limit handoff** *(using Hikitsugi's built-in fault injector `fault.rate_limit_after_s = 6` on a real `codex_primary` to avoid abusing live subscription quotas)*: `codex_primary` entered 600s cooldown and handed off to real `codex_secondary`, which completed `semver.py` and passed independent acceptance → `accepted`.
- **Independent rejection**: when Codex exited `0` without fixing `math_ops.py`, independent acceptance ran `test_math_ops.py`, failed with exit `1`, marked the attempt `rejected`, and escalated the task to `needs_human`.
- **Crash recovery**: killing the worker with `SIGKILL` mid-Codex-run left the child `codex` process alive; `hikitsugi recover --force` verified ownership, terminated the orphan process group, requeued the task, and `hikitsugi run --wait` completed attempt 2 → `accepted`.

### Offline smoke test (no model calls)

```sh
mkdir demo && cd demo
git init -q && echo "v0" > app.txt && git add . && git commit -qm init
hikitsugi init
hikitsugi add "smoke" --prompt "Update app.txt" -x fake --accept "test -f app.txt"
hikitsugi run
hikitsugi ui --once
```

---

## Executor Extension Interface

Third-party agents, CLIs, and custom tools integrate via `.hikitsugi/config.toml`:
- `kind = "shell"`: wrap any CLI/script (prompt on stdin & `$HIKITSUGI_PROMPT_FILE`, exit `75` for rate limit, optional `$HIKITSUGI_USAGE_FILE`).
- `kind = "acp"`: connect any Agent Client Protocol stdio agent with `acp_permissions = "deny" | "allow_read" | "allow"` and `stall_s` hang detection.
- `kind = "http"`: single-turn OpenAI-compatible `/chat/completions` endpoint with `max_tokens` worst-case cost reservation.
- Built-in adapters: `codex` (live-verified), `claude` (unit/fixture-tested), `sakana` (unit/fixture-tested).

See [`examples/executors/README.md`](examples/executors/README.md) for runnable `shell` and `acp` configs.

---

## Terminal UI (`hikitsugi ui`)

An optional zero-dependency TUI (`curses` + ANSI) with Dark/Light/Auto themes, `NO_COLOR` support, triage-first ordering, Handoff Trace (`引き継ぎ`), and real `recover` (`R`) / `cancel` (`c`) actions.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/tui-light-overview.png" />
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/tui-dark-overview.png" />
    <img src="docs/assets/tui-dark-overview.png" alt="hikitsugi ui — Editorial triage view with Handoff Trace" width="100%" />
  </picture>
</p>

```text
hikitsugi init | add | run | status | show <id> | report | ledger
hikitsugi executors | doctor | ui (watch) | recover | cancel <id> | retry <id> | export <id> | gc
```

All inspection/control commands support `--json`. Exit codes: `0` all accepted · `1` error/missing task · `3` tasks ended in `needs_human` or `blocked_budget`.

---

## Current Limitations (v0.1.0 Experimental)

- **Experimental release**: CLI flags, config keys, and SQLite schema may evolve before `v1.0`.
- **Not an OS sandbox**: `--protect` and pinned git verification reject unauthorized edits after an attempt, but agents run with your OS user permissions. Use a container/VM for OS isolation.
- **Orphan recovery on non-`/proc` systems (macOS)**: Linux verifies orphan ownership via `/proc/<pid>/environ`; macOS verifies spawn-time `ps` kernel identity (`pgid`, `uid`, `lstart`) saved in `proc.json`. If the session leader already exited while a grandchild survives, or `proc.json` is missing, `hikitsugi recover` conservatively quarantines the task as `needs_human` instead of killing an unverified PID.
- **Live-tested adapters**: `codex`, `shell`, and `acp` (local stdio server) were live-tested for v0.1.0; `claude`, `sakana`, and `http` are currently verified by unit/fixture tests only.
- **Subscription quota visibility**: `codex exec --json` reports per-attempt token counts, not ChatGPT Plus 5h/weekly quota percentages.
- **No built-in daemon or dynamic Python plugin loader**: schedule `hikitsugi run` with `cron`/`launchd`/`systemd`, and integrate third-party tools via `shell`, `acp`, or `http`.
- **Minor sqlite3 `ResourceWarning` noise** under `python -W default` during test runs (tracked as a non-blocking issue).

---

## License

Apache-2.0 — see [`LICENSE`](LICENSE). Maintained by [Yaremo](https://github.com/Yaremo).
