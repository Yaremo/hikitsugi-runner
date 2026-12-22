# Executor Extension Interface

`hikitsugi` integrates external coding agents, CLIs, and custom tools through `.hikitsugi/config.toml`.
There is no dynamic Python plugin loader in v0.1.0; third-party tools connect through three generic adapter kinds plus built-in CLI adapters:

## Generic Extension Kinds

| Kind | Best for | Protocol / Contract |
|---|---|---|
| `shell` | Any CLI agent, wrapper script, or local tool | Prompt on `stdin` + `$HIKITSUGI_PROMPT_FILE`; `cwd` = `$HIKITSUGI_WORKDIR`; exit `0` = ok, exit `75` (or rate-limit text on stderr) = `rate_limited`, other non-zero = `error`; optional JSON metrics in `$HIKITSUGI_USAGE_FILE`. |
| `acp` | Any Agent Client Protocol (ACP) stdio agent | JSON-RPC 2.0 over stdio (`initialize`, `session/new`, `session/prompt`). Headless client with `acp_permissions = "deny" \| "allow_read" \| "allow"` (default `deny`) and silent-stall detection (`stall_s`). |
| `http` | OpenAI-compatible `/chat/completions` APIs | Single non-streaming completion (not a multi-turn tool agent). Optionally writes reply (or first fenced code block with `extract_code = true`) to `output_file`. Bounded by `max_tokens` for worst-case USD reservation. |

## Built-in CLI Adapters

- `codex`: OpenAI Codex CLI (`codex exec --json` / `exec resume`) — **live-verified in v0.1.0** with ChatGPT Plus subscription (`gpt-6.3-astra`).
- `claude`: Claude Code CLI (`claude -p --output-format stream-json --verbose`) — unit/fixture-tested; not live-verified in this release.
- `sakana`: Sakana Code CLI (`sakana exec --json`) — unit/fixture-tested; not live-verified in this release.

## Environment Isolation

By default (`env_inherit = "allowlist"`), executors only receive a minimal base environment (`PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `TERM`, `TMPDIR`, `SHELL`, `LC_*`) plus `HIKITSUGI_*` metadata variables. Declare additional variables explicitly with `env_passthrough`, `env_required`, or `[executors.<name>.env]`.

## Runnable Examples

- `config.shell.toml` + `shell_agent.py`: custom CLI wrapper reporting usage JSON and rate-limit exit code `75`.
- `config.acp.toml`: ACP stdio integration with explicit permission policy and stall detection.
