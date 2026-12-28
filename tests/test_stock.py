import httpx
import pytest

from quotes.stock import fetch_stock

ITEM = {"part_number": "P1", "warehouses": {"DAL": 5}, "as_of": "2026-10-12T08:00:00-05:00"}
OK = httpx.Response(200, json={"items": [ITEM], "not_found": ["P2"]})
DOWN = httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": 2})
UNAVAILABLE = ({}, {"P1", "P2"})


def fetch(*replies, parts=("P1", "P2")):
    """Run fetch_stock against scripted replies. Returns (result, requests, sleeps)."""
    replies, requests, sleeps = iter(replies), [], []

    def handler(request):
        requests.append(request)
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    result = fetch_stock(parts, "http://stock.test", httpx.MockTransport(handler), sleeps.append)
    return result, requests, sleeps


def test_503_then_success_honors_retry_after():
    result, requests, sleeps = fetch(DOWN, OK)
    assert result == ({"P1": ITEM}, set())  # P2 is not found, which is not an outage
    assert [r.method for r in requests] == ["GET", "GET"]
    assert requests[0].url.params["part_numbers"] == "P1,P2"
    assert sleeps == [2]


@pytest.mark.parametrize("failure", [DOWN, httpx.ReadTimeout("slow"), httpx.ConnectError("refused")])
def test_retries_exhausted(failure):
    result, requests, sleeps = fetch(*[failure] * 4)
    assert result == UNAVAILABLE
    assert (len(requests), len(sleeps)) == (4, 3)


def test_backoff_grows():
    _, _, sleeps = fetch(*[httpx.Response(500)] * 4)
    assert sleeps == sorted(sleeps) and sleeps[0] >= 0.5 and sleeps[2] >= 2


def test_4xx_is_not_retried_but_marks_stock_unavailable():
    result, requests, sleeps = fetch(httpx.Response(400, json={"error": "bad request"}))
    assert result == UNAVAILABLE
    assert (len(requests), sleeps) == (1, [])


@pytest.mark.parametrize("body", [{}, [], {"items": [], "not_found": []}])
def test_invalid_body_marks_stock_unavailable(body):
    assert fetch(httpx.Response(200, json=body))[0] == UNAVAILABLE


def test_parts_are_requested_in_chunks_of_50():
    parts = [f"P{i:03}" for i in range(51)]
    replies = [httpx.Response(200, json={"items": [], "not_found": parts[:50]}), httpx.Response(400)]
    result, requests, _ = fetch(*replies, parts=parts)
    assert len(requests) == 2
    assert result == ({}, {"P050"})
