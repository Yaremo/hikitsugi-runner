"""Agent Client Protocol (ACP) client adapter: drives any ACP agent over stdio JSON-RPC
(codex-acp, opencode acp, claude-agent-acp, gemini --acp, pi-acp, ...).

hikitsugi acts as a headless client: it declares no fs/terminal capabilities (the agent uses its own
tools), answers permission requests by policy, and records usage_update cost when the agent reports it."""
from __future__ import annotations

import json
import queue
import subprocess
import threading
import time

from .adapters import (RATE_RE, Proc, RunResult, RunSpec, base_env, injected, kill_group, nested_refusal,
                       parse_retry_after, prepare, tail)

PROTOCOL_VERSION = 1


class AcpError(RuntimeError):
    pass


class Stalled(Exception):
    """The agent sent nothing for stall_s while a prompt was running."""


SILENT_NOTE = ("(some providers refuse silently over ACP, e.g. OpenCode's free tier at its usage limit: "
               "no error, no tokens, just no output)")


class AcpClient:
    def __init__(self, argv: list[str], cwd: str, env: dict, log_path, on_spawn=None):
        self._stderr_file = open(str(log_path) + ".stderr", "wb")
        try:
            self.proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=self._stderr_file, start_new_session=True)
        except BaseException:
            self._stderr_file.close()
            raise
        if on_spawn:
            on_spawn(self.proc.pid)
        self.log = open(log_path, "w")
        self.inbox: queue.Queue = queue.Queue()
        self.next_id = 1
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        try:
            for raw in self.proc.stdout:
                line = raw.decode(errors="replace").strip()
                if not line:
                    continue
                self.log.write("<< " + line + "\n")
                self.log.flush()
                try:
                    self.inbox.put(json.loads(line))
                except ValueError:
                    continue
        except (OSError, ValueError):
            pass
        self.inbox.put(None)  # EOF

    def send(self, msg: dict) -> None:
        msg = {"jsonrpc": "2.0", **msg}
        line = json.dumps(msg)
        self.log.write(">> " + line + "\n")
        self.log.flush()
        self.proc.stdin.write((line + "\n").encode())
        self.proc.stdin.flush()

    def request(self, method: str, params: dict) -> int:
        rid = self.next_id
        self.next_id += 1
        self.send({"id": rid, "method": method, "params": params})
        return rid

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        kill_group(self.proc.pid, grace_s=2, proc=self.proc)
        try:
            if self.proc.stdout:
                self.proc.stdout.close()
        except OSError:
            pass
        self.log.close()
        try:
            self._stderr_file.close()
        except OSError:
            pass


READ_KINDS = {"read", "search"}


def acp_permission_policy(ex: dict) -> str:
    """deny (default) | allow | allow_read. Legacy permission = "allow" | "reject" still works."""
    if "acp_permissions" in ex:
        return ex["acp_permissions"]
    return {"allow": "allow", "reject": "deny"}.get(ex.get("permission"), "deny")


def is_read_request(params: dict) -> bool:
    """True only when the agent labels the tool call as a read or a search (ACP ToolKind)."""
    return ((params.get("toolCall") or {}).get("kind")) in READ_KINDS


class AcpAdapter:
    def __init__(self, name: str, ex: dict):
        self.name, self.ex = name, ex

    def _permission(self, params: dict) -> dict:
        policy = acp_permission_policy(self.ex)
        options = params.get("options") or []
        allow = policy == "allow" or (policy == "allow_read" and is_read_request(params))
        prefer = ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
        for kind in prefer:
            for o in options:
                if o.get("kind") == kind:
                    return {"outcome": {"outcome": "selected", "optionId": o["optionId"]}}
        return {"outcome": {"outcome": "cancelled"}}

    def run(self, spec: RunSpec, on_spawn=None) -> RunResult:
        refused = nested_refusal(self.ex)
        if refused:
            return refused
        ex = self.ex
        billing = ex.get("billing", "unknown")
        prompt_file, usage_file = prepare(spec)
        env = base_env(spec, prompt_file, usage_file, ex)
        start = time.monotonic()
        limit = spec.timeout_s if spec.fault_after_s is None else min(spec.timeout_s, spec.fault_after_s)
        deadline = start + limit
        client = AcpClient(list(ex["command"]), spec.workdir, env, spec.log_dir / "acp.jsonl", on_spawn)
        text: list[str] = []
        state = {"cost": None, "currency": None, "context_used": None, "tool_calls": 0, "session": None}
        pending: dict[int, str] = {}
        stall_s = float(ex.get("stall_s", 120))
        last_seen = [time.monotonic()]

        def wait_for(rid: int) -> dict:
            while True:
                now = time.monotonic()
                left = deadline - now
                if left <= 0:
                    raise TimeoutError
                if pending and now - last_seen[0] > stall_s:
                    raise Stalled
                try:
                    msg = client.inbox.get(timeout=min(left, 1.0))
                except queue.Empty:
                    continue
                last_seen[0] = time.monotonic()
                if msg is None:
                    raise AcpError("agent exited")
                if "method" in msg and "id" in msg:      # request from the agent
                    m = msg["method"]
                    if m == "session/request_permission":
                        client.send({"id": msg["id"], "result": self._permission(msg.get("params") or {})})
                    else:  # fs/*, terminal/*: not offered in our capabilities
                        client.send({"id": msg["id"], "error": {"code": -32601, "message": f"{m} not supported by client"}})
                    continue
                if msg.get("method") == "session/update":
                    up = (msg.get("params") or {}).get("update") or {}
                    kind = up.get("sessionUpdate")
                    if kind == "agent_message_chunk":
                        c = up.get("content") or {}
                        if c.get("type") == "text":
                            text.append(c.get("text") or "")
                    elif kind == "tool_call":
                        state["tool_calls"] += 1
                    elif kind == "usage_update":
                        state["context_used"] = up.get("used")
                        cost = up.get("cost") or {}
                        if "amount" in cost:
                            state["cost"], state["currency"] = cost.get("amount"), cost.get("currency")
                    continue
                if msg.get("id") == rid:
                    if "error" in msg:
                        err = msg["error"]
                        raise AcpError(f"{err.get('message')} {json.dumps(err.get('data'))[:500] if err.get('data') else ''}")
                    return msg.get("result") or {}

        stop_reason = None
        outcome, summary, code = "error", "", None
        stall_as = ex.get("stall_as", "stalled")   # labelled as a stall; the engine verifies the work left behind.
        # "rate_limited" restores the old cool-down-and-hand-off; "error" just fails
        try:
            wait_for(client.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": {"name": "hikitsugi", "version": "0"}}))
            params = {"cwd": spec.workdir, "mcpServers": []}
            if spec.resume_session:
                try:
                    wait_for(client.request("session/resume", {**params, "sessionId": spec.resume_session}))
                    state["session"] = spec.resume_session
                except AcpError:
                    state["session"] = None  # resume unsupported/failed: fall back to a fresh session + context packet
            if not state["session"]:
                state["session"] = wait_for(client.request("session/new", params))["sessionId"]
            sid = state["session"]
            if ex.get("mode"):
                wait_for(client.request("session/set_mode", {"sessionId": sid, "modeId": ex["mode"]}))
            for k, v in (ex.get("config_options") or {}).items():
                wait_for(client.request("session/set_config_option", {"sessionId": sid, "configId": k, "value": v}))
            rid = client.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": spec.prompt}]})
            pending[rid] = "prompt"
            last_seen[0] = time.monotonic()
            res = wait_for(rid)
            stop_reason = res.get("stopReason")
            code = 0
            outcome = "ok" if stop_reason == "end_turn" else "error"
            summary = "".join(text) if outcome == "ok" else f"stopReason={stop_reason}\n" + "".join(text)
            state["prompt_usage"] = res.get("usage") or {}
            toks = state["prompt_usage"].get("totalTokens")
            if outcome == "ok" and not "".join(text).strip() and not state["tool_calls"] and not toks:
                outcome = stall_as
                summary = f"empty turn: agent ended with no output, no tool calls and 0 tokens {SILENT_NOTE}"
        except Stalled:
            try:
                client.send({"method": "session/cancel", "params": {"sessionId": state["session"]}})
                time.sleep(1)
            except OSError:
                pass
            outcome = stall_as
            summary = f"stalled: no agent activity for {stall_s:.0f}s {SILENT_NOTE}\n" + "".join(text)
        except TimeoutError:
            if state["session"]:
                try:
                    client.send({"method": "session/cancel", "params": {"sessionId": state["session"]}})
                    time.sleep(1)
                except OSError:
                    pass
            outcome = "fault" if spec.fault_after_s is not None and spec.fault_after_s <= spec.timeout_s else "timeout"
            summary = "".join(text)
        except AcpError as e:
            msg = str(e)
            outcome = "rate_limited" if RATE_RE.search(msg) else "error"
            summary = msg + "\n" + "".join(text)
        finally:
            client.close()
        dur = time.monotonic() - start
        usage = {"context_tokens": state["context_used"], "tool_calls": state["tool_calls"]}
        pu = state.get("prompt_usage") or {}
        if pu:   # as reported by the agent; OpenCode reports the last model step, not the whole turn
            cached = int(pu.get("cachedReadTokens") or 0)
            usage.update(input_tokens=int(pu.get("inputTokens") or 0) + cached, cached_input_tokens=cached,
                         output_tokens=int(pu.get("outputTokens") or 0),
                         reasoning_tokens=int(pu.get("thoughtTokens") or 0))
        cost = None
        if billing == "api" and state["currency"] == "USD":
            cost = state["cost"]
        elif billing == "free":
            cost = 0.0
        if outcome == "fault":
            return injected(spec, Proc(code, False, True, "", "", dur), billing, usage, state["session"])
        return RunResult(outcome=outcome, exit_code=code, summary=tail(summary), usage=usage,
                         model=(ex.get("config_options") or {}).get("model") or ex.get("model"), billing=billing,
                         cost_usd=cost, retry_after_s=parse_retry_after(summary) if outcome == "rate_limited" else None,
                         duration_s=dur, session_id=state["session"])
