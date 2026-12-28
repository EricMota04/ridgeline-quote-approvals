"""Pricing, routing, flags and duplicates. Pure functions, no I/O.

Money and percentages are unrounded Decimals; round only for output.
"""
import json
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation


class NoApproverAvailable(Exception):
    """Nobody in the backup chain is in office."""


def _number(value, name):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        number = Decimal("NaN")
    if not number.is_finite():
        raise ValueError(f"{name} is not a number: {value!r}")
    return number


# --- Config ---

LIMITS = {  # setting: (min, max)
    "min_extraction_confidence": (0, 1),
    "max_stock_age_hours": (0, None),
    "max_export_age_hours": (0, None),
    "duplicate_window_hours": (0, None),
}
CONDITIONS = {"discount_over_pct": (0, 100), "net_total_at_least": (0, None)}


def _check_limits(settings, limits, where):
    for key, (low, high) in limits.items():
        value = settings[key]
        if not isinstance(value, Decimal) or value < low or (high is not None and value > high):
            raise ValueError(f"{where}: {key} must be a number from {low} to {high or 'any'}, got {value!r}")


def parse_rules(text):
    """Parse and validate the rules JSON. Raises ValueError if it cannot be trusted."""
    rules = json.loads(text, parse_float=Decimal, parse_int=Decimal)
    expected = {"version", "tiers", *LIMITS}
    if not isinstance(rules, dict) or set(rules) != expected:
        raise ValueError(f"rules must have exactly these keys: {sorted(expected)}")
    if not isinstance(rules["version"], str) or not rules["version"]:
        raise ValueError("rules: version must be a non-empty string")
    _check_limits(rules, LIMITS, "rules")

    if not isinstance(rules["tiers"], list) or not rules["tiers"]:
        raise ValueError("rules: tiers must be a non-empty list")
    for tier in rules["tiers"]:
        # A misspelled condition would silently stop escalating, so unknown keys are errors.
        if not isinstance(tier, dict) or not {"name", "role"} <= set(tier) <= {"name", "role", *CONDITIONS}:
            raise ValueError(f"tier has missing or unknown keys: {tier}")
        conditions = {key: CONDITIONS[key] for key in CONDITIONS if key in tier}
        _check_limits(tier, conditions, f"tier {tier['name']}")
        is_last = tier is rules["tiers"][-1]
        if is_last and (conditions or tier["role"] is not None):
            raise ValueError("the last tier must be specialist only: null role and no conditions")
        if not is_last and not (conditions and tier["role"]):
            raise ValueError(f"tier {tier['name']} needs a role and at least one condition")
    # First match wins, so a lower threshold listed first would hide the stricter tier after it.
    for key in CONDITIONS:
        thresholds = [tier[key] for tier in rules["tiers"] if key in tier]
        if thresholds != sorted(set(thresholds), reverse=True):
            raise ValueError(f"tiers must be listed from highest to lowest {key}, got {[str(t) for t in thresholds]}")
    return rules


# --- Pricing ---

def price_quote(draft, products, contracts, today):
    """Price every line and total the quote. Raises ValueError if a line cannot be priced."""
    discount = _number(draft["proposed_discount_pct"], "proposed_discount_pct")
    if not 0 <= discount <= 100:
        raise ValueError(f"proposed_discount_pct must be 0-100, got {discount}")

    lines, flags, list_total, net_total = [], [], Decimal(0), Decimal(0)
    for line in draft["lines"]:
        part = line["part_number"]
        quantity = _number(line["quantity"], "quantity")
        if quantity <= 0:
            raise ValueError(f"line {line['line']}: quantity must be positive, got {quantity}")
        if part not in products:
            raise ValueError(f"line {line['line']}: part {part} is not in the reporting database")

        list_price = products[part]["list_price"]
        offers = contracts.get((draft["customer_id"], part), [])
        valid = [c for c in offers if c["valid_from"] <= today <= c["valid_to"]]
        if valid:
            unit_price, source = max(valid, key=lambda c: c["valid_from"])["contract_price"], "contract"
        else:
            unit_price, source = list_price, "list"
            expired = [c["valid_to"] for c in offers if c["valid_to"] < today]
            if expired:
                flags.append({"line": line["line"], "reason": f"contract price expired {max(expired)}, list price used"})

        net = unit_price * quantity * (100 - discount) / 100
        list_total += list_price * quantity
        net_total += net
        lines.append({"line": line["line"], "part_number": part, "quantity": quantity,
                      "unit_price": unit_price, "price_source": source, "net": net})

    if list_total <= 0:
        raise ValueError("quote has no value at list price")
    return {"lines": lines, "flags": flags, "list_total": list_total, "net_total": net_total,
            "effective_discount_pct": (1 - net_total / list_total) * 100}


# --- Routing ---

def pick_tier(effective_discount_pct, net_total, rules):
    """First matching tier wins; the last one has no conditions and always matches."""
    for tier in rules["tiers"][:-1]:
        if "discount_over_pct" in tier and effective_discount_pct > tier["discount_over_pct"]:
            return tier
        if "net_total_at_least" in tier and net_total >= tier["net_total_at_least"]:
            return tier
    return rules["tiers"][-1]


def _is_out(approver, today):
    start, end = approver["out_of_office_from"], approver["out_of_office_to"]
    return bool(start or end) and (start or date.min) <= today <= (end or date.max)


def find_approver(role, region, approvers, today):
    """Id of the approver for the role and region, following backups while people are out."""
    current = next((a["approver_id"] for a in approvers.values()
                    if a["role"] == role and a["region"] in (region, "ALL")), None)
    tried = []
    while current in approvers and current not in tried:
        if not _is_out(approvers[current], today):
            return current
        tried.append(current)
        current = approvers[current]["backup_approver_id"]
    raise NoApproverAvailable(f"no {role} or backup available for {region} on {today} (tried {tried})")


def route(effective_discount_pct, net_total, region, approvers, today, rules):
    """Return (status, approver_id)."""
    role = pick_tier(effective_discount_pct, net_total, rules)["role"]
    if role is None:
        return "specialist_only", None
    return "approver_required", find_approver(role, region, approvers, today)


# --- Flags ---

def data_flags(lines, stock, exported_at, now, rules):
    """Flags for the specialist; they never change the approver.

    `stock` maps part number to its stock API item; None means the API was unavailable.
    """
    flags = []
    if now - exported_at > timedelta(hours=float(rules["max_export_age_hours"])):
        flags.append({"line": None, "reason": f"reporting export is old: {exported_at.isoformat()}"})
    if stock is None:
        flags.append({"line": None, "reason": "stock unavailable after retries"})

    for line in lines:
        def flag(reason):
            flags.append({"line": line["line"], "reason": reason})

        confidence = _number(line["extraction_confidence"], "extraction_confidence")
        if confidence < rules["min_extraction_confidence"]:
            flag(f"low extraction confidence: {confidence}")
        if stock is None:
            continue
        item = stock.get(line["part_number"])
        if item is None:
            flag("part not found in the stock API")
            continue
        if not any(quantity > 0 for quantity in item["warehouses"].values()):
            flag("out of stock in all warehouses")
        if now - datetime.fromisoformat(item["as_of"]) > timedelta(hours=float(rules["max_stock_age_hours"])):
            flag(f"stock reading is old: {item['as_of']}")
    return flags


# --- Duplicates ---

def _line_key(draft):
    return Counter((l["part_number"], _number(l["quantity"], "quantity"), l["unit"]) for l in draft["lines"])


def find_duplicate(draft, earlier, rules):
    """Id of the original draft that this one repeats, or None.

    `earlier` is in processing order. A twin processed earlier may have a later created_at.
    """
    window = timedelta(hours=float(rules["duplicate_window_hours"]))
    created = datetime.fromisoformat(draft["created_at"])
    for i, other in enumerate(earlier):
        age = created - datetime.fromisoformat(other["created_at"])
        if (other["rfq_id"] == draft["rfq_id"] and abs(age) <= window
                and _line_key(other) == _line_key(draft)):
            # The match may itself be a duplicate: point to the first one in the chain.
            return find_duplicate(other, earlier[:i], rules) or other["draft_id"]
    return None
