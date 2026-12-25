"""Days are local and moments are stored in UTC. Outside UTC the two disagree for part of every day."""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from test_prioritisation import _ledger_with_history, _workspace

from arc_payables.domain import USDC_SCALE, local_day, utcnow

# POSIX names have the sign reversed: Etc/GMT+12 is twelve hours behind UTC.
FAR_WEST, FAR_EAST = "Etc/GMT+12", "Etc/GMT-14"


@pytest.fixture
def zone(monkeypatch):
    def use(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    "name,moment,day",
    [
        ("America/New_York", "2026-12-23T02:00:00+00:00", date(2026, 12, 22)),
        ("Asia/Tokyo", "2026-12-31T20:00:00+00:00", date(2027, 1, 1)),
        ("Asia/Tokyo", "2026-12-31T20:00:00Z", date(2027, 1, 1)),
        ("UTC", "2026-12-23T02:00:00+00:00", date(2026, 12, 23)),
        ("Asia/Tokyo", "2026-12-31 20:00:00.123456", date(2026, 12, 31)),
        ("Asia/Tokyo", "2026-12-31", date(2026, 12, 31)),
    ],
)
def test_a_moment_falls_on_the_local_day(zone, name, moment, day):
    zone(name)
    assert local_day(moment) == day


@pytest.mark.parametrize("value", [None, "", "v1", "2026-13-01", 5])
def test_what_is_not_a_date_has_no_day(value):
    assert local_day(value) is None


@pytest.mark.parametrize(
    "name,moment", [(FAR_WEST, "0001-01-01T00:00:00+00:00"), (FAR_EAST, "9999-12-31T23:00:00+00:00")]
)
def test_a_moment_at_the_edge_of_the_calendar_has_no_day(zone, name, moment):
    """An accounting system can send the first day there is for a date nobody set."""
    zone(name)
    assert local_day(moment) is None


@pytest.mark.parametrize("name", [FAR_WEST, "UTC", FAR_EAST])
def test_payments_settled_just_now_count_as_history_in_every_time_zone(zone, name, tmp_path):
    """At any hour, one of the two far zones is on another day than UTC."""
    zone(name)
    _, store, workflow, _ = _workspace(tmp_path, balance_units=5_000 * USDC_SCALE, reserve=Decimal("0"))
    _ledger_with_history(workflow, store)

    decided = workflow.evaluate("demo-invoice-legitimate")["decision"]

    failed = {check["code"] for check in decided["policy_checks"] if not check["passed"]}
    assert "amount_outlier" in failed, "250 USDC, after five payments of 10"


def test_a_payment_noticed_later_keeps_the_time_of_its_block(tmp_path, monkeypatch):
    """The app was off for a week, or could not reach the node. The books are dated by when the money moved."""
    _, store, workflow, _ = _workspace(tmp_path, balance_units=5_000 * USDC_SCALE, reserve=Decimal("0"))
    moved = utcnow() - timedelta(days=7)
    monkeypatch.setattr(workflow.payment_provider, "settled_at", lambda tx_hash: moved, raising=False)
    workflow.evaluate("demo-invoice-legitimate")
    workflow.submit_payment("demo-invoice-legitimate")

    assert store.get_payment("demo-invoice-legitimate")["settled_at"] == moved.isoformat()


def _raises(tx_hash):
    raise RuntimeError("the node is down")


@pytest.mark.parametrize(
    "read",
    [lambda tx_hash: None, _raises, lambda tx_hash: utcnow() + timedelta(days=2)],
    ids=["none", "error", "later"],
)
def test_a_payment_whose_block_time_is_no_use_is_dated_now(tmp_path, monkeypatch, read):
    _, store, workflow, _ = _workspace(tmp_path, balance_units=5_000 * USDC_SCALE, reserve=Decimal("0"))
    monkeypatch.setattr(workflow.payment_provider, "settled_at", read, raising=False)
    before = utcnow()
    workflow.evaluate("demo-invoice-legitimate")
    workflow.submit_payment("demo-invoice-legitimate")

    payment = store.get_payment("demo-invoice-legitimate")
    assert payment["state"] == "ERP_RECORDED"
    assert before <= datetime.fromisoformat(payment["settled_at"]) <= utcnow()


@pytest.mark.parametrize(
    "name,settled_at,booked",
    [
        ("Asia/Tokyo", "2026-10-31T20:00:00+00:00", date(2026, 11, 1)),
        ("America/New_York", "2026-11-01T02:00:00+00:00", date(2026, 10, 31)),
    ],
)
def test_a_payment_is_booked_on_the_local_day_it_settled(zone, name, settled_at, booked, tmp_path, monkeypatch):
    """The wrong day puts a payment made at the turn of a month into the wrong period."""
    zone(name)
    _, store, workflow, _ = _workspace(tmp_path, balance_units=5_000 * USDC_SCALE, reserve=Decimal("0"))
    settlements = []
    record = workflow.accounting.record_payment

    def recorded(invoice, settlement, *args, **kwargs):
        settlements.append(settlement)
        return record(invoice, settlement, *args, **kwargs)

    monkeypatch.setattr(workflow.accounting, "record_payment", recorded)
    get_payment = store.get_payment

    def settled_then(invoice_id):
        payment = get_payment(invoice_id)
        return payment and {**payment, "settled_at": settled_at if payment.get("settled_at") else None}

    monkeypatch.setattr(store, "get_payment", settled_then)
    workflow.evaluate("demo-invoice-legitimate")
    workflow.submit_payment("demo-invoice-legitimate")

    assert [settlement.settled_on for settlement in settlements] == [booked]
