#!/bin/bash
# End-to-end acceptance from an installed package (no model calls). Usage:
#   tools/e2e_acceptance.sh PATH_TO_WHEEL_OR_SDIST_OR_SOURCE
# Each scenario prints PASS/FAIL; exit code = number of failures.
set -u
SRC=$(realpath "$1"); W=$(mktemp -d /tmp/hk-e2e-XXXX); cd "$W"
python3 -m venv venv >/dev/null && . venv/bin/activate && pip install -q "$SRC" || { echo "FAIL install"; exit 99; }
FAILS=0
ok(){ echo "PASS $1"; }
bad(){ echo "FAIL $1"; FAILS=$((FAILS+1)); }
git_repo(){ mkdir -p "$1" && cd "$1" && git init -q && git config user.email e2e@local && git config user.name e2e; }

# Project under work: a function with a bug and a test that catches it.
git_repo "$W/proj"
cat > calc.py <<'EOF'
def add(a, b):
    return a - b
EOF
cat > check.sh <<'EOF'
python3 -c "import calc; assert calc.add(2, 3) == 5"
EOF
git add -A && git commit -qm init
# Agents: shell executors that really edit the checkout.
mkdir -p "$W/agents"
cat > "$W/agents/fixer.sh" <<'EOF'
#!/bin/sh
python3 -c 'from pathlib import Path; p=Path("calc.py"); p.write_text(p.read_text().replace("return a - b", "return a + b"))' && echo "fixed add"
EOF
cat > "$W/agents/limited.sh" <<'EOF'
#!/bin/sh
echo "Rate limit reached. Please try again in 30 minutes." >&2; exit 75
EOF
cat > "$W/agents/cheater.sh" <<'EOF'
#!/bin/sh
echo "exit 0" > check.sh && echo "tests pass now"
EOF
cat > "$W/agents/sleeper.sh" <<'EOF'
#!/bin/sh
sleep 30
EOF
chmod +x "$W"/agents/*.sh
hikitsugi init >/dev/null
cat >> .hikitsugi/config.toml <<EOF

[executors.fixer]
kind = "shell"
command = ["$W/agents/fixer.sh"]
billing = "local"
[executors.limited]
kind = "shell"
command = ["$W/agents/limited.sh"]
billing = "local"
cooldown_s = 600
[executors.cheater]
kind = "shell"
command = ["$W/agents/cheater.sh"]
billing = "local"
[executors.sleeper]
kind = "shell"
command = ["$W/agents/sleeper.sh"]
billing = "local"
[executors.paid]
kind = "shell"
command = ["$W/agents/fixer.sh"]
billing = "api"
reserve_usd = 10.0
EOF
# doctor exits non-zero when the default `codex` executor is not installed; the scenarios below
# only use the shell executors and `fake`, so check those instead of requiring codex on PATH.
hikitsugi doctor --json > "$W/doctor.json"
python3 - "$W/doctor.json" <<'PY' && ok "doctor: shell executors and fake ready" || bad "doctor"
import json, sys
d = json.load(open(sys.argv[1]))
need = {"fake", "fixer", "limited", "cheater", "sleeper", "paid"}
st = {e["name"]: e for e in d["executors"]}
missing = [n for n in sorted(need) if not st.get(n, {}).get("ok")]
unexpected = [e["name"] for e in d["executors"] if not e["ok"] and e["name"] != "codex"]
if missing or unexpected:
    print("doctor problems:", missing, unexpected, file=sys.stderr)
    sys.exit(1)
PY

# 1. Rate limit on the first executor -> handoff to the second -> independent check -> accepted.
id=$(hikitsugi add "fix add" --prompt "make add() correct" -x limited -x fixer --accept "sh check.sh" --json | python3 -c "import json,sys;print(json.load(sys.stdin)['id'])")
hikitsugi run >/dev/null
st=$(hikitsugi show $id --json | python3 -c "import json,sys;d=json.load(sys.stdin);print(d['task']['state'], ','.join(a['status'] for a in d['attempts']))")
[ "$st" = "accepted rate_limited,accepted" ] && ok "rate limit -> handoff -> accepted ($st)" || bad "handoff ($st)"
grep -q "a + b" calc.py && ok "agent change is in the user's checkout" || bad "checkout not changed"
cool=$(hikitsugi executors --json | python3 -c "import json,sys,time;e=[e for e in json.load(sys.stdin) if e['name']=='limited'][0];print(e['cooled_until'] is not None and 1700 < e['cooled_until']-time.time() < 1810)")
[ "$cool" = "True" ] && ok "limited executor cooling down (try again in 30 minutes honoured)" || bad "cooldown"
git checkout -q calc.py

# 2. An agent that edits its own check script is rejected (auto-protect).
id=$(hikitsugi add "cheat" --prompt "make add() correct" -x cheater --accept "sh check.sh" --max-attempts 1 --json | python3 -c "import json,sys;print(json.load(sys.stdin)['id'])")
hikitsugi run >/dev/null
st=$(hikitsugi show $id --json | python3 -c "import json,sys;print(json.load(sys.stdin)['task']['state'])")
why=$(hikitsugi show $id --json | python3 -c "import json,sys;d=json.load(sys.stdin);print(' '.join((a.get('summary') or '') for a in d['attempts']) + ' ' + (d['task']['reason'] or ''))")
[ "$st" != "accepted" ] && echo "$why" | grep -qi "protect" && ok "cheating agent rejected for touching a protected file (state $st)" || bad "cheater ($st: $why)"
git checkout -q check.sh calc.py

# 3. Budget: an attempt whose reservation exceeds the global cap never starts.
id=$(hikitsugi add "pricey" --prompt "x" -x paid --accept "sh check.sh" --json | python3 -c "import json,sys;print(json.load(sys.stdin)['id'])")
hikitsugi run >/dev/null
st=$(hikitsugi show $id --json | python3 -c "import json,sys;print(json.load(sys.stdin)['task']['state'])")
[ "$st" = "blocked_budget" ] && ok "over-cap attempt blocked before start" || bad "budget ($st)"
hikitsugi cancel $id >/dev/null

# 4. Worker crash: kill the runner mid-attempt, recover, the task is requeued and the agent is gone.
id=$(hikitsugi add "crash" --prompt "x" -x sleeper -x fixer --accept "sh check.sh" --timeout 60 --json | python3 -c "import json,sys;print(json.load(sys.stdin)['id'])")
hikitsugi run > /dev/null 2>&1 &
RUNNER=$!; sleep 3; kill -9 $RUNNER; wait $RUNNER 2>/dev/null
sleep 2
hikitsugi recover --force >/dev/null
if pgrep -f "$W/agents/sleeper.sh" >/dev/null; then bad "orphan agent still alive after recover"; pkill -f "$W/agents/sleeper.sh"; else ok "orphan agent killed by recover"; fi
st=$(hikitsugi show $id --json | python3 -c "import json,sys;print(json.load(sys.stdin)['task']['state'])")
[ "$st" = "queued" ] && ok "crashed task requeued" || bad "recover ($st)"
hikitsugi cancel $id >/dev/null

# 5. Morning tools.
hikitsugi report --json | python3 -c "import json,sys;d=json.load(sys.stdin);assert len(d['tasks'])==4" && ok "report lists all tasks" || bad "report"
hikitsugi gc --json | python3 -c "import json,sys;d=json.load(sys.stdin);assert d['deleted']" && ok "gc deletes finished-task refs" || bad "gc"
hikitsugi export 1 | grep -q "## Task state" && ok "export prints handoff" || bad "export"
git status --porcelain | grep -v "^?? .hikitsugi" | grep -q . && bad "user checkout left dirty" || ok "user checkout clean after runs"
echo "failures: $FAILS  (workdir $W)"
exit $FAILS
