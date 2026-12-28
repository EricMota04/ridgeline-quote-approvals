import json
import sqlite3
from pathlib import Path

import pytest

from quotes import store
from quotes.process import DATA, business_now, main, process
from quotes.reporting import load_reporting
from quotes.rules import parse_rules

ROOT = Path(__file__).parent.parent
RULES = parse_rules((ROOT / "config/approval_rules.json").read_text())
DB = load_reporting(DATA / "reporting_db")
STOCK = json.loads((DATA / "stock_fixture.json").read_text())


def drafts():
    return json.loads((DATA / "draft_quotes.json").read_text())["drafts"]


def stock_ok(parts):
    return {p: STOCK[p] for p in parts if p in STOCK}, set()


@pytest.fixture
def conn(tmp_path):
    conn = store.connect(tmp_path / "test.db")
    yield conn
    conn.close()


def run(conn, items, fetch=stock_ok):
    return process(items, conn, RULES, DB, business_now(), fetch)


def audit(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM audit ORDER BY id")]


# --- Audit ---

@pytest.mark.parametrize("sql", [
    "UPDATE audit SET who = 'someone else'",
    "DELETE FROM audit",
    "INSERT OR REPLACE INTO audit (id, at, who, action, rules_version) VALUES (1, '', 'x', 'x', 'x')",
])
def test_audit_rows_cannot_be_changed_or_deleted(conn, sql):
    with conn:
        store.add_audit(conn, "S01", "approved", "D1", "v1")
    before = audit(conn)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"), conn:
        conn.execute(sql)
    assert audit(conn) == before and len(before) == 1


def test_state_change_is_audited_once_and_a_repeat_is_refused(conn):
    run(conn, drafts()[:1])
    change = ("DQ-24101", "S01", "approve", "pending_specialist", "approved", "v1", "ok")
    assert store.change_state(conn, *change) is True
    assert store.change_state(conn, *change) is False
    rows = audit(conn)
    assert [(r["who"], r["action"], r["state_before"], r["state_after"]) for r in rows] == [
        ("system", "processed", None, "pending_specialist"),
        ("S01", "approve", "pending_specialist", "approved")]


def test_state_change_rolls_back_if_the_audit_row_fails(conn):
    run(conn, drafts()[:1])
    with pytest.raises(sqlite3.IntegrityError):  # who is NOT NULL
        store.change_state(conn, "DQ-24101", None, "approve", "pending_specialist", "approved", "v1")
    assert store.all_quotes(conn)["DQ-24101"]["state"] == "pending_specialist"


# --- Processing ---

@pytest.mark.parametrize("break_draft", [
    lambda d: d["lines"][0].update(part_number="NOPE"),
    lambda d: d["lines"][0].pop("quantity"),
    lambda d: d["lines"][0].pop("extraction_confidence"),
    lambda d: d.update(customer_id="C9999"),
    lambda d: d.update(created_at="yesterday"),
    lambda d: d.pop("draft_id"),
])
def test_one_invalid_draft_does_not_stop_the_others(conn, break_draft):
    items = drafts()[:3]
    break_draft(items[1])
    results, failures = run(conn, items)
    assert [r["draft_id"] for r in results] == ["DQ-24101", "DQ-24103"]
    assert failures == 1
    failed = [r for r in audit(conn) if r["action"] == "failed"]
    assert [r["draft_id"] for r in failed] == [items[1].get("draft_id")]


def test_stock_outage_adds_one_flag_and_routing_still_completes(conn):
    results, failures = run(conn, drafts(), fetch=lambda parts: ({}, set(parts)))
    assert (len(results), failures) == (10, 0)
    for result in results:
        stock_flags = [f for f in result["specialist_review_flags"] if "stock" in f["reason"]]
        assert stock_flags == [{"line": None, "reason": "stock unavailable after retries"}]
    assert results[2]["approver_id"] == "U05"


def test_rerun_keeps_the_state(conn):
    first, _ = run(conn, drafts())
    store.change_state(conn, "DQ-24101", "S01", "approve", "pending_specialist", "approved", "v1")
    rows = len(audit(conn))
    assert run(conn, drafts()) == (first, 0)
    assert store.all_quotes(conn)["DQ-24101"]["state"] == "approved"
    assert len(audit(conn)) == rows


def test_known_id_with_different_content_fails_and_keeps_the_stored_quote(conn):
    first, _ = run(conn, drafts()[:1])
    changed = drafts()[:1]
    changed[0]["proposed_discount_pct"] = 50
    assert run(conn, changed) == (first, 1)


@pytest.mark.parametrize("option", ["--db", "--output"])
@pytest.mark.parametrize("folder", ["data", "DATA", "outputs/../data/reporting_db"])
def test_cli_refuses_to_write_inside_data(option, folder, capsys):
    if not (ROOT / folder).exists() and folder == "DATA":
        pytest.skip("case-sensitive file system")
    with pytest.raises(SystemExit):
        main([option, str(ROOT / folder / "x.db")])
    assert "refusing to write inside data/" in capsys.readouterr().err
    assert not (ROOT / folder / "x.db").exists()


# --- Regressions from the code review ---

def test_older_twin_arriving_in_a_later_run_is_a_duplicate(conn):
    older, newer = drafts()[1], drafts()[9]  # DQ-24102 at 08:11, DQ-24110 at 09:25
    third = {**newer, "draft_id": "DQ-THIRD", "created_at": "2026-10-12T09:28:00-05:00"}
    for draft in (newer, older, third):
        run(conn, [draft])
    quotes = store.all_quotes(conn)
    assert {i: (q["state"], q["result"]["duplicate_of"]) for i, q in quotes.items()} == {
        "DQ-24110": ("pending_specialist", None),
        "DQ-24102": ("duplicate", "DQ-24110"),
        "DQ-THIRD": ("duplicate", "DQ-24110")}  # the open quote, not the other duplicate


@pytest.mark.parametrize("db, output", [("x.db", "x.db"), ("x.db", "X.db"), ("other.db", "x.db")])
def test_cli_refuses_to_overwrite_a_database_with_the_output(tmp_path, capsys, db, output):
    conn = store.connect(tmp_path / "x.db")
    run(conn, drafts())
    conn.close()
    before = (tmp_path / "x.db").read_bytes()
    with pytest.raises(SystemExit):
        main(["--reset", "--db", str(tmp_path / db), "--output", str(tmp_path / output)])
    assert "database" in capsys.readouterr().err
    assert (tmp_path / "x.db").read_bytes() == before


def test_failed_draft_is_kept_until_it_is_processed(conn):
    draft = drafts()[3]  # 30% discount: needs the VP, who has no backup
    vp_out = {**DB, "approvers": {**DB["approvers"], "U05": {
        **DB["approvers"]["U05"], "out_of_office_from": business_now().date()}}}
    for _ in range(2):  # failing twice still lists it once
        process([draft], conn, RULES, vp_out, business_now(), stock_ok)
    [failed] = store.failed_drafts(conn)
    assert (failed["draft_id"], failed["draft"]) == ("DQ-24104", draft)
    assert "no vp_sales or backup available" in failed["error"]

    run(conn, [draft])  # the VP is back
    assert store.failed_drafts(conn) == []
    assert [r["action"] for r in audit(conn)] == ["failed", "failed", "processed"]
