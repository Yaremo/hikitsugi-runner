"""Bounded, readable transcript of an attempt's agent log, for the next executor's handoff packet."""
from __future__ import annotations

import json
from pathlib import Path


def _item_text(it: dict) -> str | None:
    t = it.get("type")
    if t == "agent_message":
        return "[agent] " + (it.get("text") or "").strip()
    if t == "command_execution":
        out = it.get("aggregated_output") or ""
        out = out if len(out) <= 1200 else out[:500] + "\n...\n" + out[-500:]
        return f"[command] {it.get('command')}\n[exit {it.get('exit_code')}]\n{out.rstrip()}"
    if t == "file_change":
        return "[file change] " + ", ".join(f"{c.get('kind')} {c.get('path')}" for c in it.get("changes") or [])
    return None


def render(log_dir: str | Path | None, limit: int) -> str:
    """Codex-style JSONL events become messages/commands/file changes; any other log is its plain tail.
    Keeps the end of the transcript (the most recent state) when it is longer than limit."""
    if not log_dir or limit <= 0:
        return ""
    d = Path(log_dir)
    p = d / "stdout.log"
    raw = p.read_text(errors="replace") if p.exists() else ""
    parts, structured = [], False
    for line in raw.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("type") == "item.completed":
            structured = True
            text = _item_text(e.get("item") or {})
            if text:
                parts.append(text)
    if structured:
        text = "\n\n".join(parts)
    else:
        err = (d / "stderr.log").read_text(errors="replace").strip() if (d / "stderr.log").exists() else ""
        text = "\n".join(x for x in (raw.strip(), ("[stderr]\n" + err) if err else "") if x)
    return text if len(text) <= limit else "...(earlier transcript truncated)...\n" + text[-limit:]
