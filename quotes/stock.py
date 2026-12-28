"""Stock API client. Read-only: it only sends GET."""
import logging
import random
import time
from datetime import datetime

import httpx

log = logging.getLogger(__name__)

CHUNK = 50  # API maximum per request
TIMEOUT_SECONDS = 2
ATTEMPTS = 4
MAX_WAIT_SECONDS = 30  # so a huge retry_after_seconds cannot hang the run


def fetch_stock(part_numbers, base_url, transport=None, sleep=time.sleep):
    """Return (items by part number, parts whose stock is unavailable). Never raises on API failures.

    A part in neither result was reported as not found by the API.
    """
    parts = sorted(set(part_numbers))
    items, unavailable = {}, set()
    with httpx.Client(base_url=base_url, timeout=TIMEOUT_SECONDS, transport=transport) as client:
        for i in range(0, len(parts), CHUNK):
            chunk = parts[i:i + CHUNK]
            found = _fetch_chunk(client, chunk, sleep)
            if found is None:
                unavailable.update(chunk)
            else:
                items.update(found)
    return items, unavailable


def _fetch_chunk(client, chunk, sleep):
    for attempt in range(1, ATTEMPTS + 1):
        retry_after = 0
        try:
            response = client.get("/v1/stock", params={"part_numbers": ",".join(chunk)})
        except httpx.TransportError as error:  # timeouts and connection errors
            problem = repr(error)
        else:
            if response.status_code == 200:
                return _parse(response, chunk)
            problem = f"HTTP {response.status_code}"
            if response.status_code < 500:
                log.error("stock API refused the request, not retrying: %s", problem)
                return None
            retry_after = _retry_after(response)
        log.warning("stock API attempt %d/%d failed: %s", attempt, ATTEMPTS, problem)
        if attempt < ATTEMPTS:
            backoff = 0.5 * 2 ** (attempt - 1) * random.uniform(1, 1.5)
            sleep(min(max(backoff, retry_after), MAX_WAIT_SECONDS))
    return None


def _retry_after(response):
    try:
        return max(0, float(response.json()["retry_after_seconds"]))
    except (ValueError, KeyError, TypeError):
        return 0


def _parse(response, chunk):
    """Items by part number, or None if the body cannot be trusted."""
    try:
        body = response.json()
        items = {item["part_number"]: item for item in body["items"]}
        for item in items.values():
            if datetime.fromisoformat(item["as_of"]).tzinfo is None:
                raise ValueError("as_of has no timezone")
            sum(item["warehouses"].values())
        if not set(chunk) <= set(items) | set(body["not_found"]):
            raise ValueError("some requested parts are missing from the response")
        return items
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        log.error("stock API sent an invalid response: %r", error)
        return None
