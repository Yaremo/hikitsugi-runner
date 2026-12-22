# Changelog

## v0.1.0 — Experimental (2026-12-22)

First public experimental release of `hikitsugi` (引き継ぎ).

### Included
- **Durable SQLite (WAL) task runner**: lock-key serialization, worker leases & heartbeats, retry/escalation policies, per-executor and quota-group rate-limit cooldowns, and worst-case pre-attempt USD budget reservations.
- **Independent pinned-snapshot verification**: runs `--accept` checks against a pinned copy of each attempt's git snapshot; enforces `--protect` and auto-protects relative file paths referenced in `--accept`.
- **Cross-platform orphan recovery**: verifies orphan process-group ownership via `/proc/<pid>/environ` on Linux and spawn-time `ps` kernel identity (`pgid`, `uid`, `lstart` in `proc.json`) on macOS/non-`/proc` POSIX systems; quarantines unverifiable processes to `needs_human` rather than killing blindly.
- **Executor adapters & extension interface**: built-in `codex` (live-verified with ChatGPT Plus `codex-cli`), `claude`, `sakana`, plus generic `shell`, `acp` (with silent-stall detection and `acp_permissions` default `deny`), and `http` adapters, with runnable examples in `examples/executors/`.
- **Zero-dependency CLI & TUI**: full `--json` support across commands plus `hikitsugi ui` (`curses` + ANSI, Dark/Light/Auto themes, `NO_COLOR`, Handoff Trace).
- **Security defaults**: `env_inherit = "allowlist"` and `acp_permissions = "deny"` by default.
