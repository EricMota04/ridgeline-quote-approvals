"""Reads the nightly reporting export (CSV). Read-only."""
import csv
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path


def _rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _date(text):
    return date.fromisoformat(text) if text else None


def load_reporting(directory):
    directory = Path(directory)

    contracts = {}
    for row in _rows(directory / "contract_prices.csv"):
        contracts.setdefault((row["customer_id"], row["part_number"]), []).append({
            "contract_price": Decimal(row["contract_price"]),
            "valid_from": date.fromisoformat(row["valid_from"]),
            "valid_to": date.fromisoformat(row["valid_to"]),
        })

    metadata = json.loads((directory / "export_metadata.json").read_text(encoding="utf-8"))
    return {
        "products": {r["part_number"]: {**r, "list_price": Decimal(r["list_price"])}
                     for r in _rows(directory / "products.csv")},
        "customers": {r["customer_id"]: r for r in _rows(directory / "customers.csv")},
        "contracts": contracts,
        "approvers": {r["approver_id"]: {**r, "out_of_office_from": _date(r["out_of_office_from"]),
                                         "out_of_office_to": _date(r["out_of_office_to"])}
                      for r in _rows(directory / "approvers.csv")},
        "exported_at": datetime.fromisoformat(metadata["exported_at"]),
    }
