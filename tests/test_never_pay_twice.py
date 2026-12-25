"""One bill is paid once, and a paid bill is never called unpaid, whatever gets lost on the way.

Both ways of paying run against the real contract on a local chain. No Circle, no Arc, no real funds.
"""

from __future__ import annotations

import contextlib
import shutil
import time
from dataclasses import replace

import httpx
import pytest
import test_circle_executor
import test_local_payment
from test_circle_executor import SUPPLIER

from arc_payables import service
from arc_payables.domain import USDC_SCALE, PaymentPermit, PaymentStatus, PaymentSubmission, WorkflowState
from arc_payables.fake_circle import DEFAULT_POLICY_KEY, SINGLE_EPOCH_LENGTH, AnvilChain, FakeCircleApi
from arc_payables.security import EIP712PermitSigner
from arc_payables.service import WorkflowError

pytestmark = pytest.mark.skipif(not shutil.which("anvil"), reason="anvil (Foundry) is required")

BILL = 250 * USDC_SCALE
PAID = WorkflowState.ERP_RECORDED.value
OPEN = WorkflowState.NEEDS_RECONCILIATION.value
FAILED = WorkflowState.FAILED.value


class Case:
    def __init__(self, name, chain, workflow, invoice_id):
        self.name, self.chain, self.workflow, self.invoice_id = name, chain, workflow, invoice_id
        self.provider, self.store = workflow.payment_provider, workflow.store
        self.before = chain.erc20_balance(SUPPLIER)
        self.sent = 0
        client = self.provider.api if name == "circle" else self.provider._client
        attribute = "request" if name == "circle" else "post"
        real = getattr(client, attribute)
        #: Called with (what, send) for each request: "send", "status" or "prepare". It may answer itself.
        self.on_request = lambda what, send: send()

        def request(*args, **kwargs):
            method = str((kwargs.get("json") or {}).get("method"))
            if args[1:] and str(args[1]).endswith("/contractExecution") or method == "eth_sendRawTransaction":
                what = "send"
            elif "/transactions/" in str(args[1:]) or method == "eth_getTransactionReceipt":
                what = "status"
            else:
                what = "prepare"

            def send():
                self.sent += what == "send"
                return real(*args, **kwargs)

            return self.on_request(what, send)

        setattr(client, attribute, request)

    def paid(self) -> float:
        return (self.chain.erc20_balance(SUPPLIER) - self.before) / BILL

    def pay(self) -> str:
        return self.workflow.submit_payment(self.invoice_id)["state"]

    def look(self) -> str:
        return self.workflow.reconcile_payment(self.invoice_id)["state"]

    def later(self, monkeypatch, seconds, *, chain_too=True):
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + seconds)
        if chain_too:
            self.chain.rpc("evm_increaseTime", [seconds])
            self.chain.rpc("evm_mine", [])


@pytest.fixture
def chain():
    with AnvilChain() as running:
        running.deploy_suite(EIP712PermitSigner(DEFAULT_POLICY_KEY).address, epoch_length=SINGLE_EPOCH_LENGTH)
        running.fund_native(running.wallet.address, 10**18)
        running.fund_payments(5_000 * USDC_SCALE)
        yield running


@contextlib.contextmanager
def _case(name, tmp_path, chain):
    if name == "local":
        _, _, provider, workflow, invoice_id = test_local_payment._workflow(
            tmp_path, chain, local_payment_receipt_timeout_seconds=5
        )
        workflow.evaluate(invoice_id)
        yield Case(name, chain, workflow, invoice_id)
        provider.close()
        return
    with FakeCircleApi(chain) as api:
        _, _, _, workflow, invoice_id, _ = test_circle_executor._workflow(
            tmp_path, chain, api, circle_confirmation_timeout_seconds=5
        )
        workflow.evaluate(invoice_id)
        yield Case(name, chain, workflow, invoice_id)


@pytest.fixture(params=["circle", "local"])
def case(request, tmp_path, chain):
    with _case(request.param, tmp_path, chain) as made:
        yield made


@pytest.fixture
def local(tmp_path, chain):
    with _case("local", tmp_path, chain) as made:
        yield made


@pytest.mark.parametrize("problem", ["timeout", 429, 502])
def test_a_status_that_cannot_be_read_once_does_not_fail_a_paid_bill(case, problem):
    failed = []

    def once(what, send):
        if what == "status" and not failed:
            failed.append(what)
            if problem == "timeout":
                raise httpx.ReadTimeout("lost")
            return httpx.Response(problem, json={})
        return send()

    case.on_request = once
    assert case.pay() == PAID
    assert failed and (case.paid(), case.sent) == (1, 1)


@pytest.mark.parametrize("problem", ["timeout", 429, 502])
def test_a_status_that_stays_unreadable_keeps_the_payment_open_until_it_is_known(case, monkeypatch, problem):
    monkeypatch.setattr(case.provider, "receipt_timeout", 0.2, raising=False)
    monkeypatch.setattr(case.provider.settings, "circle_confirmation_timeout_seconds", 0.2)

    def unreadable(what, send):
        if what != "status":
            return send()
        if problem == "timeout":
            raise httpx.ReadTimeout("lost")
        return httpx.Response(problem, json={})

    case.on_request = unreadable
    # With a local key the contract's own log can still name the transaction that paid.
    assert case.pay() == (PAID if case.name == "local" else WorkflowState.SUBMITTED.value)
    assert case.look() != FAILED
    assert case.store.get_payment(case.invoice_id)["fee_units"] is None, "an unknown fee is not a fee of zero"
    case.on_request = lambda what, send: send()
    assert case.look() == PAID
    assert (case.paid(), case.sent) == (1, 1)


@pytest.mark.parametrize("problem", ["timeout", 429, 502])
def test_an_error_in_answer_to_the_sending_proves_nothing(case, problem):
    def lost(what, send):
        answer = send()
        if what != "send":
            return answer
        if problem == "timeout":
            raise httpx.ReadTimeout("lost")
        return httpx.Response(problem, json={})

    case.on_request = lost
    # Circle's 429 is a refusal, and it is asked for the payment before it is believed. So it is found right away.
    assert case.pay() == (PAID if (case.name, problem) == ("circle", 429) else OPEN)
    case.on_request = lambda what, send: send()
    assert case.look() == PAID
    assert (case.paid(), case.sent) == (1, 1)


def test_the_first_of_two_transactions_is_found_when_the_second_one_reverts(local, monkeypatch):
    """The answer to the first sending got lost, so the same permit went out twice. Then a person paid again."""
    local.chain.rpc("evm_setAutomine", [False])

    def lost(what, send):
        answer = send()
        if what == "send" and local.sent == 1:
            raise httpx.ReadTimeout("lost")
        if what == "status":
            local.chain.rpc("evm_mine", [])
        return answer

    local.on_request = lost
    assert local.pay() == OPEN
    assert local.pay() == PAID
    assert (local.paid(), local.sent) == (1, 2)
    local.chain.rpc("evm_setAutomine", [True])
    local.later(monkeypatch, 1_000)
    assert local.pay() == PAID
    assert local.paid() == 1


def test_a_reverted_transaction_is_not_proof_that_the_bill_is_unpaid(local, monkeypatch):
    """What releases before this one could leave behind: failed, with the hash of the second, reverted transaction."""
    assert local.pay() == PAID
    stored = local.store.get_payment(local.invoice_id)
    from arc_payables.evm import encode_permit_call

    call = encode_permit_call(PaymentPermit(**stored["permit"]), stored["signature"])
    second = local.chain.send(to=local.chain.guard_address, data=call)
    assert local.chain.wait_receipt(second)["status"] == "0x0"
    local.store.update_payment(
        local.invoice_id, {"provider_transaction_id": second, "confirmation_status": "FAILED"}, FAILED, "TEST"
    )
    local.later(monkeypatch, 1_000)
    assert local.pay() == PAID
    assert local.store.get_payment(local.invoice_id)["transaction_hash"] == stored["transaction_hash"]
    assert local.paid() == 1


def test_a_payment_the_contract_refused_still_books_its_fee(local):
    """Someone pauses the contract while the transaction is on its way. No money moves, but the wallet paid for gas."""

    def paused_on_the_way(what, send):
        if what == "send":
            local.chain.set_guard_paused(True)
        return send()

    local.on_request = paused_on_the_way
    assert local.pay() == FAILED
    assert local.paid() == 0

    failed = local.store.get_payment(local.invoice_id)
    receipt = local.chain.rpc("eth_getTransactionReceipt", [failed["transaction_hash"]])
    assert receipt["status"] == "0x0"
    fee = -(-int(receipt["gasUsed"], 16) * int(receipt["effectiveGasPrice"], 16) // 10**12)
    booked = local.workflow.accounting.fee_entries
    assert {tx: entry["fee_units"] for tx, entry in booked.items()} == {failed["transaction_hash"]: fee}
    assert fee > 1
    assert local.workflow.accounting.entries == {}


def test_a_second_click_does_not_send_what_is_being_sent(case):
    clicked = []

    def click(what, send):
        if what == "send" and not clicked:
            clicked.append(None)
            clicked[0] = case.pay()
        return send()

    case.on_request = click
    assert case.pay() == PAID
    assert clicked == [WorkflowState.SUBMITTED.value]
    assert (case.paid(), case.sent) == (1, 1)


@pytest.mark.parametrize("ending", ["its own answer", "an error"])
def test_a_slow_request_cannot_take_back_what_a_faster_one_finished(case, monkeypatch, ending):
    monkeypatch.setattr(service, "SENDING_SECONDS", 0)  # So the second click does send.
    clicked = []

    def click(what, send):
        if what == "send" and not clicked:
            clicked.append(None)
            clicked[0] = case.pay()
            if ending == "an error":
                raise httpx.ReadTimeout("lost")
        return send()

    case.on_request = click
    assert case.pay() == PAID
    assert clicked == [PAID]
    record = case.store.get_payment(case.invoice_id)
    assert (record["state"], record["confirmation_status"], record["erp_status"]) == (PAID, "CONFIRMED", "RECORDED")
    assert record["transaction_hash"] and case.paid() == 1


def test_a_server_clock_that_runs_ahead_does_not_close_a_permit_that_still_works(case, monkeypatch):
    def never_arrives(what, send):
        if what == "send":
            raise httpx.ReadTimeout("lost")
        return send()

    case.on_request = never_arrives
    assert case.pay() == OPEN
    case.later(monkeypatch, 1_000, chain_too=False)
    assert case.look() == OPEN
    case.store.update_payment(case.invoice_id, {"confirmation_status": "FAILED"}, FAILED, "TEST")
    with pytest.raises(WorkflowError, match="check the clock") as refused:
        case.pay()
    assert refused.value.code == "failed_permit_still_valid"
    # Once the blockchain has passed the expiry too, a new payment is safe.
    case.chain.rpc("evm_increaseTime", [1_000])
    case.chain.rpc("evm_mine", [])
    case.on_request = lambda what, send: send()
    case.workflow.evaluate(case.invoice_id)
    assert case.pay() == PAID
    assert case.paid() == 1


def test_a_stop_pressed_during_the_last_preparations_still_holds_the_payment(case):
    # What each of them asks for last: Circle its encryption key, a local key the gas price.
    name = "_fresh_entity_secret_ciphertext" if case.name == "circle" else "_fee_fields"
    real = getattr(case.provider, name)

    def prepare():
        case.workflow.stop_payments({"kind": "test"})
        return real()

    setattr(case.provider, name, prepare)
    assert case.pay() == OPEN
    assert (case.paid(), case.sent) == (0, 0)


def test_an_old_payment_is_found_in_the_blocks_before_its_expiry(local, monkeypatch):
    assert local.pay() == PAID
    stored = local.store.get_payment(local.invoice_id)
    permit = PaymentPermit(**stored["permit"])
    local.provider.lookback = 20
    local.chain.rpc("anvil_mine", [hex(15_000), "0x1"])
    monkeypatch.setattr("arc_payables.local_payment.LOG_CHUNK_BLOCKS", 7)
    # One block per second, so the newest 20 blocks are hours after the payment.
    assert local.provider._search_payment(permit, int(local.chain.rpc("eth_blockNumber", []), 16)) is None
    local.provider.lookback = 400
    assert local.provider._find_payment_transaction(permit) == stored["transaction_hash"]
    assert local.provider._find_payment_transaction(replace(permit, payment_id="0x" + "ef" * 32)) is None


def test_a_refusal_to_send_again_waits_for_the_first_transaction(local, monkeypatch):
    local.chain.rpc("evm_setAutomine", [False])

    def lost(what, send):
        answer = send()
        if what == "send":
            raise httpx.ReadTimeout("lost")
        return answer

    local.on_request = lost
    assert local.pay() == OPEN
    monkeypatch.setattr(local.provider, "guard_precondition_failure", lambda _permit: "GUARD_PAUSED")
    assert local.look() == OPEN
    assert local.store.get_payment(local.invoice_id)["failure_code"] == "GUARD_PAUSED"
    local.chain.rpc("evm_mine", [])
    assert local.look() == PAID
    assert (local.paid(), local.sent) == (1, 1)


def test_the_blockchains_clock_gets_a_margin_too(case, monkeypatch):
    """The next question can go to a node that is a few blocks behind the one that named the time."""

    def never_arrives(what, send):
        if what == "send":
            raise httpx.ReadTimeout("lost")
        return send()

    case.on_request = never_arrives
    assert case.pay() == OPEN
    expiry = case.store.get_payment(case.invoice_id)["permit"]["expiry"]
    margin = case.workflow.settings.permit_expiry_margin_seconds
    case.later(monkeypatch, 1_000)
    monkeypatch.setattr(case.provider, "chain_time", lambda: expiry + margin - 1)
    assert case.look() == OPEN
    monkeypatch.setattr(case.provider, "chain_time", lambda: expiry + margin)
    assert case.look() == FAILED
    assert case.paid() == 0


def test_the_known_transaction_stays_on_record_when_the_log_does_not_name_it(local, monkeypatch):
    monkeypatch.setattr(local.provider, "receipt_timeout", 0.2)
    monkeypatch.setattr(local.provider, "_search_payment", lambda *_: None)
    local.on_request = lambda what, send: httpx.Response(502) if what == "status" else send()
    assert local.pay() == OPEN
    assert local.look() == OPEN
    assert local.store.get_payment(local.invoice_id)["provider_transaction_id"]
    local.on_request = lambda what, send: send()
    assert local.look() == PAID
    assert (local.paid(), local.sent) == (1, 1)


@pytest.mark.parametrize("ending", ["an error", "a refusal"])
def test_a_slow_request_that_sent_nothing_does_not_judge_what_another_one_sent(case, monkeypatch, ending):
    monkeypatch.setattr(service, "SENDING_SECONDS", 0)
    monkeypatch.setattr(case.provider, "receipt_timeout", 0.2, raising=False)
    monkeypatch.setattr(case.provider, "_search_payment", lambda *_: None, raising=False)
    monkeypatch.setattr(case.provider.settings, "circle_confirmation_timeout_seconds", 0.2)
    case.on_request = lambda what, send: httpx.Response(502, json={}) if what == "status" else send()
    real, others = case.provider.submit_authorized, []

    class RefusedError(RuntimeError):
        uncertain = False

    def slow(payment, **kwargs):
        monkeypatch.setattr(case.provider, "submit_authorized", real)
        others.append(case.pay())
        if ending == "an error":
            raise RefusedError
        return PaymentSubmission(PaymentStatus.FAILED, failure_code="INSUFFICIENT_USDC_BALANCE")

    monkeypatch.setattr(case.provider, "submit_authorized", slow)
    assert case.pay() == others[0] != FAILED
    case.on_request = lambda what, send: send()
    assert case.look() == PAID
    assert (case.paid(), case.sent) == (1, 1)
