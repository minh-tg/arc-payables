"""Paging the invoice list: GET /invoices?limit=&cursor=."""

from __future__ import annotations

import base64
import dataclasses
import json
import uuid


def _add(runtime, count: int) -> list[str]:
    base = runtime["store"].get_invoice(runtime["legitimate_id"])
    ids = []
    for index in range(count):
        invoice = dataclasses.replace(base, id=f"page-{index:03d}", invoice_number=f"PAGE-{index:03d}")
        runtime["store"].create_invoice(invoice, str(uuid.uuid4()))
        ids.append(invoice.id)
    return ids


def _walk(client, limit: int) -> tuple[list[str], list[int]]:
    seen, totals, cursor = [], [], None
    while True:
        url = f"/invoices?limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        response = client.get(url)
        assert response.status_code == 200
        seen += [row["invoice"]["id"] for row in response.json()]
        totals.append(int(response.headers["X-Total-Count"]))
        cursor = response.headers.get("X-Next-Cursor")
        if cursor is None:
            assert "Link" not in response.headers
            return seen, totals
        assert response.headers["Link"] == f'</invoices?limit={limit}&cursor={cursor}>; rel="next"'


def test_pages_cover_every_invoice_once_newest_created_first(runtime):
    added = _add(runtime, 23)
    client = runtime["client"]
    everything = {row["invoice"]["id"] for row in client.get("/invoices").json()}
    assert len(everything) == 25

    seen, totals = _walk(client, 7)
    assert len(seen) == len(set(seen)) == 25 and set(seen) == everything
    assert seen[:23] == list(reversed(added))
    assert totals == [25] * 4


def test_an_invoice_that_changes_while_paging_is_not_skipped(runtime):
    """Evaluating an invoice moves its updated_at; the walk must still reach it exactly once."""
    added = _add(runtime, 12)
    client = runtime["client"]
    first = client.get("/invoices?limit=5")
    later = added[0]  # created first, so it sits on a later page
    assert later not in [row["invoice"]["id"] for row in first.json()]
    assert client.post(f"/invoices/{later}/evaluate").status_code == 200

    seen = [row["invoice"]["id"] for row in first.json()]
    cursor = first.headers.get("X-Next-Cursor")
    while cursor:
        page = client.get(f"/invoices?limit=5&cursor={cursor}")
        seen += [row["invoice"]["id"] for row in page.json()]
        cursor = page.headers.get("X-Next-Cursor")
    assert seen.count(later) == 1 and len(seen) == 14


def test_without_limit_the_list_is_whole_and_carries_no_paging_headers(runtime):
    response = runtime["client"].get("/invoices")
    assert len(response.json()) == 2
    assert "X-Next-Cursor" not in response.headers and "X-Total-Count" not in response.headers


def test_a_cursor_without_a_limit_pages_by_fifty(runtime):
    _add(runtime, 60)
    client = runtime["client"]
    first = client.get("/invoices?limit=1")
    page = client.get(f"/invoices?cursor={first.headers['X-Next-Cursor']}")
    assert len(page.json()) == 50


def test_a_forged_or_broken_cursor_is_refused(runtime):
    client = runtime["client"]
    # Not base64, an object, a string position, a zero position and a two-part key.
    for cursor in ("not-base64!!", "eyJhIjogMX0", "WyJvbmx5LW9uZSJd", "WzBd", "WzEsIDJd"):
        response = client.get(f"/invoices?limit=5&cursor={cursor}")
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "invalid_cursor"


def test_a_limit_outside_the_range_is_refused(runtime):
    client = runtime["client"]
    assert client.get("/invoices?limit=0").status_code == 422
    assert client.get("/invoices?limit=501").status_code == 422


def test_the_plan_names_invoices_nobody_has_evaluated(runtime):
    client = runtime["client"]
    legitimate = runtime["legitimate_id"]
    assert legitimate in client.get("/plan").json()["unevaluated"]
    client.post(f"/invoices/{legitimate}/evaluate")
    assert legitimate not in client.get("/plan").json()["unevaluated"]


def test_a_crafted_cursor_is_refused_not_a_crash(runtime):
    """A position past SQLite's integers, and JSON nested deep enough to exhaust the parser."""
    for payload in (json.dumps([10**20]), "[" * 20_000):
        cursor = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
        response = runtime["client"].get(f"/invoices?limit=5&cursor={cursor}")
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "invalid_cursor"


def test_a_failed_evaluation_still_counts_as_unevaluated(runtime, monkeypatch):
    """A read that fails leaves no decision, so the plan's ranking of it is still only a preview."""
    client = runtime["client"]
    legitimate = runtime["legitimate_id"]

    def unreachable(invoice):
        raise RuntimeError("accounting is down")

    monkeypatch.setattr(runtime["accounting"], "get_invoice_evidence", unreachable)
    assert client.post(f"/invoices/{legitimate}/evaluate").status_code >= 500
    monkeypatch.undo()
    detail = client.get(f"/invoices/{legitimate}").json()
    assert detail["decision"] is None and detail["state"] != "RECEIVED"
    assert legitimate in client.get("/plan").json()["unevaluated"]
