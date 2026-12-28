"""SQLite storage for quotes and the append-only audit log."""
import json
import sqlite3
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    draft_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    result TEXT NOT NULL,  -- JSON, Deliverable 1 fields
    draft TEXT NOT NULL    -- JSON, the original draft
);
CREATE TABLE IF NOT EXISTS failed_drafts (
    draft TEXT PRIMARY KEY,  -- JSON
    draft_id TEXT,
    at TEXT NOT NULL,        -- latest failure
    error TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    who TEXT NOT NULL,
    action TEXT NOT NULL,
    draft_id TEXT,
    state_before TEXT,
    state_after TEXT,
    comment TEXT,
    rules_version TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
-- INSERT OR REPLACE would overwrite a row without firing the two triggers above.
CREATE TRIGGER IF NOT EXISTS audit_no_replace BEFORE INSERT ON audit
WHEN EXISTS (SELECT 1 FROM audit WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
"""


def connect(path, reset=False):
    """Open the database. `reset` drops everything, audit included: demos only."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    if reset:
        conn.executescript("DROP TABLE IF EXISTS quotes; DROP TABLE IF EXISTS failed_drafts;"
                           " DROP TABLE IF EXISTS audit;")
    conn.executescript(SCHEMA)
    return conn


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def add_audit(conn, who, action, draft_id, rules_version, before=None, after=None, comment=None):
    """Does not commit: call it inside `with conn:`, together with the change it records."""
    conn.execute(
        "INSERT INTO audit (at, who, action, draft_id, state_before, state_after, comment, rules_version)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (_utc_now(), who, action, draft_id, before, after, comment, rules_version))


def save_quote(conn, draft, result, state, rules_version):
    with conn:
        conn.execute("INSERT INTO quotes (draft_id, state, result, draft) VALUES (?, ?, ?, ?)",
                     (draft["draft_id"], state, json.dumps(result), json.dumps(draft)))
        conn.execute("DELETE FROM failed_drafts WHERE draft_id = ?", (draft["draft_id"],))
        add_audit(conn, "system", "processed", draft["draft_id"], rules_version, after=state)


def save_failure(conn, draft, draft_id, error, rules_version):
    """Keep a draft that could not be processed, so it stays visible until a run succeeds."""
    with conn:
        conn.execute("INSERT OR REPLACE INTO failed_drafts (draft, draft_id, at, error) VALUES (?, ?, ?, ?)",
                     (json.dumps(draft), draft_id, _utc_now(), error))
        add_audit(conn, "system", "failed", draft_id, rules_version, comment=error)


def failed_drafts(conn):
    return [{**dict(row), "draft": json.loads(row["draft"])}
            for row in conn.execute("SELECT draft_id, at, error, draft FROM failed_drafts ORDER BY at")]


def change_state(conn, draft_id, who, action, before, after, rules_version, comment=None):
    """Move a quote and audit it in one transaction. False if it was no longer in `before`."""
    with conn:
        changed = conn.execute("UPDATE quotes SET state = ? WHERE draft_id = ? AND state = ?",
                               (after, draft_id, before)).rowcount
        if changed:
            add_audit(conn, who, action, draft_id, rules_version, before, after, comment)
    return bool(changed)


def _quote(row):
    return {"state": row["state"], "result": json.loads(row["result"]), "draft": json.loads(row["draft"])}


def all_quotes(conn):
    """{draft_id: {"state", "result", "draft"}} in processing order"""
    return {row["draft_id"]: _quote(row) for row in conn.execute("SELECT * FROM quotes ORDER BY rowid")}


def get_quote(conn, draft_id):
    row = conn.execute("SELECT * FROM quotes WHERE draft_id = ?", (draft_id,)).fetchone()
    return _quote(row) if row else None


def audit_rows(conn, draft_id):
    return [dict(row) for row in conn.execute("SELECT * FROM audit WHERE draft_id = ? ORDER BY id", (draft_id,))]
