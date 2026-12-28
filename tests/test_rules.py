import json
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from quotes.reporting import load_reporting
from quotes.rules import (NoApproverAvailable, data_flags, find_approver, find_duplicate,
                          parse_rules, price_quote, route)

ROOT = Path(__file__).parent.parent
CONFIG = (ROOT / "config/approval_rules.json").read_text()
RULES = parse_rules(CONFIG)
NOW = datetime.fromisoformat("2026-10-12T09:30:00-05:00")
TODAY = NOW.date()


def person(id, role, region="ALL", backup="", out=(None, None)):
    return {"approver_id": id, "role": role, "region": region, "backup_approver_id": backup,
            "out_of_office_from": out[0], "out_of_office_to": out[1]}


def team(*people):
    return {p["approver_id"]: p for p in people}


OUT_TODAY = (TODAY, TODAY)
TEAM = team(person("RM", "regional_manager", "West", "DIR"), person("RM-E", "regional_manager", "East", "DIR"),
            person("DIR", "sales_operations_director", backup="VP"), person("VP", "vp_sales"))
SPECIALIST = ("specialist_only", None)
MANAGER = ("approver_required", "RM")
VP = ("approver_required", "VP")


def draft(discount=0, lines=(("P1", 1),), created_at="2026-10-12T09:00:00-05:00", draft_id="D1", rfq_id="R1"):
    return {"draft_id": draft_id, "rfq_id": rfq_id, "customer_id": "C1", "created_at": created_at,
            "proposed_discount_pct": discount,
            "lines": [{"line": i, "part_number": p, "quantity": q, "unit": "EA", "extraction_confidence": 0.97}
                      for i, (p, q) in enumerate(lines, 1)]}


def price(discount=0, list_price="100", contracts=()):
    return price_quote(draft(discount), {"P1": {"list_price": D(list_price)}}, {("C1", "P1"): list(contracts)}, TODAY)


def routed(discount, list_price="100", rules=RULES):
    """Price a one-line quote and route it, so the boundaries go through the real arithmetic."""
    quote = price(discount, list_price)
    return route(quote["effective_discount_pct"], quote["net_total"], "West", TEAM, TODAY, rules)


# --- Tiers and boundaries ---

@pytest.mark.parametrize("discount, list_price, expected", [
    (5, "100", SPECIALIST),
    (20, "100", MANAGER),
    (30, "100", VP),
    (0, "30000", MANAGER),
    (15, "100", SPECIALIST),
    (15.0001, "100", MANAGER),  # would be 15.00 if rounded first
    (25, "100", MANAGER),
    (25.0001, "100", VP),
    (0, "24999.99", SPECIALIST),
    (0, "24999.996", SPECIALIST),  # would be 25000.00 if rounded first
    (0, "25000", MANAGER),
    (30, "100000", VP),  # net 70,000: VP wins over the $25,000 rule
])
def test_routing(discount, list_price, expected):
    assert routed(discount, list_price) == expected


def test_changing_a_threshold_in_the_config_changes_the_route():
    assert routed(12) == SPECIALIST
    config = json.loads(CONFIG)
    config["tiers"][1]["discount_over_pct"] = 10
    assert routed(12, rules=parse_rules(json.dumps(config))) == MANAGER


@pytest.mark.parametrize("change", [
    lambda c: c["tiers"][0].update(discount_over_pct=101),
    lambda c: c["tiers"][0].update(discount_over_pct=-1),
    lambda c: c["tiers"][0].update(discount_over_pct="25"),
    lambda c: c["tiers"][0].update(discount_ovr_pct=25),
    lambda c: c["tiers"].pop(),
    lambda c: c.pop("version"),
    lambda c: c["tiers"].insert(0, c["tiers"].pop(1)),  # manager first: a 30% discount would skip the VP
    lambda c: c["tiers"][1].update(discount_over_pct=25),  # same threshold twice: the second never matches
    lambda c: c["tiers"][0].update(net_total_at_least=25000),
])
def test_bad_config_is_rejected(change):
    config = json.loads(CONFIG)
    change(config)
    with pytest.raises(ValueError):
        parse_rules(json.dumps(config))


# --- Approvers ---

def manager_for(approvers, today=TODAY):
    return find_approver("regional_manager", "West", approvers, today)


def test_backup_approver_and_inclusive_dates():
    away = (date(2026, 10, 12), date(2026, 10, 16))
    approvers = team(person("RM", "regional_manager", "West", "DIR", away), person("DIR", "director"))
    days = {11: "RM", 12: "DIR", 16: "DIR", 17: "RM"}
    assert {d: manager_for(approvers, date(2026, 10, d)) for d in days} == days


def test_backup_chain_when_first_backup_is_also_out():
    assert manager_for(team(person("RM", "regional_manager", "West", "DIR", OUT_TODAY),
                            person("DIR", "director", backup="VP", out=OUT_TODAY),
                            person("VP", "vp_sales"))) == "VP"


@pytest.mark.parametrize("last_backup", ["", "RM"], ids=["chain ends", "cycle"])
def test_nobody_available(last_backup):
    with pytest.raises(NoApproverAvailable):
        manager_for(team(person("RM", "regional_manager", "West", "DIR", OUT_TODAY),
                         person("DIR", "director", backup=last_backup, out=OUT_TODAY)))


# --- Pricing ---

def contract(price, start, end):
    return {"contract_price": D(price), "valid_from": start, "valid_to": end}


@pytest.mark.parametrize("start, end", [(date(2026, 1, 1), date(2026, 12, 31)), OUT_TODAY])
def test_valid_contract_price_with_discount_on_top(start, end):
    quote = price(10, contracts=[contract("80", start, end)])
    assert quote["lines"][0]["price_source"] == "contract"
    assert (quote["net_total"], quote["effective_discount_pct"], quote["flags"]) == (72, 28, [])


def test_expired_contract_uses_list_price_and_flags_the_line():
    quote = price(10, contracts=[contract("80", date(2025, 1, 1), TODAY - timedelta(days=1))])
    assert quote["lines"][0]["price_source"] == "list"
    assert quote["net_total"] == 90
    assert [f["line"] for f in quote["flags"]] == [1]
    assert "expired" in quote["flags"][0]["reason"]


@pytest.mark.parametrize("bad", [
    draft(lines=[("P1", 0)]), draft(lines=[("P1", "abc")]), draft(lines=[("NOPE", 1)]), draft(lines=[]), draft(101),
])
def test_unpriceable_draft_is_rejected(bad):
    with pytest.raises(ValueError):
        price_quote(bad, {"P1": {"list_price": D(100)}}, {}, TODAY)


# --- Duplicates ---

LINES = [("P1", 3), ("P2", 5)]
ORIGINAL = draft(lines=LINES, created_at="2026-10-11T09:00:00-05:00")


@pytest.mark.parametrize("change, expected", [
    ({"lines": LINES[::-1]}, "D1"),
    ({"lines": [("P1", 3), ("P2", 6)]}, None),
    ({"rfq_id": "R2"}, None),
    ({"created_at": "2026-10-12T09:00:00-05:00"}, "D1"),  # exactly 24 h
    ({"created_at": "2026-10-12T09:00:01-05:00"}, None),
], ids=["other order", "other quantity", "other rfq", "exactly 24 h", "over 24 h"])
def test_duplicates(change, expected):
    new = draft(**{"draft_id": "D2", "lines": LINES, "created_at": "2026-10-11T10:00:00-05:00", **change})
    assert find_duplicate(new, [ORIGINAL], RULES) == expected


def test_duplicate_of_a_duplicate_points_to_the_original():
    second = draft(lines=LINES, draft_id="D2", created_at="2026-10-12T05:00:00-05:00")
    third = draft(lines=LINES, draft_id="D3", created_at="2026-10-12T15:00:00-05:00")
    assert find_duplicate(third, [ORIGINAL, second], RULES) == "D1"


# --- Flags ---

def test_data_flags():
    def item(quantity, hours_old):
        return {"warehouses": {"DAL": 0, "PHX": quantity}, "as_of": (NOW - timedelta(hours=hours_old)).isoformat()}

    lines = draft(lines=[("OK", 1), ("OUT", 1), ("OLD", 1), ("MISSING", 1), ("OK", 1)])["lines"]
    lines[0]["extraction_confidence"] = 0.85
    lines[4]["extraction_confidence"] = 0.84
    stock = {"OK": item(1, 24), "OUT": item(0, 1), "OLD": item(1, 25)}

    flags = data_flags(lines, stock, NOW - timedelta(hours=36), NOW, RULES)
    assert [(f["line"], f["reason"].split(":")[0]) for f in flags] == [
        (2, "out of stock in all warehouses"), (3, "stock reading is old"),
        (4, "part not found in the stock API"), (5, "low extraction confidence")]

    flags = data_flags(lines[:4], None, NOW - timedelta(hours=37), NOW, RULES)
    assert [f["line"] for f in flags] == [None, None]
    assert flags[1]["reason"] == "stock unavailable after retries"


# --- The sample drafts against the real export ---

def test_sample_drafts():
    db = load_reporting(ROOT / "data/reporting_db")
    drafts = json.loads((ROOT / "data/draft_quotes.json").read_text())["drafts"]
    result = {}
    for i, d in enumerate(drafts):
        quote = price_quote(d, db["products"], db["contracts"], TODAY)
        region = db["customers"][d["customer_id"]]["region"]
        original = find_duplicate(d, drafts[:i], RULES)
        result[d["draft_id"]] = original or route(
            quote["effective_discount_pct"], quote["net_total"], region, db["approvers"], TODAY, RULES)[1]
    assert result == {
        "DQ-24101": None, "DQ-24102": "U01", "DQ-24103": "U05", "DQ-24104": "U05", "DQ-24105": None,
        "DQ-24106": "U04", "DQ-24107": "U01", "DQ-24108": None, "DQ-24109": "U04", "DQ-24110": "DQ-24102"}
