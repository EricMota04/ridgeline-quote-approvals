"""Processes the drafts: price, check stock, route, store.

python -m quotes.process [--reset] [--db PATH] [--output PATH]
"""
import argparse
import json
import logging
import os
import sys
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from quotes import store
from quotes.reporting import load_reporting
from quotes.rules import data_flags, find_duplicate, parse_rules, price_quote, route
from quotes.stock import fetch_stock

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DEFAULTS = {
    "STOCK_API_URL": "http://localhost:8080",
    "REPORTING_DIR": str(DATA / "reporting_db"),
    "DB_PATH": str(ROOT / "quotes.db"),
    "RULES_PATH": str(ROOT / "config/approval_rules.json"),
    "BUSINESS_NOW": "2026-10-12T09:30:00-05:00",
}
log = logging.getLogger(__name__)


def setting(name):
    return os.environ.get(name) or DEFAULTS[name]


def business_now():
    now = datetime.fromisoformat(setting("BUSINESS_NOW"))
    if now.tzinfo is None:
        raise ValueError("BUSINESS_NOW needs a UTC offset")
    return now


def writable_path(text):
    """A path we may write to: anything outside data/."""
    path = Path(text).resolve()
    # samefile, not a string comparison: macOS paths ignore case, so DATA/ is data/.
    if any(p.exists() and p.samefile(DATA) for p in (path, *path.parents)):
        raise argparse.ArgumentTypeError(f"refusing to write inside data/: {text}")
    return path


def _would_overwrite_database(output, db):
    if str(output).casefold() == str(db).casefold():
        return True
    if not output.is_file():
        return False
    with open(output, "rb") as f:
        return f.read(15) == b"SQLite format 3"


def _created(draft):
    return datetime.fromisoformat(draft["created_at"])


def _check_draft(draft, customers):
    for key in ("draft_id", "rfq_id", "customer_id", "created_at"):
        if not isinstance(draft[key], str) or not draft[key]:
            raise ValueError(f"{key} must be a non-empty string")
    if _created(draft).tzinfo is None:
        raise ValueError("created_at needs a UTC offset")
    if draft["customer_id"] not in customers:
        raise ValueError(f"customer {draft['customer_id']} is not in the reporting database")
    for line in draft["lines"]:
        if not isinstance(line["unit"], str):
            raise ValueError("unit must be a string")


def _round(value):
    return float(value.quantize(Decimal("0.01"), ROUND_HALF_UP))


def process(drafts, conn, rules, db, now, fetch):
    """Process new drafts and return (results in input order, number of failed drafts).

    `fetch` takes part numbers and returns (items, unavailable parts), like fetch_stock.
    """
    failures = 0

    def fail(draft, error):
        nonlocal failures
        failures += 1
        draft_id = draft.get("draft_id") if isinstance(draft, dict) else None
        draft_id = None if draft_id is None else str(draft_id)
        log.error("draft %s failed: %r", draft_id, error)
        store.save_failure(conn, draft, draft_id, repr(error), rules["version"])

    known = {draft_id: q["draft"] for draft_id, q in store.all_quotes(conn).items()}
    priced = []
    # Drafts are untrusted input: whatever is wrong with one must not stop the others.
    for draft in drafts:
        try:
            _check_draft(draft, db["customers"])
            if draft["draft_id"] in known:
                if known[draft["draft_id"]] != draft:
                    raise ValueError("draft_id already exists with different content")
                continue
            priced.append((draft, price_quote(draft, db["products"], db["contracts"], now.date())))
            known[draft["draft_id"]] = draft
        except Exception as error:
            fail(draft, error)

    items, unavailable = fetch({line["part_number"] for draft, _ in priced for line in draft["lines"]})

    earlier = [q["draft"] for q in store.all_quotes(conn).values()]
    for draft, quote in sorted(priced, key=lambda pair: _created(pair[0])):
        try:
            affected = any(line["part_number"] in unavailable for line in draft["lines"])
            flags = quote["flags"] + data_flags(
                draft["lines"], None if affected else items, db["exported_at"], now, rules)
            original = find_duplicate(draft, earlier, rules)
            if original:
                status, approver_id = "duplicate", None
            else:
                status, approver_id = route(quote["effective_discount_pct"], quote["net_total"],
                                            db["customers"][draft["customer_id"]]["region"],
                                            db["approvers"], now.date(), rules)
            result = {
                "draft_id": draft["draft_id"],
                "status": status,
                "net_total": _round(quote["net_total"]),
                "effective_discount_pct": _round(quote["effective_discount_pct"]),
                "approver_id": approver_id,
                "specialist_review_flags": flags,
                "duplicate_of": original,
            }
        except Exception as error:
            fail(draft, error)
            continue
        store.save_quote(conn, draft, result, "duplicate" if original else "pending_specialist", rules["version"])
        earlier.append(draft)

    saved = store.all_quotes(conn)
    ids = dict.fromkeys(str(d.get("draft_id")) for d in drafts if isinstance(d, dict))
    return [saved[i]["result"] for i in ids if i in saved], failures


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m quotes.process")
    parser.add_argument("--reset", action="store_true", help="delete the local database first, audit included (demos only)")
    parser.add_argument("--db", type=writable_path, default=setting("DB_PATH"))
    parser.add_argument("--output", type=writable_path, default=str(ROOT / "outputs/routing_results.json"))
    args = parser.parse_args(argv)
    if _would_overwrite_database(args.output, args.db):
        parser.error(f"--output would overwrite a database: {args.output}")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    rules = parse_rules(Path(setting("RULES_PATH")).read_text(encoding="utf-8"))
    db = load_reporting(setting("REPORTING_DIR"))
    drafts = json.loads((DATA / "draft_quotes.json").read_text(encoding="utf-8"))["drafts"]
    now = business_now()

    conn = store.connect(args.db, reset=args.reset)
    try:
        results, failures = process(drafts, conn, rules, db, now,
                                    lambda parts: fetch_stock(parts, setting("STOCK_API_URL")))
    finally:
        conn.close()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"{len(results)} quotes written to {args.output}, {failures} drafts failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
