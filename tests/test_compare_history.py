"""The comparison covers everything the contract ever paid, in small steps, and says how far it got."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from test_reconciliation import (
    GUARD,
    StubRpc,
    _expire_permit,
    _forget_transaction,
    _kinds,
    _log,
    _settings,
    _settle,
    _workflow,
)

from arc_payables import reconcile as module
from arc_payables import worker
from arc_payables.alerting import evaluate_alerts
from arc_payables.attention import build_attention
from arc_payables.domain import ARC_TESTNET_CHAIN_ID
from arc_payables.metrics import collect, render
from arc_payables.reconcile import (
    NOT_SETTLED_PROVEN,
    RANGE_TRUNCATED,
    SETTLED_NOT_RECORDED,
    read_history,
    reconcile,
    unknown_payments,
)

#: Arc makes about two blocks a second.
DAY = 2 * 60 * 60 * 24
LATEST = 79_000_000
CREATED = LATEST - 30 * DAY


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(module, "LOG_RETRY_WAITS", (0, 0))


@pytest.fixture
def paid(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    return workflow, store, _settle(workflow, invoice_id), _settings(tmp_path)


def _unknown(payment, block, number=1):
    """A payment that exists only on the blockchain."""
    return _log(payment, payment_id="0x" + f"{number:064x}", tx_hash="0x" + f"{number:064x}", block=block)


def _progress(store):
    return store.contract_history(ARC_TESTNET_CHAIN_ID, GUARD)


def _asked(rpc):
    return [(int(p[0]["fromBlock"], 16), int(p[0]["toBlock"], 16)) for m, p in rpc.calls if m == "eth_getLogs"]


def test_a_payment_from_three_days_ago_that_nobody_recorded_is_found(paid):
    """The audit's case. The comparison used to stop 28 hours back."""
    _, store, payment, settings = paid
    rpc = StubRpc(
        latest=LATEST, created=CREATED, logs=[_log(payment, block=LATEST - 50), _unknown(payment, LATEST - 3 * DAY)]
    )
    while not (_progress(store) or {}).get("caught_up"):
        read_history(store, settings, rpc=rpc)
    report = reconcile(store, settings, rpc=rpc)
    assert _kinds(report) == {SETTLED_NOT_RECORDED}
    assert (report.observations, report.coverage["complete_from_block"]) == (2, 0)


def test_it_starts_where_the_contract_was_created_and_never_reads_a_block_twice(paid):
    _, store, _, settings = paid
    rpc = StubRpc(latest=LATEST, created=CREATED)
    while not (_progress(store) or {}).get("caught_up"):
        read_history(store, settings, rpc=rpc)
    ranges = _asked(rpc)
    assert ranges[0][0] == CREATED
    assert all(after[0] == before[1] + 1 for before, after in zip(ranges, ranges[1:], strict=False))
    assert ranges[-1][1] == LATEST - module.UNSAVED_TAIL_BLOCKS
    assert sum(1 for method, _ in rpc.calls if method == "eth_getCode") < 30

    rpc.latest += 200
    rpc.calls.clear()
    read_history(store, settings, rpc=rpc)
    assert _asked(rpc) == [(ranges[-1][1] + 1, rpc.latest - module.UNSAVED_TAIL_BLOCKS)]


def test_one_run_reads_a_limited_part_and_says_so(paid):
    _, store, payment, settings = paid
    rpc = StubRpc(latest=LATEST, created=CREATED, logs=[_log(payment, block=LATEST - 50)])
    report = reconcile(store, settings, rpc=rpc)
    assert sum(last - first + 1 for first, last in _asked(rpc)) <= 2 * module.MAX_SCAN_BLOCKS
    assert RANGE_TRUNCATED in _kinds(report)
    assert report.coverage["complete_from_block"] != 0
    assert report.coverage["compared_through"] == _progress(store)["through_time"] is not None
    assert not _progress(store)["caught_up"]


def test_a_node_that_fails_halfway_keeps_what_was_read(paid):
    _, store, _, settings = paid

    class Failing(StubRpc):
        def call(self, method, params):
            if method == "eth_getLogs" and int(params[0]["fromBlock"], 16) >= CREATED + 30_000:
                raise RuntimeError("internal error")
            return super().call(method, params)

    rpc = Failing(latest=LATEST, created=CREATED)
    assert not read_history(store, settings, rpc=rpc)["caught_up"]  # Some of it was read, so this is no fault.
    assert _progress(store)["through_block"] == CREATED + 30_000 - 1
    with pytest.raises(RuntimeError):
        read_history(store, settings, rpc=rpc)
    rpc = StubRpc(latest=LATEST, created=CREATED)
    read_history(store, settings, rpc=rpc)
    assert _asked(rpc)[0][0] == CREATED + 30_000


def test_one_refused_query_is_asked_again(paid):
    _, store, payment, settings = paid
    refused = []

    class Once(StubRpc):
        def call(self, method, params):
            if method == "eth_getLogs" and not refused:
                refused.append(params)
                raise RuntimeError("internal error")
            return super().call(method, params)

    assert reconcile(store, settings, rpc=Once(logs=[_log(payment)])).ok
    assert refused


def test_the_newest_blocks_are_compared_but_read_again_next_time(paid):
    """A machine behind the others answers "nothing" for blocks it does not have. That must not be saved."""
    _, store, payment, settings = paid
    late = _unknown(payment, LATEST - 5)
    rpc = StubRpc(latest=LATEST, created=LATEST - 5000, logs=[_log(payment, block=LATEST - 4000)])
    assert reconcile(store, settings, rpc=rpc).ok
    rpc.logs.append(late)
    rpc.latest += 300
    assert SETTLED_NOT_RECORDED in _kinds(reconcile(store, settings, rpc=rpc))
    assert len(store.contract_logs(ARC_TESTNET_CHAIN_ID, GUARD)) == 2


def test_a_node_without_old_state_means_starting_at_block_zero(paid):
    _, store, _, settings = paid

    class Pruned(StubRpc):
        def call(self, method, params):
            if method == "eth_getCode" and int(params[1], 16) < self.latest - 1000:
                raise RuntimeError("missing trie node")
            return super().call(method, params)

    read_history(store, settings, rpc=Pruned(latest=50_000, created=40_000))
    assert _progress(store)["from_block"] == 0


def test_a_contract_that_is_a_minute_old_has_nothing_left_to_read(paid):
    _, store, payment, settings = paid
    rpc = StubRpc(latest=LATEST, created=LATEST - 50, logs=[_log(payment, block=LATEST - 10)])
    assert read_history(store, settings, rpc=rpc)["caught_up"]
    assert reconcile(store, settings, rpc=rpc).ok


def test_a_node_that_answers_nothing_for_dropped_state_means_starting_at_block_zero(paid):
    """Taken at its word, everything the contract paid before that would be skipped for good."""
    _, store, _, settings = paid

    class Forgetful(StubRpc):
        def call(self, method, params):
            if method == "eth_getCode" and int(params[1], 16) < self.latest - 1000:
                return "0x"
            return super().call(method, params)

    read_history(store, settings, rpc=Forgetful(latest=50_000, created=10_000))
    assert _progress(store)["from_block"] == 0


def test_no_contract_at_the_address_is_an_error_and_saves_nothing(paid):
    _, store, _, settings = paid
    with pytest.raises(module.ReconciliationUnavailable, match="no contract"):
        read_history(store, settings, rpc=StubRpc(latest=100, created=200))
    assert _progress(store) is None


def test_absence_is_proven_once_the_whole_history_was_read(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)
    _forget_transaction(store, invoice_id)
    _expire_permit(store, invoice_id)
    settings, rpc = _settings(tmp_path), StubRpc(latest=LATEST, created=CREATED)
    assert NOT_SETTLED_PROVEN not in _kinds(reconcile(store, settings, rpc=rpc))
    while not _progress(store)["caught_up"]:
        read_history(store, settings, rpc=rpc)
    assert NOT_SETTLED_PROVEN in _kinds(reconcile(store, settings, rpc=rpc))


def test_an_old_end_block_proves_nothing_about_later_ones(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)
    _forget_transaction(store, invoice_id)
    _expire_permit(store, invoice_id)
    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(latest=100), from_block=0, to_block=50)
    assert NOT_SETTLED_PROVEN not in _kinds(report)


def test_the_worker_reads_on_and_someone_is_told_about_an_unknown_payment(paid, monkeypatch):
    workflow, store, payment, settings = paid
    rpc = StubRpc(
        latest=LATEST,
        created=LATEST - 40_000,
        logs=[_log(payment, block=LATEST - 500), _unknown(payment, LATEST - 700)],
    )
    monkeypatch.setattr(module, "RpcClient", lambda *args, **kwargs: rpc)
    workflow.settings = settings
    report = worker.run_pass(workflow, rescreen=False)
    step = report.steps[-1]
    assert (step.name, step.ok, step.detail["unknown_payments"], step.detail["caught_up"]) == ("compare", True, 1, True)
    assert "unknown_payments" in {alert["code"] for alert in report.alerts}
    snapshot = collect(workflow)
    assert "arc_payables_unknown_payments 1" in render(snapshot)
    item = next(entry for entry in build_attention(workflow)["items"] if entry["code"] == "unknown_payments")
    assert (item["severity"], item["count"]) == ("critical", 1)

    for entry in snapshot["unknown_payments"]:
        entry["new"] = False
    alerts = evaluate_alerts(outcome="ok", consecutive_failures=0, snapshot=snapshot, settings=settings)
    assert "unknown_payments" not in {alert.code for alert in alerts}


def test_the_low_balance_alert_does_not_depend_on_what_the_node_still_allows(paid, monkeypatch):
    workflow, _, _, settings = paid
    workflow.settings = settings.model_copy(update={"min_reserve_usdc": Decimal(10**9)})
    rpc = StubRpc(latest=LATEST, created=CREATED)
    monkeypatch.setattr(module, "RpcClient", lambda *args, **kwargs: rpc)

    def balance():
        if _asked(rpc):
            raise RuntimeError("429")
        return original()

    original = workflow.payment_provider.get_balance
    monkeypatch.setattr(workflow.payment_provider, "get_balance", balance)
    report = worker.run_pass(workflow, rescreen=False)
    assert len(_asked(rpc)) == 5
    assert "reserve_breached" in {alert["code"] for alert in report.alerts}


def test_a_node_that_does_not_answer_is_a_problem_of_that_step_only(paid, monkeypatch):
    workflow, _, _, settings = paid
    monkeypatch.setattr(module, "RpcClient", lambda *args, **kwargs: StubRpc(fail_on={"eth_getLogs"}, latest=5000))
    workflow.settings = settings
    report = worker.run_pass(workflow, rescreen=False)
    assert (report.outcome, report.steps[-1].name, report.steps[-1].ok) == ("degraded", "compare", False)


def test_a_payment_of_an_earlier_attempt_is_not_unknown(paid):
    _, store, payment, settings = paid
    read_history(store, settings, rpc=StubRpc(latest=5000, logs=[_log(payment)]))
    assert unknown_payments(store, settings) == []
    with store._connect() as connection:
        connection.execute(
            "INSERT INTO payment_attempts SELECT payment_id, invoice_id, record_json, state, updated_at FROM payments"
        )
        connection.execute("DELETE FROM payments")
    assert unknown_payments(store, settings) == []


@pytest.mark.parametrize("provider_id", [None, "circle-transaction"])
def test_a_payment_that_can_still_arrive_is_never_called_not_paid(tmp_path, provider_id):
    """Saying so would have someone pay again, and then both arrive."""
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)
    _forget_transaction(store, invoice_id)
    store.update_payment(invoice_id, {"provider_transaction_id": provider_id}, "SUBMITTED", "TEST_SUBMITTED")
    settings, rpc = _settings(tmp_path), StubRpc(latest=5000)
    expected = module.PROVIDER_RESOLUTION_REQUIRED if provider_id else module.UNRESOLVED_UNCERTAINTY
    assert _kinds(reconcile(store, settings, rpc=rpc)) == {expected}

    _expire_permit(store, invoice_id)
    rpc.fail_on = {"eth_getBlockByNumber"}  # Without the time of the newest block nothing is proven either.
    assert _kinds(reconcile(store, settings, rpc=rpc)) == {expected}
    rpc.fail_on = set()
    assert _kinds(reconcile(store, settings, rpc=rpc)) == {NOT_SETTLED_PROVEN}


def test_a_permit_that_expired_in_the_newest_blocks_proves_nothing_yet(tmp_path):
    """The machine that answers can lack these blocks, with the payment in one of them."""
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    _forget_transaction(store, invoice_id)
    settings, rpc = _settings(tmp_path), StubRpc(latest=5000)
    seconds_at = lambda block: int(rpc.call("eth_getBlockByNumber", [hex(block), False])["timestamp"], 16)  # noqa: E731
    for block, proven in ((4950, False), (4800, True)):
        permit = {**payment["permit"], "expiry": seconds_at(block)}
        store.update_payment(invoice_id, {"permit": permit}, "SUBMITTED", "TEST_EXPIRY")
        assert (NOT_SETTLED_PROVEN in _kinds(reconcile(store, settings, rpc=rpc))) is proven


@pytest.mark.parametrize("error", [httpx.ReadTimeout("no answer"), RuntimeError("RPC eth_getCode: internal error")])
def test_a_lost_request_while_looking_for_the_first_block_is_tried_again_next_time(paid, error):
    _, store, _, settings = paid

    class Lost(StubRpc):
        def call(self, method, params):
            if method == "eth_getCode" and int(params[1], 16) < self.latest:
                raise error
            return super().call(method, params)

    with pytest.raises(type(error)):
        read_history(store, settings, rpc=Lost(latest=LATEST, created=CREATED))
    assert _progress(store) is None
    read_history(store, settings, rpc=StubRpc(latest=LATEST, created=CREATED))
    assert _progress(store)["from_block"] == CREATED


def test_a_missing_date_does_not_undo_the_progress(paid):
    _, store, _, settings = paid
    history = read_history(store, settings, rpc=StubRpc(latest=5000, fail_on={"eth_getBlockByNumber"}))
    assert (history["caught_up"], history["through_time"]) == (1, None)


def test_what_was_saved_is_compared_when_the_node_stops_answering(paid, monkeypatch):
    _, store, payment, settings = paid
    first = StubRpc(
        latest=LATEST, created=LATEST - 5000, logs=[_log(payment, block=LATEST - 900), _unknown(payment, LATEST - 800)]
    )
    read_history(store, settings, rpc=first)
    clients = [StubRpc(latest=LATEST + 5 * DAY, fail_on={"eth_getLogs"}), StubRpc(latest=LATEST, created=LATEST - 5000)]
    monkeypatch.setattr(module, "RpcClient", lambda *args, **kwargs: clients.pop(0))
    report = reconcile(store, settings)
    assert _kinds(report) == {SETTLED_NOT_RECORDED, RANGE_TRUNCATED}
    assert len(report.findings) == 2 and report.coverage["newest_read"] is False
    assert report.observations == 2 and report.coverage["complete_from_block"] != 0
    assert clients == [], "reading and comparing each get a client with its own patience"


def test_only_payments_of_the_contract_in_use_are_counted(paid):
    _, store, payment, settings = paid
    read_history(store, settings, rpc=StubRpc(latest=5000, logs=[_unknown(payment, 100)]))
    assert len(unknown_payments(store, settings)) == 1
    assert unknown_payments(store, _settings_with(settings, "0x" + "ee" * 20)) == []


def _settings_with(settings, guard):
    return settings.model_copy(update={"local_payment_guard_address": guard})


def test_the_command_waits_for_a_node_that_refuses_and_goes_on(paid, monkeypatch, capsys):
    _, store, payment, settings = paid
    refusals = iter([True] * 5)

    class Busy(StubRpc):
        def call(self, method, params):
            if method == "eth_getLogs" and next(refusals, False):
                raise RuntimeError("429")
            return super().call(method, params)

    rpc = Busy(latest=LATEST, created=CREATED, logs=[_log(payment, block=LATEST - 50)])
    monkeypatch.setattr(module, "RpcClient", lambda *args, **kwargs: rpc)
    monkeypatch.setattr(module, "CATCH_UP_WAITS", (0, 0))
    module._catch_up(store, settings)
    assert _progress(store)["caught_up"]

    rpc.fail_on, rpc.latest = {"eth_blockNumber"}, LATEST + 1000
    module._catch_up(store, settings)
    assert "could not be read to the end" in capsys.readouterr().err


def test_the_command_reads_to_the_end_in_one_go(paid, monkeypatch, capsys):
    _, store, payment, settings = paid
    rpc = StubRpc(latest=LATEST, created=CREATED, logs=[_log(payment, block=LATEST - 50)])
    monkeypatch.setattr(module, "RpcClient", lambda *args, **kwargs: rpc)
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    assert module.main([]) == 0
    assert _progress(store)["caught_up"]
    assert "reading on" in capsys.readouterr().err
