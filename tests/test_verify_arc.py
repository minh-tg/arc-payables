from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from mainnet_settings import MAINNET as _MAINNET

from arc_payables.domain import ARC_TESTNET_CHAIN_ID, ARC_TESTNET_USDC
from arc_payables.settings import Settings
from arc_payables.verify_arc import (
    DECIMALS_SELECTOR,
    DEFAULT_PAYMASTER_TRANSACTION_HASH,
    EPOCH_CAP_SELECTOR,
    EPOCH_LENGTH_SELECTOR,
    PAUSED_SELECTOR,
    PAYMENT_TOKEN_SELECTOR,
    PER_PAYMENT_CAP_SELECTOR,
    POLICY_SIGNER_SELECTOR,
    RECIPIENT_EPOCH_CAP_SELECTOR,
    TREASURER_SELECTOR,
    RpcClient,
    check_paymaster,
    provider_view,
    user_operation_paymaster,
    verify,
)

ZERO_PAD = "0" * 24
USDC_WORD = "0x" + ZERO_PAD + ARC_TESTNET_USDC[2:]
SIGNER = "0x" + "ab" * 20


def _string_result(text: str) -> str:
    offset = f"{32:064x}"
    length = f"{len(text):064x}"
    body = text.encode().hex().ljust(64, "0")
    return "0x" + offset + length + body


def _word(value: int) -> str:
    return f"{value:064x}"


def _rpc(
    chain_id: int = ARC_TESTNET_CHAIN_ID,
    decimals: int = 6,
    symbol: str = "USDC",
    guard_token: str = USDC_WORD,
    guard_signer: str = SIGNER,
    per_payment_cap: int = 1_000 * 10**6,
    epoch_cap: int = 10_000 * 10**6,
    recipient_cap: int = 5_000 * 10**6,
    epoch_length: int = 86_400,
    guard_paused: bool = False,
    treasurer: str | None = "7e" * 20,
    native: int = 10**18,
):
    def handler(request: httpx.Request) -> httpx.Response:
        payload = request.content.decode()
        if '"eth_chainId"' in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(chain_id)})
        if '"eth_getCode"' in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x6080"})
        if TREASURER_SELECTOR in payload:
            if treasurer is None:
                return httpx.Response(200, json={"error": {"code": 3, "message": "execution reverted"}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + treasurer.zfill(64)})
        if PAUSED_SELECTOR in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": _word(1 if guard_paused else 0)})
        if PER_PAYMENT_CAP_SELECTOR in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": _word(per_payment_cap)})
        if EPOCH_CAP_SELECTOR in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": _word(epoch_cap)})
        if RECIPIENT_EPOCH_CAP_SELECTOR in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": _word(recipient_cap)})
        if EPOCH_LENGTH_SELECTOR in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": _word(epoch_length)})
        if POLICY_SIGNER_SELECTOR in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": guard_signer})
        if PAYMENT_TOKEN_SELECTOR in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": guard_token})
        if DECIMALS_SELECTOR in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": f"{decimals:064x}"})
        if '"eth_getBalance"' in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": _word(native)})
        if "70a08231" in payload:  # balanceOf(address)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": _word(5_000 * 10**6)})
        if "95d89b41" in payload:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": _string_result(symbol)})
        raise AssertionError(f"unexpected RPC request: {payload}")

    return RpcClient("https://rpc.invalid", httpx.Client(transport=httpx.MockTransport(handler)))


def _settings(**overrides) -> Settings:
    values = {"_env_file": None, "circle_rpc_url": "https://rpc.invalid"}
    values.update(overrides)
    return Settings(**values)


def test_verify_arc_accepts_the_documented_testnet_constants():
    ok, findings = verify(_rpc(), _settings())
    assert any("chain id is Arc Testnet" in line for line in findings)
    assert any("decimals() = 6" in line for line in findings)
    assert any("symbol() = USDC" in line for line in findings)
    # Live payment is still disabled with no Circle configuration, so overall not ready.
    assert ok is False
    assert any(line.startswith("TODO") for line in findings)


def test_verify_arc_rejects_a_non_testnet_chain():
    ok, findings = verify(_rpc(chain_id=1), _settings())
    assert ok is False
    assert any("refusing to use this endpoint" in line for line in findings)


def test_verify_arc_rejects_wrong_token_decimals_or_symbol():
    ok, findings = verify(_rpc(decimals=18), _settings())
    assert ok is False
    assert any("decimals() = 18" in line for line in findings)
    ok, findings = verify(_rpc(symbol="USDT"), _settings())
    assert ok is False
    assert any("expected 'USDC'" in line for line in findings)


def test_verify_arc_checks_guard_signer_and_token_against_configuration():
    settings = _settings(circle_guard_address="0x" + "22" * 20)
    ok, findings = verify(_rpc(), settings, signer_address=SIGNER)
    assert any("guard policySigner matches" in line for line in findings)
    assert any("guard paymentToken is the Arc Testnet USDC" in line for line in findings)
    assert any("guard budgets: per payment 1,000.00 USDC" in line for line in findings)

    _, mismatch = verify(_rpc(), settings, signer_address="0x" + "cd" * 20)
    assert any("policySigner does not match" in line for line in mismatch)

    wrong_token = "0x" + ZERO_PAD + "11" * 20
    _, token_findings = verify(_rpc(guard_token=wrong_token), settings, signer_address=SIGNER)
    assert any("guard paymentToken is 0x" in line for line in token_findings)


def test_a_guard_without_budget_caps_is_not_a_guarded_guard():
    settings = _settings(circle_guard_address="0x" + "22" * 20)
    ok, findings = verify(_rpc(per_payment_cap=0), settings, signer_address=SIGNER)
    assert ok is False
    assert any("no per-payment cap" in line for line in findings)

    ok, findings = verify(_rpc(epoch_cap=0), settings, signer_address=SIGNER)
    assert ok is False
    assert any("no per-epoch cap" in line for line in findings)


def test_an_impossible_budget_is_reported_as_a_failure():
    settings = _settings(circle_guard_address="0x" + "22" * 20)
    ok, findings = verify(_rpc(per_payment_cap=2_000 * 10**6, epoch_cap=1_000 * 10**6), settings, signer_address=SIGNER)
    assert ok is False
    assert any("smaller than the per-payment cap" in line for line in findings)


def test_a_configured_local_deployment_can_be_ready():
    """A local-key deployment with a guarded, budgeted contract and a funded payer is ready."""
    key = "0x" + "11" * 32
    from eth_account import Account

    wallet = Account.from_key(key).address
    signing_key = "0x" + "22" * 32
    signer = Account.from_key(signing_key).address
    settings = _settings(
        payment_provider="local",
        local_payment_private_key=key,
        local_payment_guard_address="0x" + "33" * 20,
        local_payment_rpc_url="https://rpc.invalid",
        permit_signing_private_key=signing_key,
    )
    # The deployed guard must be the one this policy key signs for.
    guard_signer_word = "0x" + ZERO_PAD + signer[2:]
    ok, findings = verify(
        _rpc(guard_signer=guard_signer_word), settings, signer_address=signer, view=provider_view(settings)
    )
    assert any("local key (EOA)" in line for line in findings)
    assert any(wallet.lower() in line.lower() for line in findings)
    assert ok is True, findings


def test_the_local_provider_reports_what_is_missing():
    settings = _settings(payment_provider="local")
    view = provider_view(settings)
    assert view.name == "local" and view.configured is False
    ok, findings = verify(_rpc(), settings, view=view)
    assert ok is False
    assert any("LOCAL_PAYMENT_PRIVATE_KEY, LOCAL_PAYMENT_GUARD_ADDRESS" in line for line in findings)


def test_a_paused_guard_is_reported_as_not_ready():
    """A pause is an operating state, not a misconfiguration, but payments would still revert."""
    settings = _settings(circle_guard_address="0x" + "22" * 20)
    ok, findings = verify(_rpc(guard_paused=True), settings, signer_address=SIGNER)
    assert ok is False
    assert any("guard is paused" in line for line in findings)


# ---------------------------------------------------------------------------------------
# Read-only paymaster check
# ---------------------------------------------------------------------------------------

RECEIPTS = json.loads((Path(__file__).parent / "fixtures/arc-user-operation-receipts.json").read_text())["receipts"]
PAYMASTER = "0x03df76c8c30a88f424cf3cbbc36a1ca02763103b"


def _receipt_rpc(receipt: dict | None, *, unreachable: bool = False) -> RpcClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "eth_getTransactionReceipt" in request.content.decode()
        if unreachable:
            raise httpx.ConnectError("rpc unreachable", request=request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": receipt})

    return RpcClient("https://rpc.invalid", httpx.Client(transport=httpx.MockTransport(handler)))


def test_paymaster_check_verifies_the_documented_nonzero_field():
    check = check_paymaster(_receipt_rpc(RECEIPTS["nonzero_paymaster"]), DEFAULT_PAYMASTER_TRANSACTION_HASH)

    assert check.verdict == "VERIFIED"
    assert check.exit_code == 0
    assert check.paymaster == PAYMASTER
    lines = check.lines()
    assert lines[0] == "VERIFIED  nonzero paymaster 0x03df76c8...63103b in the UserOperationEvent"
    assert "0x007678e3...741db0" in lines[2]
    assert "UserOperationEvent found, receipt status success" in lines[3]
    assert "(protocol-level gas payer)" in lines[4]
    assert any(line.startswith("Not verified:       who owns or funds") for line in lines)


def test_paymaster_check_reports_a_zero_address_as_a_verified_negative():
    check = check_paymaster(_receipt_rpc(RECEIPTS["zero_paymaster"]), DEFAULT_PAYMASTER_TRANSACTION_HASH)

    assert check.verdict == "FAIL" and check.exit_code == 1
    assert "Paymaster:          none (zero address)" in check.lines()


@pytest.mark.parametrize(
    "case",
    ["wrong_event_signature", "wrong_event_address", "malformed_log", "no_user_operation_event", "reverted"],
)
def test_paymaster_check_fails_on_a_receipt_without_a_usable_paymaster(case):
    check = check_paymaster(_receipt_rpc(RECEIPTS[case]), DEFAULT_PAYMASTER_TRANSACTION_HASH)

    assert check.verdict == "FAIL" and check.exit_code == 1
    assert check.paymaster is None
    assert check.lines()[0].startswith("FAIL  no usable paymaster in the UserOperationEvent")


def test_paymaster_check_is_inconclusive_when_no_receipt_is_returned():
    check = check_paymaster(_receipt_rpc(None), DEFAULT_PAYMASTER_TRANSACTION_HASH, sleep=lambda _s: None)

    assert check.verdict == "INCONCLUSIVE" and check.exit_code == 3
    assert "Event:              not read (no receipt returned)" in check.lines()
    assert "Paymaster:          unverified" in check.lines()


def test_paymaster_check_is_inconclusive_when_the_rpc_is_unreachable():
    check = check_paymaster(
        _receipt_rpc(None, unreachable=True), DEFAULT_PAYMASTER_TRANSACTION_HASH, sleep=lambda _s: None
    )

    assert check.verdict == "INCONCLUSIVE" and check.exit_code == 3
    assert "Event:              not read (RPC unreachable)" in check.lines()


def test_paymaster_check_full_hashes_prints_whole_values():
    check = check_paymaster(_receipt_rpc(RECEIPTS["nonzero_paymaster"]), DEFAULT_PAYMASTER_TRANSACTION_HASH)
    short = "\n".join(check.lines())
    full = "\n".join(check.lines(full_hashes=True))

    assert PAYMASTER not in short and "..." in short
    assert PAYMASTER in full and DEFAULT_PAYMASTER_TRANSACTION_HASH in full


def test_paymaster_output_stays_readable_and_never_claims_sponsorship():
    for receipt in RECEIPTS.values():
        lines = check_paymaster(_receipt_rpc(receipt), DEFAULT_PAYMASTER_TRANSACTION_HASH).lines()
        assert all(len(line) <= 80 for line in lines), lines
        assert lines[0].split("  ", 1)[0] in {"VERIFIED", "FAIL", "INCONCLUSIVE"}
        for line in lines[1:]:
            assert line[20] != " ", line
    text = "\n".join(
        check_paymaster(_receipt_rpc(RECEIPTS["nonzero_paymaster"]), DEFAULT_PAYMASTER_TRANSACTION_HASH).lines()
    )
    for claim in ("sponsor", "circle paid", "free", "immutable"):
        assert claim not in text.lower()


def test_the_paymaster_decoder_ignores_logs_that_are_not_the_standard_event():
    assert user_operation_paymaster(RECEIPTS["nonzero_paymaster"]) == PAYMASTER
    assert user_operation_paymaster(RECEIPTS["wrong_event_signature"]) is None
    assert user_operation_paymaster(RECEIPTS["wrong_event_address"]) is None
    assert user_operation_paymaster(RECEIPTS["malformed_log"]) is None
    assert user_operation_paymaster({}) is None
    assert user_operation_paymaster(None) is None


def test_paymaster_check_retries_a_null_receipt_from_a_lagging_node():
    answers = [None, None, RECEIPTS["nonzero_paymaster"]]
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": answers[len(calls) - 1]})

    rpc = RpcClient("https://rpc.invalid", httpx.Client(transport=httpx.MockTransport(handler)))
    pauses: list[float] = []

    check = check_paymaster(rpc, DEFAULT_PAYMASTER_TRANSACTION_HASH, sleep=pauses.append)

    assert check.verdict == "VERIFIED"
    assert len(calls) == 3 and len(pauses) == 2


def test_paymaster_check_stops_after_the_attempt_limit():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": None})

    rpc = RpcClient("https://rpc.invalid", httpx.Client(transport=httpx.MockTransport(handler)))

    check = check_paymaster(rpc, DEFAULT_PAYMASTER_TRANSACTION_HASH, attempts=4, sleep=lambda _s: None)

    assert check.verdict == "INCONCLUSIVE" and check.exit_code == 3
    assert len(calls) == 4


MAINNET = {**_MAINNET, "payment_provider": "circle"}


def test_verify_arc_checks_a_mainnet_deployment_against_mainnet():
    ok, findings = verify(_rpc(chain_id=5_042), _settings(**MAINNET))
    assert any("chain id is Arc mainnet (5042)" in line for line in findings)
    assert not any("refusing to use this endpoint" in line for line in findings)


def test_verify_arc_refuses_a_testnet_node_for_a_mainnet_deployment():
    ok, findings = verify(_rpc(), _settings(**MAINNET))
    assert ok is False
    assert any("expected Arc mainnet (5042)" in line and "refusing" in line for line in findings)


def test_check_paymaster_refuses_a_node_that_is_not_arc_testnet():
    """The documented paymaster transaction is on testnet; another chain's answer would mislead."""
    import subprocess
    import sys
    from pathlib import Path

    from arc_payables.fake_circle import AnvilChain

    root = Path(__file__).resolve().parents[1]
    with AnvilChain(chain_id=5_042) as chain:
        result = subprocess.run(
            [sys.executable, str(root / "script" / "check-paymaster.py"), "--rpc-url", chain.url],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=root,
            env={"PATH": __import__("os").environ["PATH"], "PYTHONPATH": str(root / "src"), "HOME": str(root)},
        )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "not Arc Testnet" in result.stdout


def _limited_node(monkeypatch, refusals, patience=30.0):
    """A node that answers 429 ``refusals`` times and then answers. Returns the client, requests and waits."""
    seen, waits = [], []
    monkeypatch.setattr("arc_payables.verify_arc.time.sleep", waits.append)

    def handler(request):
        seen.append(request.content)
        if len(seen) <= refusals:
            return httpx.Response(429)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x1"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return RpcClient("https://rpc.invalid", client, patience=patience), seen, waits


def test_a_read_the_node_refuses_for_now_is_asked_again(monkeypatch):
    rpc, seen, waits = _limited_node(monkeypatch, refusals=2)
    assert rpc.call("eth_getLogs", []) == "0x1"
    assert len(seen) == 3 and len(set(seen)) == 1
    assert waits == [0.5, 1.0]


@pytest.mark.parametrize(
    ("method", "message", "asked"),
    [
        ("eth_getCode", "rate limit exceeded", 2),
        ("eth_getCode", "Too Many Requests", 2),
        ("eth_getCode", "execution reverted", 1),
        ("eth_sendRawTransaction", "rate limit exceeded", 1),
    ],
)
def test_a_limit_the_node_names_inside_a_normal_answer_is_waited_for_too(monkeypatch, method, message, asked):
    waits, answers = [], [{"error": {"code": -32000, "message": message}}, {"result": "0x1"}]
    monkeypatch.setattr("arc_payables.verify_arc.time.sleep", waits.append)
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=answers.pop(0)))
    rpc = RpcClient("https://rpc.invalid", httpx.Client(transport=transport), patience=30.0)
    if asked == 2:
        assert rpc.call(method, []) == "0x1"
        assert waits == [0.5]
    else:
        with pytest.raises(RuntimeError, match=message):
            rpc.call(method, [])
        assert waits == []
    assert len(answers) == 2 - asked


def test_a_node_that_keeps_refusing_is_still_an_error(monkeypatch):
    rpc, seen, waits = _limited_node(monkeypatch, refusals=99)
    with pytest.raises(httpx.HTTPStatusError):
        rpc.call("eth_getLogs", [])
    assert len(seen) == 5 and sum(waits) == 7.5


def test_a_refused_transaction_is_never_sent_again(monkeypatch):
    rpc, seen, waits = _limited_node(monkeypatch, refusals=1)
    with pytest.raises(httpx.HTTPStatusError):
        rpc.call("eth_sendRawTransaction", ["0x00"])
    assert len(seen) == 1 and waits == []


def test_the_waiting_is_limited_for_the_whole_run_and_not_per_call(monkeypatch):
    rpc, seen, waits = _limited_node(monkeypatch, refusals=10_000)
    for _ in range(100):
        with pytest.raises(httpx.HTTPStatusError):
            rpc.call("eth_getTransactionReceipt", ["0x00"])
    assert sum(waits) <= 30.0


def test_a_client_waits_only_when_it_is_told_to(monkeypatch):
    rpc, seen, waits = _limited_node(monkeypatch, refusals=1, patience=0.0)
    with pytest.raises(httpx.HTTPStatusError):
        rpc.call("eth_getLogs", [])
    assert len(seen) == 1 and waits == []


def test_verify_arc_names_the_treasurer_and_refuses_an_old_contract_or_a_shared_wallet():
    wallet = "0x" + "11" * 20
    settings = _settings(payment_provider="circle", circle_guard_address="0x" + "22" * 20, circle_wallet_address=wallet)

    def lines(**kwargs):
        return "\n".join(verify(_rpc(**kwargs), settings)[1])

    assert "OK    only 0x7e7e" in lines()
    assert "the contract holds 5,000.00 USDC" in lines()
    assert "FAIL  the contract at the guard address is the old kind" in lines(treasurer=None)
    assert "FAIL  the paying wallet is also the contract's treasurer" in lines(treasurer="11" * 20)
    assert "FAIL  the paying wallet is also the key that signs permits" in lines(guard_signer="0x" + "11" * 20)
    assert "key that signs permits" not in lines()
    assert "INFO  that wallet has no USDC for gas" in lines(native=0) and "FAIL  the paying" not in lines(native=0)
    view = replace(provider_view(settings), name="local")
    ok, own = verify(_rpc(native=0), settings, view=view)
    assert ok is False and any(line.startswith("FAIL  the paying wallet has no USDC for gas") for line in own)
    assert "less than 0.1 USDC" in lines(native=10**17 - 1) and "less than 0.1 USDC" not in lines(native=10**17)
