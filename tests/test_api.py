import json

import pytest
from fastapi.testclient import TestClient

from quotes import store
from quotes.api import app
from quotes.process import DATA, DEFAULTS, business_now, process
from quotes.reporting import load_reporting
from quotes.rules import parse_rules

# From the sample drafts: who is routed and what is flagged.
SPECIALIST_ONLY = "DQ-24101"  # no flags
MANAGER = "DQ-24102"          # U01, no flags
VP_FLAGGED = "DQ-24103"       # U05, part not found
DUPLICATE = "DQ-24110"


@pytest.fixture
def api(tmp_path, monkeypatch):
    """Call the API over a fresh database with the 10 sample drafts: api(method, path, user, **json)."""
    for name, value in DEFAULTS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    stock = json.loads((DATA / "stock_fixture.json").read_text())
    drafts = json.loads((DATA / "draft_quotes.json").read_text())["drafts"]
    with open(DEFAULTS["RULES_PATH"]) as f:
        rules = parse_rules(f.read())
    conn = store.connect(tmp_path / "test.db")
    process(drafts, conn, rules, load_reporting(DEFAULTS["REPORTING_DIR"]), business_now(),
            lambda parts: ({p: stock[p] for p in parts if p in stock}, set()))
    conn.close()
    client = TestClient(app)

    def call(method, path, user="S01", **body):
        headers = {"X-User-Id": user} if user else {}
        return client.request(method, f"/quotes{path}", headers=headers, json=body or None)
    return call


def act(api, draft_id, action, user, **body):
    """Returns (HTTP code, state afterwards)."""
    response = api("POST", f"/{draft_id}/{action}", user, **body)
    return response.status_code, api("GET", f"/{draft_id}").json()["state"]


def trail(api, draft_id):
    """Audit rows after the initial 'processed' one."""
    rows = api("GET", f"/{draft_id}/audit").json()
    assert rows[0]["action"] == "processed"
    return [(r["who"], r["action"], r["state_before"], r["state_after"], r["comment"]) for r in rows[1:]]


def test_specialist_only_quote_ends_approved(api):
    assert act(api, SPECIALIST_ONLY, "approve", "S01") == (200, "approved")
    assert trail(api, SPECIALIST_ONLY) == [("S01", "approve", "pending_specialist", "approved", None)]


def test_specialist_then_routed_approver(api):
    assert act(api, MANAGER, "approve", "S01") == (200, "pending_approver")
    assert act(api, MANAGER, "approve", "U01", comment="fine") == (200, "approved")
    assert trail(api, MANAGER) == [
        ("S01", "approve", "pending_specialist", "pending_approver", None),
        ("U01", "approve", "pending_approver", "approved", "fine")]


def test_manager_cannot_act_before_the_specialist(api):
    for action in ("approve", "reject"):
        assert act(api, MANAGER, action, "U01") == (403, "pending_specialist")
    assert trail(api, MANAGER) == [
        ("U01", "approve_denied_403", "pending_specialist", "pending_specialist", None),
        ("U01", "reject_denied_403", "pending_specialist", "pending_specialist", None)]


@pytest.mark.parametrize("user", ["U03", "U05", "S01"])
def test_only_the_routed_approver_can_act(api, user):
    act(api, MANAGER, "approve", "S01")
    assert act(api, MANAGER, "approve", user) == (403, "pending_approver")
    assert trail(api, MANAGER)[-1] == (user, "approve_denied_403", "pending_approver", "pending_approver", None)


@pytest.mark.parametrize("user", [None, "", "U99"])
def test_unknown_user_gets_401_everywhere_and_no_audit_row(api, user):
    for method, path in [("GET", ""), ("GET", f"/{MANAGER}"), ("GET", f"/{MANAGER}/audit"),
                         ("POST", f"/{MANAGER}/approve"), ("POST", f"/{MANAGER}/reject")]:
        assert api(method, path, user).status_code == 401
    assert trail(api, MANAGER) == []


def test_second_approval_gets_409(api):
    act(api, SPECIALIST_ONLY, "approve", "S01")
    assert act(api, SPECIALIST_ONLY, "approve", "S02") == (409, "approved")
    assert trail(api, SPECIALIST_ONLY)[-1] == ("S02", "approve_denied_409", "approved", "approved", None)


def test_losing_a_race_gets_409(api, monkeypatch):
    """Someone else approves between our read and our write."""
    real = store.change_state

    def beaten(conn, draft_id, who, *args):
        real(conn, draft_id, "S02", *args)
        return real(conn, draft_id, who, *args)

    monkeypatch.setattr(store, "change_state", beaten)
    assert act(api, SPECIALIST_ONLY, "approve", "S01") == (409, "approved")
    assert [row[:2] for row in trail(api, SPECIALIST_ONLY)] == [("S02", "approve"), ("S01", "approve_denied_409")]


def test_flagged_quote_needs_a_comment_to_be_approved(api):
    assert act(api, VP_FLAGGED, "approve", "S01") == (422, "pending_specialist")
    assert act(api, VP_FLAGGED, "approve", "S01", comment="  ") == (422, "pending_specialist")
    assert act(api, VP_FLAGGED, "approve", "S01", comment="backorder") == (200, "pending_approver")
    assert trail(api, VP_FLAGGED) == [
        ("S01", "approve_denied_422", "pending_specialist", "pending_specialist", None),
        ("S01", "approve_denied_422", "pending_specialist", "pending_specialist", None),
        ("S01", "approve", "pending_specialist", "pending_approver", "backorder")]


def test_reject_from_either_state(api):
    assert act(api, VP_FLAGGED, "reject", "S01") == (200, "rejected")  # flags do not block a rejection
    act(api, MANAGER, "approve", "S01")
    assert act(api, MANAGER, "reject", "U01", comment="too low") == (200, "rejected")
    assert trail(api, MANAGER)[-1] == ("U01", "reject", "pending_approver", "rejected", "too low")


@pytest.mark.parametrize("user", ["S01", "U01"])
def test_duplicate_cannot_be_approved(api, user):
    assert act(api, DUPLICATE, "approve", user, comment="please") == (409, "duplicate")
    assert trail(api, DUPLICATE) == [(user, "approve_denied_409", "duplicate", "duplicate", "please")]


def test_reads(api):
    fields = {"draft_id", "status", "net_total", "effective_discount_pct", "approver_id",
              "specialist_review_flags", "duplicate_of", "state"}
    quotes = api("GET", "").json()
    assert len(quotes) == 10 and all(set(q) == fields for q in quotes)
    assert [q["draft_id"] for q in api("GET", "?state=duplicate").json()] == [DUPLICATE]
    assert api("GET", "?state=nonsense").status_code == 422
    one = api("GET", f"/{MANAGER}").json()
    assert set(one) == fields | {"draft"} and one["draft"]["rfq_id"] == "RFQ-1010"
    for method, path in [("GET", "/NOPE"), ("GET", "/NOPE/audit"), ("POST", "/NOPE/approve")]:
        assert api(method, path).status_code == 404


def test_failed_drafts_are_listed(api, tmp_path):
    conn = store.connect(tmp_path / "test.db")
    store.save_failure(conn, {"draft_id": "DQ-BAD", "lines": []}, "DQ-BAD", "no value", "v1")
    conn.close()
    client = TestClient(app)
    assert client.get("/failed-drafts").status_code == 401
    [failed] = client.get("/failed-drafts", headers={"X-User-Id": "S01"}).json()
    assert (failed["draft_id"], failed["error"]) == ("DQ-BAD", "no value")
    assert failed["draft"] == {"draft_id": "DQ-BAD", "lines": []}
