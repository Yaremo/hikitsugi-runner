"""SQLite (WAL) store. All durable state lives here; a worker holds nothing it cannot rebuild."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)",
    """CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  prompt TEXT NOT NULL,
  workdir TEXT NOT NULL,
  lock_key TEXT NOT NULL,
  executors TEXT NOT NULL,
  exec_index INTEGER NOT NULL DEFAULT 0,
  accept TEXT NOT NULL DEFAULT '[]',
  state TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 0,
  priority INTEGER NOT NULL DEFAULT 100,
  max_attempts INTEGER NOT NULL DEFAULT 2,
  max_deferrals INTEGER NOT NULL DEFAULT 20,
  deferrals INTEGER NOT NULL DEFAULT 0,
  budget_usd REAL,
  timeout_s REAL NOT NULL DEFAULT 1800,
  not_before REAL,
  lease_owner TEXT,
  lease_expires REAL,
  reason TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state, priority, id)",
    """CREATE TABLE IF NOT EXISTS attempts(
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  executor TEXT NOT NULL,
  status TEXT NOT NULL,
  pid INTEGER,
  started_at REAL NOT NULL,
  ended_at REAL,
  exit_code INTEGER,
  summary TEXT,
  log_dir TEXT)""",
    "CREATE INDEX IF NOT EXISTS attempts_task ON attempts(task_id)",
    """CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY,
  attempt_id INTEGER NOT NULL UNIQUE REFERENCES attempts(id),
  task_id INTEGER NOT NULL,
  executor TEXT NOT NULL,
  model TEXT,
  billing TEXT NOT NULL,
  input_tokens INTEGER,
  cached_input_tokens INTEGER,
  output_tokens INTEGER,
  reasoning_tokens INTEGER,
  cost_usd REAL,
  duration_s REAL,
  at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS executor_state(
  name TEXT PRIMARY KEY,
  cooled_until REAL,
  consecutive INTEGER NOT NULL DEFAULT 0,
  reason TEXT)""",
    """CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY,
  task_id INTEGER,
  attempt_id INTEGER,
  kind TEXT NOT NULL,
  data TEXT,
  at REAL NOT NULL)""",
]

# v2 columns, added by migrate() to databases created by v1.
COLUMNS_V2 = {
    "tasks": [("protect", "TEXT NOT NULL DEFAULT '[]'"), ("accept_in", "TEXT NOT NULL DEFAULT 'auto'"),
              ("baseline_rev", "TEXT")],
    "attempts": [("pre_rev", "TEXT"), ("post_rev", "TEXT"), ("diff_stat", "TEXT"), ("session_id", "TEXT"),
                 ("reserved_usd", "REAL"), ("reservation_open", "INTEGER NOT NULL DEFAULT 0"),
                 ("quota_key", "TEXT"), ("billing", "TEXT")],
    "ledger": [("estimated", "INTEGER NOT NULL DEFAULT 0"), ("quota_key", "TEXT")],
}

# Attempt statuses: running | ok | error | timeout | rate_limited | abandoned | rejected | accepted | cancelled
# Billing: api (cost_usd metered) | subscription | local | free | unknown (cost_usd NULL = not metered in money)

ALLOWED: dict[str, set[str]] = {
    "queued": {"running", "cancelled", "blocked_budget", "needs_human"},
    "running": {"verifying", "queued", "needs_human", "cancelled", "blocked_budget"},
    "verifying": {"accepted", "queued", "needs_human", "blocked_budget", "cancelled"},
    "blocked_budget": {"queued", "cancelled"},
    "needs_human": {"queued", "cancelled"},
    "accepted": set(),
    "cancelled": set(),
}
STATES = tuple(ALLOWED)


class TransitionError(RuntimeError):
    pass


def connect(path: Path | str) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    with tx(conn):
        for stmt in SCHEMA:
            conn.execute(stmt)
        migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    for table, cols in COLUMNS_V2.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(SCHEMA_VERSION),))


@contextmanager
def tx(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE transaction; nested use joins the outer transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def event(conn: sqlite3.Connection, kind: str, task_id: int | None = None,
          attempt_id: int | None = None, at: float | None = None, **data) -> None:
    conn.execute(
        "INSERT INTO events(task_id, attempt_id, kind, data, at) VALUES(?,?,?,?,?)",
        (task_id, attempt_id, kind, json.dumps(data, sort_keys=True, default=str) if data else None,
         time.time() if at is None else at),
    )


def transition(conn: sqlite3.Connection, task_id: int, frm: str, to: str,
               at: float | None = None, **fields) -> bool:
    """Compare-and-set state change.

    Returns True if applied, False if the task is already in the target state (idempotent
    replay of the same transition). Raises TransitionError for anything else."""
    if to not in ALLOWED.get(frm, set()):
        raise TransitionError(f"illegal transition {frm} -> {to}")
    now = time.time() if at is None else at
    cols = ["state=?", "version=version+1", "updated_at=?"]
    vals: list = [to, now]
    for k, v in fields.items():
        cols.append(f"{k}=?")
        vals.append(v)
    with tx(conn):
        cur = conn.execute(f"UPDATE tasks SET {', '.join(cols)} WHERE id=? AND state=?",
                           (*vals, task_id, frm))
        if cur.rowcount == 1:
            logged = {k: v for k, v in fields.items() if k in ("reason", "exec_index", "not_before")}
            event(conn, "state", task_id, at=now, frm=frm, to=to, **logged)
            return True
        row = conn.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise TransitionError(f"task {task_id} not found")
        if row["state"] == to:
            return False
        raise TransitionError(f"task {task_id} is {row['state']}, expected {frm}")
