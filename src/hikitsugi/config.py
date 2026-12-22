"""hikitsugi.toml loading. Executors are named entries; tasks reference them by name."""
from __future__ import annotations

import tomllib
from collections.abc import Collection
from dataclasses import dataclass, field
from difflib import get_close_matches
from pathlib import Path

BILLING = ("api", "subscription", "local", "free", "unknown")
_TOP_LEVEL_KEYS = {"budget", "run", "groups", "executors"}
_RUN_KEYS = ("retry_backoff_s", "retry_backoff_cap_s", "accept_timeout_s", "lease_s")
_ENV_BASE = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TERM", "TMPDIR", "SHELL")
ENV_INHERIT = ("allowlist", "all")
ACP_PERMISSIONS = ("deny", "allow", "allow_read")
_COMMON_EXECUTOR_KEYS = {"kind", "billing", "quota_group", "cooldown_s",
                        "reserve_usd", "allow_unbounded", "fault", "resume", "model",
                        "env_required", "env_passthrough", "env_inherit"}
_PRICE_KEYS = {"price_in", "price_cached_in", "price_out", "peak_utc", "peak_days", "peak_multiplier"}
_CLI_KEYS = {"binary", "env", "extra_args", "max_depth"}
_EXECUTOR_KEYS = {
    "shell": {"command", "env", "rate_limit_exit_codes"} | _PRICE_KEYS,
    "codex": {"sandbox", "effort", "disable"} | _CLI_KEYS | _PRICE_KEYS,
    "claude": {"bare", "permission_mode", "allowed_tools"} | _CLI_KEYS | _PRICE_KEYS,
    "acp": {"command", "env", "max_depth", "permission", "acp_permissions", "stall_s", "stall_as", "mode", "config_options"},
    "http": {"base_url", "api_key_env", "max_tokens", "worst_case_factor",
             "extra_body", "output_file", "extract_code"} | _PRICE_KEYS,
    # Configs built by overlaying Sakana settings on a shell config can carry a command.
    "sakana": {"command", "sandbox", "web_search", "deny_network", "effort", "cost_exact"}
    | _CLI_KEYS | _PRICE_KEYS,
}
KINDS = tuple(_EXECUTOR_KEYS)


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    executors: dict[str, dict] = field(default_factory=dict)
    groups: dict[str, dict] = field(default_factory=dict)   # quota groups: shared cooldown + optional budget_usd
    total_usd: float | None = None          # global money cap across api-billed attempts
    retry_backoff_s: float = 5.0
    retry_backoff_cap_s: float = 300.0
    accept_timeout_s: float = 600.0
    lease_s: float = 60.0
    handoff: str = "diff"                   # what a successor gets about earlier attempts: diff | trace | both
    handoff_trace_chars: int = 6000
    env_passthrough: list[str] = field(default_factory=list)
    env_inherit: str = "allowlist"
    path: Path | None = None

    def executor(self, name: str) -> dict:
        try:
            return self.executors[name]
        except KeyError:
            known = ", ".join(sorted(self.executors)) or "none"
            raise ConfigError(f"unknown executor {name!r}; known: {known}") from None

    def quota_key(self, name: str) -> str:
        """Executors in one quota group share cooldowns and a group budget."""
        return self.executor(name).get("quota_group") or name


def _number(value, location: str, minimum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (
            float("inf"), float("-inf")) or value < minimum:
        raise ConfigError(f"{location} must be a finite number >= {minimum:g}, got {value!r}")
    return float(value)


def _names(value, location: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{location} must be a list of environment variable names")
    return list(value)


def _check_keys(table: dict, allowed: Collection[str], location: str) -> None:
    for key in table:
        if key in allowed:
            continue
        matches = get_close_matches(str(key), sorted(allowed), n=1)
        suggestion = f", did you mean '{matches[0]}'?" if matches else ""
        raise ConfigError(f"unknown key {key!r} in {location}{suggestion}")


def from_dict(data: dict, path: Path | None = None) -> Config:
    _check_keys(data, _TOP_LEVEL_KEYS, "top level")
    cfg = Config(path=path)
    budget = data.get("budget") or {}
    _check_keys(budget, {"total_usd"}, "budget")
    cfg.total_usd = budget.get("total_usd")
    if cfg.total_usd is not None:
        _number(cfg.total_usd, "budget.total_usd", minimum=0)
    run = data.get("run") or {}
    _check_keys(run, _RUN_KEYS + ("handoff", "handoff_trace_chars", "env_passthrough", "env_inherit"), "run")
    cfg.env_passthrough = _names(run.get("env_passthrough", []), "run.env_passthrough")
    cfg.env_inherit = run.get("env_inherit", "allowlist")
    if cfg.env_inherit not in ENV_INHERIT:
        raise ConfigError(f"run.env_inherit must be allowlist or all, got {cfg.env_inherit!r}")
    if run.get("handoff", "diff") not in ("diff", "trace", "both"):
        raise ConfigError(f"run.handoff must be diff, trace or both, got {run.get('handoff')!r}")
    cfg.handoff = run.get("handoff", "diff")
    cfg.handoff_trace_chars = int(run.get("handoff_trace_chars", 6000))
    for key in _RUN_KEYS:
        if key in run:
            setattr(cfg, key, _number(run[key], f"run.{key}", minimum=0))
    cfg.groups = {k: dict(v) for k, v in (data.get("groups") or {}).items()}
    for name, group in cfg.groups.items():
        _check_keys(group, {"budget_usd"}, f"groups.{name}")
        if "budget_usd" in group:
            _number(group["budget_usd"], f"groups.{name}.budget_usd", minimum=0)
    for name, ex in (data.get("executors") or {}).items():
        ex = dict(ex)
        kind = ex.get("kind")
        location = f"executors.{name}"
        if kind not in KINDS:
            _check_keys(ex, _COMMON_EXECUTOR_KEYS.union(*_EXECUTOR_KEYS.values()), location)
            raise ConfigError(f"executor {name!r}: kind must be one of {KINDS}, got {kind!r}")
        _check_keys(ex, _COMMON_EXECUTOR_KEYS | _EXECUTOR_KEYS[kind], location)
        if kind in ("shell", "acp") and not (isinstance(ex.get("command"), list) and ex["command"]):
            raise ConfigError(f"executor {name!r}: {kind} executors need command = [argv...]")
        if kind == "http":
            for req in ("base_url", "model", "api_key_env", "max_tokens", "price_in", "price_out"):
                if req not in ex:
                    raise ConfigError(f"executor {name!r}: http executors need {req}")
            ex.setdefault("billing", "api")
        ex.setdefault("billing", "unknown")
        if ex["billing"] not in BILLING:
            raise ConfigError(f"executor {name!r}: billing must be one of {BILLING}")
        if ex.get("quota_group") and ex["quota_group"] in data.get("executors", {}):
            raise ConfigError(f"executor {name!r}: quota_group must not equal an executor name")
        if "env_passthrough" in ex:
            _names(ex["env_passthrough"], f"{location}.env_passthrough")
        if "env_inherit" in ex and ex["env_inherit"] not in ENV_INHERIT:
            raise ConfigError(f"executor {name!r}: env_inherit must be allowlist or all")
        if kind == "acp":
            if "acp_permissions" in ex and ex["acp_permissions"] not in ACP_PERMISSIONS:
                raise ConfigError(f"executor {name!r}: acp_permissions must be one of {ACP_PERMISSIONS}")
            if "permission" in ex and ex["permission"] not in ("allow", "reject"):
                raise ConfigError(f"executor {name!r}: permission must be allow or reject (or use acp_permissions)")
        for key in ("reserve_usd", "cooldown_s"):
            if key in ex:
                _number(ex[key], f"{location}.{key}", minimum=0)
        ex.setdefault("cooldown_s", 900)
        cfg.executors[name] = ex
    return cfg


def load(path: Path | str) -> Config:
    path = Path(path)
    with path.open("rb") as f:
        return from_dict(tomllib.load(f), path)


SAMPLE = """# hikitsugi configuration. Secrets never go here: adapters read keys from the environment.

[budget]
# Hard cap in USD across all attempts whose executor has billing = "api".
total_usd = 5.0

[run]
retry_backoff_s = 5
retry_backoff_cap_s = 300
accept_timeout_s = 600
lease_s = 60

# Built-in scripted agent for trying hikitsugi without any model access.
[executors.fake]
kind = "shell"
command = ["python3", "-m", "hikitsugi.fake_agent"]
billing = "local"

# Official OpenAI Codex CLI (codex exec --json). Uses whatever login codex already has.
[executors.codex]
kind = "codex"
effort = "low"
sandbox = "workspace-write"
billing = "subscription"
quota_group = "chatgpt"     # every executor on the same ChatGPT plan cools down together
cooldown_s = 900

# Any ACP agent (Agent Client Protocol), e.g. OpenCode's free zero-retention DeepSeek model:
# [executors.opencode-free]
# kind = "acp"
# command = ["opencode", "acp"]
# config_options = { model = "opencode/deepseek-v4.1-flash-free" }
# billing = "free"
# acp_permissions = "deny"   # default; "allow" or "allow_read" to change

# Claude Code headless (stream-json). bare = "auto" uses --bare only with ANTHROPIC_API_KEY,
# because --bare never reads OAuth/subscription logins.
# [executors.claude]
# kind = "claude"
# billing = "subscription"
# quota_group = "anthropic"

# Sakana Fugu Max v2 as a plain OpenAI-compatible call (prices: console.sakana.ai/pricing, 2026-12-17).
# Orchestration tokens are billed on top of input/output and are counted from usage details.
# [executors.fugu]
# kind = "http"
# base_url = "https://api.sakana.ai/v1"
# model = "fugu-max-v2.0"
# api_key_env = "SAKANA_API_KEY"
# max_tokens = 1200
# price_in = 1.00
# price_cached_in = 0.10
# price_out = 4.50
# worst_case_factor = 4        # orchestration is not bounded by max_tokens
# output_file = "answer.md"
# billing = "api"
# quota_group = "sakana-account"

# Sakana Code CLI (sakana exec --json). Its usage omits orchestration tokens: costs are marked estimated.
# [executors.sakana]
# kind = "sakana"
# billing = "api"
# price_in = 1.00
# price_cached_in = 0.10
# price_out = 4.50
# reserve_usd = 0.25
# quota_group = "sakana-account"
#
# [groups.sakana-account]
# budget_usd = 1.0
"""
