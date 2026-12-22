"""A scripted stand-in agent for tests and demos. Reads a JSON plan (list of steps) from
argv[1] or $HIKITSUGI_FAKE_PLAN and executes the next step on every invocation.

Step fields: do = ok | fail | rate_limit | sleep ; seconds ; retry_after ; write = {path: content} ;
usage = {...} ; cost_usd ; record_prompt = path (appends the received prompt there)."""
from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from pathlib import Path


def next_step(plan_path: Path) -> dict:
    plan = json.loads(plan_path.read_text())
    counter = plan_path.with_suffix(plan_path.suffix + ".n")
    with open(str(counter) + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        n = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(n + 1))
    return plan[min(n, len(plan) - 1)] if plan else {"do": "ok"}


def main() -> int:
    plan_env = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("HIKITSUGI_FAKE_PLAN")
    step = next_step(Path(plan_env)) if plan_env else {"do": "ok"}
    prompt = sys.stdin.read()
    workdir = Path(os.environ.get("HIKITSUGI_WORKDIR", "."))
    if step.get("record_prompt"):
        with open(step["record_prompt"], "a") as f:
            f.write(prompt + "\n=====\n")
    usage = dict(step.get("usage", {"input_tokens": len(prompt) // 4, "output_tokens": 10}))
    if "cost_usd" in step:
        usage["cost_usd"] = step["cost_usd"]
    uf = os.environ.get("HIKITSUGI_USAGE_FILE")
    if uf:
        Path(uf).write_text(json.dumps(usage))
    do = step.get("do", "ok")
    if do == "sleep":
        print("sleeping", flush=True)
        time.sleep(float(step.get("seconds", 3600)))
        do = step.get("then", "ok")
    for rel, content in (step.get("write") or {}).items():
        p = workdir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    if do == "rate_limit":
        print(f"Error: rate limit reached, try again in {step.get('retry_after', 60)} seconds", file=sys.stderr)
        return 75
    if do == "fail":
        print(step.get("message", "fake agent failed"), file=sys.stderr)
        return 1
    print(step.get("message", "fake agent done"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
