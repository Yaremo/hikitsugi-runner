#!/usr/bin/env python3
"""Minimal example of wrapping any third-party CLI or script as a hikitsugi 'shell' executor.

Contract:
  - Prompt arrives on stdin and at $HIKITSUGI_PROMPT_FILE.
  - Working directory is $HIKITSUGI_WORKDIR (also the process cwd).
  - Exit 0 = done; exit 75 (or rate-limit text on stderr) = rate_limited; other non-zero = error.
  - Optional usage JSON written to $HIKITSUGI_USAGE_FILE.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    prompt_file = os.environ.get("HIKITSUGI_PROMPT_FILE")
    prompt = Path(prompt_file).read_text() if prompt_file and Path(prompt_file).exists() else sys.stdin.read()

    if os.environ.get("SIMULATE_RATE_LIMIT") == "1":
        sys.stderr.write("Rate limit reached. Please try again in 5 minutes.\n")
        return 75

    # Example action: apply a deterministic edit to target.txt in the repo checkout.
    target = Path(os.environ.get("TARGET_FILE", "hello.txt"))
    target.write_text(f"handled by custom shell executor (prompt_chars={len(prompt)})\n")

    usage_file = os.environ.get("HIKITSUGI_USAGE_FILE")
    if usage_file:
        Path(usage_file).write_text(json.dumps({
            "model": "custom-shell-v1",
            "input_tokens": max(1, len(prompt) // 4),
            "output_tokens": 12,
        }))

    print(f"updated {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
