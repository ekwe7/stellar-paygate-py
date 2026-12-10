"""Unit and concurrency tests for SettlementOutboxManager in stellar_paygate.exact.

Covers Drips Wave Issue #9:
1. Per-fingerprint ``asyncio.Lock`` coalescing across 20 concurrent ``settle_async`` requests.
2. Multi-poll ``VERIFIED -> SUBMITTED -> PENDING -> SETTLED`` state transitions and history.
3. Dead-Letter Queue (``DLQ``) transitions on exhausted polling or unrecoverable RPC errors.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

import pytest

from stellar_paygate import (
    FeeMode,
    OutboxEntry,
    OutboxSettlementState,
    PayGateErrorCode,
    PaymentPayload,
    PaymentRequirement,
    SettlementOutboxManager,
    SettleResponse,
    StellarExtraConfig,
    StellarPaymentPayloadData,
    VerifierConfig,
    compute_payload_fingerprint,
)

SAMPLE_USDC_ASSET_ADDRESS = "CCW67TSZV3SSS2HXMBQ5JFGCKJNXKZM7UQUWUZPUTHXSTZLEO7SJMI75"
SAMPLE_MERCHANT_ADDRESS = "GA5WV3TZVKBIDAXXNPOYWRJBXWLTAJW3JMK3ALCDKXUR6SOX4LTNADR6"
SAMPLE_PAYER_ADDRESS = "GBDEVU63Y6NTHJQQZIKVTC23NWLQVP3WJ2RI2OTSJTNYOIGICST6DUXR"


def _create_sample_payment_payload(
    amount_atomic: str = "1000000",
    ledger_number: int = 500_000,
) -> PaymentPayload:
    """Create a deterministic valid PaymentPayload for outbox tests."""
    requirement = PaymentRequirement(
        scheme="exact",
        network="stellar:testnet",
        amount=amount_atomic,
        asset=SAMPLE_USDC_ASSET_ADDRESS,
        pay_to=SAMPLE_MERCHANT_ADDRESS,
        max_timeout_seconds=60,
        extra=StellarExtraConfig(are_fees_sponsored=True),
    )
    payload_data = StellarPaymentPayloadData(
        payer=SAMPLE_PAYER_ADDRESS,
        network="stellar:testnet",
        ledger=ledger_number,
        expiration_ledger=ledger_number + 12,
        fee_mode=FeeMode.SPONSORED,
        signature_expiration_ledger=ledger_number + 12,
    )
    return PaymentPayload(
        x402_version=2,
        requirement=requirement,
        payload=payload_data,
    )


@pytest.mark.asyncio
async def test_outbox_coalesces_20_concurrent_settlement_requests() -> None:
    """20 concurrent settle_async calls for the same payload must execute 1 RPC submission."""
    payment_payload = _create_sample_payment_payload(amount_atomic="2500000")
    payload_fingerprint: str = compute_payload_fingerprint(payment_payload)
    callback_invocations: int = 0

    async def delayed_settled_callback(
        submitted_payload: PaymentPayload,
        attempt_number: int,
    ) -> OutboxSettlementState:
        nonlocal callback_invocations
        assert submitted_payload == payment_payload
        assert attempt_number == 1
        callback_invocations += 1
        await asyncio.sleep(0.01)
        return OutboxSettlementState.SETTLED

    outbox_manager = SettlementOutboxManager(
        max_poll_attempts=3,
        rpc_submit_callback=delayed_settled_callback,
    )

    concurrent_results: list[SettleResponse] = await asyncio.gather(
        *[outbox_manager.settle_async(payment_payload) for _ in range(20)]
    )

    assert outbox_manager.submission_count == 1
    assert callback_invocations == 1
    assert len(concurrent_results) == 20
    first_response: SettleResponse = concurrent_results[0]
    assert first_response.success is True
    assert first_response.settled_amount == "2500000"
    for response_item in concurrent_results:
        assert response_item == first_response

    recorded_entry: OutboxEntry | None = outbox_manager.get_entry(payload_fingerprint)
    assert recorded_entry is not None
    assert recorded_entry.state == OutboxSettlementState.SETTLED
    assert recorded_entry.attempts == 1
    assert recorded_entry.history == [
        OutboxSettlementState.VERIFIED,
        OutboxSettlementState.SUBMITTED,
        OutboxSettlementState.SETTLED,
    ]
    assert outbox_manager.dead_letter_queue == []


@pytest.mark.asyncio
async def test_outbox_multi_poll_pending_to_settled_state_history() -> None:
    """Simulated PENDING -> PENDING -> SETTLED polling must record full state history."""
    payment_payload = _create_sample_payment_payload(amount_atomic="5000000")
    payload_fingerprint: str = compute_payload_fingerprint(payment_payload)

    def multi_poll_rpc_callback(
        _submitted_payload: PaymentPayload,
        attempt_number: int,
    ) -> OutboxSettlementState:
        if attempt_number < 3:
            return OutboxSettlementState.PENDING
        return OutboxSettlementState.SETTLED

    outbox_manager = SettlementOutboxManager(
        max_poll_attempts=3,
        initial_backoff_seconds=0.001,
        rpc_submit_callback=multi_poll_rpc_callback,
    )

    settlement_response: SettleResponse = await outbox_manager.settle_async(payment_payload)
    assert settlement_response.success is True
    assert settlement_response.settled_amount == "5000000"

    recorded_entry: OutboxEntry | None = outbox_manager.get_entry(payload_fingerprint)
    assert recorded_entry is not None
    assert recorded_entry.state == OutboxSettlementState.SETTLED
    assert recorded_entry.attempts == 3
    assert recorded_entry.history == [
        OutboxSettlementState.VERIFIED,
        OutboxSettlementState.SUBMITTED,
        OutboxSettlementState.PENDING,
        OutboxSettlementState.SETTLED,
    ]


@pytest.mark.asyncio
async def test_outbox_transitions_to_dlq_on_exhausted_pending_or_rpc_exception() -> None:
    """Exhausted PENDING polls or unrecoverable RPC errors must transition to DLQ."""
    pending_payload = _create_sample_payment_payload(amount_atomic="1000000", ledger_number=500_000)
    pending_fingerprint: str = compute_payload_fingerprint(pending_payload)

    always_pending_outbox = SettlementOutboxManager(
        max_poll_attempts=2,
        initial_backoff_seconds=0.0,
        rpc_submit_callback=lambda _payload, _attempt: OutboxSettlementState.PENDING,
    )

    pending_response: SettleResponse = await always_pending_outbox.settle_async(pending_payload)
    assert pending_response.success is False
    assert pending_response.error_code == PayGateErrorCode.SETTLEMENT_FAILURE

    pending_entry: OutboxEntry | None = always_pending_outbox.get_entry(pending_fingerprint)
    assert pending_entry is not None
    assert pending_entry.state == OutboxSettlementState.DLQ
    assert pending_entry.attempts == 2
    assert pending_entry.history == [
        OutboxSettlementState.VERIFIED,
        OutboxSettlementState.SUBMITTED,
        OutboxSettlementState.PENDING,
        OutboxSettlementState.DLQ,
    ]
    assert always_pending_outbox.dead_letter_queue == [pending_entry]

    # Transient exception that exhausts retries also lands in DLQ
    raising_payload = _create_sample_payment_payload(amount_atomic="2000000", ledger_number=500_100)

    def raising_rpc_callback(_payload: PaymentPayload, _attempt: int) -> OutboxSettlementState:
        raise RuntimeError("Soroban RPC node connection reset")

    raising_outbox = SettlementOutboxManager(
        max_poll_attempts=2,
        initial_backoff_seconds=0.001,
        rpc_submit_callback=raising_rpc_callback,
    )
    raising_response: SettleResponse = await raising_outbox.settle_async(raising_payload)
    assert raising_response.success is False
    assert raising_response.error_code == PayGateErrorCode.SETTLEMENT_FAILURE
    assert "Soroban RPC node connection reset" in (raising_response.error_reason or "")
    assert len(raising_outbox.dead_letter_queue) == 1
    assert raising_outbox.dead_letter_queue[0].state == OutboxSettlementState.DLQ


@pytest.mark.asyncio
async def test_outbox_default_direct_settlement_and_validation_edges() -> None:
    """SettlementOutboxManager should support direct settlement and validate config arguments."""
    with pytest.raises(ValueError, match="max_poll_attempts"):
        SettlementOutboxManager(max_poll_attempts=0)

    with pytest.raises(ValueError, match="initial_backoff_seconds"):
        SettlementOutboxManager(initial_backoff_seconds=-0.5)

    # Default direct settlement (no custom callback)
    direct_payload = _create_sample_payment_payload(amount_atomic="750000")
    direct_outbox = SettlementOutboxManager()
    direct_response = await direct_outbox.settle_async(direct_payload)
    assert direct_response.success is True
    assert direct_response.settled_amount == "750000"

    # Forced failure via VerifierConfig
    failing_outbox = SettlementOutboxManager(
        config=VerifierConfig(force_settlement_failure=True),
    )
    failing_response = await failing_outbox.settle_async(direct_payload)
    assert failing_response.success is False
    assert len(failing_outbox.dead_letter_queue) == 1

    # Pre-verification failure (expired ledger) transitions straight to DLQ
    expired_payload = _create_sample_payment_payload(amount_atomic="750000", ledger_number=100_000)
    expired_outbox = SettlementOutboxManager()
    expired_response = await expired_outbox.settle_async(expired_payload, current_ledger=200_000)
    assert expired_response.success is False
    assert expired_response.error_code == PayGateErrorCode.EXPIRED_AUTHORIZATION
    assert len(expired_outbox.dead_letter_queue) == 1


# ---------------------------------------------------------------------------
# S2-06 SorobanRpcClientPort Submit / Poll Separation Tests
# ---------------------------------------------------------------------------


def _make_s206_req(
    scheme: Literal["exact", "upto"] = "exact",
    amount: str = "500000",
    pay_to: str = SAMPLE_MERCHANT_ADDRESS,
    sponsored: bool = True,
) -> PaymentRequirement:
    return PaymentRequirement(
        scheme=scheme,
        network="stellar:testnet",
        amount=amount,
        asset=SAMPLE_USDC_ASSET_ADDRESS,
        pay_to=pay_to,
        extra=StellarExtraConfig(are_fees_sponsored=sponsored),
    )


def _make_s206_payload(
    payer_kp: Any,
    requirement: PaymentRequirement,
    ledger: int = 500_000,
) -> PaymentPayload:
    from stellar_paygate import KeypairSigner, PaymentRequired, ResourceInfo, SpendPolicyGuard

    guard = SpendPolicyGuard(signer=KeypairSigner(payer_kp), current_ledger=ledger)
    challenge = PaymentRequired(
        resource=ResourceInfo(url="https://api.example.com/v1/paid"),
        accepts=[requirement],
    )
    return guard.build_payment_payload_for_challenge(challenge)


def _make_s206_contract_evt(payer: str, amount: int = 500_000) -> str:
    from stellar_sdk import StrKey, scval
    from stellar_sdk import xdr as sx

    contract_hash = sx.ContractID(sx.Hash(StrKey.decode_contract(SAMPLE_USDC_ASSET_ADDRESS)))
    return sx.ContractEvent(
        ext=sx.ExtensionPoint(0),
        contract_id=contract_hash,
        type=sx.ContractEventType.CONTRACT,
        body=sx.ContractEventBody(
            v=0,
            v0=sx.ContractEventV0(
                topics=[
                    scval.to_symbol("transfer"),
                    scval.to_address(payer),
                    scval.to_address(SAMPLE_MERCHANT_ADDRESS),
                ],
                data=scval.to_int128(amount),
            ),
        ),
    ).to_xdr()


def _make_s206_mock_rpc(
    payer: str,
    amount: int = 500_000,
) -> Any:
    import hashlib
    from unittest.mock import AsyncMock

    from stellar_sdk import Network, StrKey, TransactionBuilder, scval
    from stellar_sdk import xdr as sx

    from stellar_paygate import (
        SendTransactionResult,
        SimulationResult,
        SorobanRpcClientPort,
        SorobanSendStatus,
        SorobanTransactionStatus,
        TransactionStatusResult,
    )

    contract_hash = sx.ContractID(sx.Hash(StrKey.decode_contract(SAMPLE_USDC_ASSET_ADDRESS)))
    contract_event = sx.ContractEvent(
        ext=sx.ExtensionPoint(0),
        contract_id=contract_hash,
        type=sx.ContractEventType.CONTRACT,
        body=sx.ContractEventBody(
            v=0,
            v0=sx.ContractEventV0(
                topics=[
                    scval.to_symbol("transfer"),
                    scval.to_address(payer),
                    scval.to_address(SAMPLE_MERCHANT_ADDRESS),
                ],
                data=scval.to_int128(amount),
            ),
        ),
    )
    diag_evt = sx.DiagnosticEvent(in_successful_contract_call=True, event=contract_event).to_xdr()
    _ = hashlib

    rpc = AsyncMock(spec=SorobanRpcClientPort)
    rpc.get_network.return_value = Network.TESTNET_NETWORK_PASSPHRASE
    rpc.get_latest_ledger.return_value = 500_000
    rpc.simulate_transaction.return_value = SimulationResult(
        latest_ledger=500_000,
        transaction_data="AAAA_SIM_DATA",
        min_resource_fee=40_000,
        events=[diag_evt],
    )

    async def _prepare(envelope_xdr: str, simulation_result: Any = None) -> str:
        return envelope_xdr

    rpc.prepare_transaction.side_effect = _prepare

    async def _send(envelope_xdr: str) -> SendTransactionResult:
        env = TransactionBuilder.from_xdr(envelope_xdr, Network.TESTNET_NETWORK_PASSPHRASE)
        return SendTransactionResult(
            status=SorobanSendStatus.PENDING,
            transaction_hash=env.hash().hex(),
            latest_ledger=500_001,
        )

    rpc.send_transaction.side_effect = _send

    conf_evt = contract_event.to_xdr()

    async def _get_tx(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            contract_events_xdr=[[conf_evt]],
        )

    rpc.get_transaction.side_effect = _get_tx
    return rpc


def _make_s206_helpers() -> tuple[Any, Any, Any]:
    return (
        _make_s206_req,
        _make_s206_payload,
        lambda _sponsor, payer, amount=500_000: _make_s206_mock_rpc(payer, amount),
    )


@pytest.mark.asyncio
async def test_s206_outbox_exact_and_upto_sponsored_and_unsponsored() -> None:
    """Covers cases 1-6: Exact & Upto (Sponsored/Unsponsored), pre-send hash, split submit/poll."""
    from stellar_sdk import Keypair, TransactionBuilder

    from stellar_paygate import SorobanSendStatus

    _make_req, _make_payload, _make_rpc = _make_s206_helpers()
    payer_kp = Keypair.random()
    sponsor_kp = Keypair.random()

    # 1 & 5 & 6: Exact Sponsored + assert tx_hash stored BEFORE send_transaction executes
    exact_req = _make_req(scheme="exact", amount="500000", sponsored=True)
    exact_payload = _make_payload(payer_kp, exact_req)
    exact_fp = compute_payload_fingerprint(exact_payload)
    exact_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)

    observed_pre_send: dict[str, object] = {}
    outbox = SettlementOutboxManager(rpc_client=exact_rpc, sponsor_keypair=sponsor_kp)

    orig_send = exact_rpc.send_transaction.side_effect

    async def _capturing_send(envelope_xdr: str) -> object:
        entry = outbox.get_entry(exact_fp)
        assert entry is not None
        assert entry.state == OutboxSettlementState.SUBMITTED
        assert entry.transaction_hash is not None
        assert len(entry.transaction_hash) == 64
        observed_pre_send["hash"] = entry.transaction_hash
        return await orig_send(envelope_xdr)

    exact_rpc.send_transaction.side_effect = _capturing_send

    res = await outbox.settle_async(exact_payload, server_requirement=exact_req)
    assert res.success is True
    assert res.transaction_hash == observed_pre_send["hash"]
    assert outbox.submission_count == 1
    exact_rpc.send_transaction.assert_awaited_once()
    exact_rpc.get_transaction.assert_awaited_once()

    # 2: Exact Unsponsored
    unspons_req = _make_req(scheme="exact", amount="500000", sponsored=False)
    unspons_payload = _make_payload(payer_kp, unspons_req)
    unspons_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    outbox_unspons = SettlementOutboxManager(rpc_client=unspons_rpc)
    res_unspons = await outbox_unspons.settle_async(unspons_payload, server_requirement=unspons_req)
    assert res_unspons.success is True
    assert res_unspons.settled_amount == "500000"
    unspons_rpc.prepare_transaction.assert_not_called()

    # 3: Upto Sponsored
    upto_req = _make_req(scheme="upto", amount="1000000", sponsored=True)
    upto_payload = _make_payload(payer_kp, upto_req)
    upto_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=350_000)
    outbox_upto = SettlementOutboxManager(rpc_client=upto_rpc, sponsor_keypair=sponsor_kp)
    res_upto = await outbox_upto.settle_async(
        upto_payload,
        requested_amount="350000",
        server_requirement=upto_req,
        min_amount="100000",
    )
    assert res_upto.success is True
    assert res_upto.settled_amount == "350000"

    # 4: Upto Unsponsored (signed at 350_000 under 1_000_000 server ceiling)
    unspons_upto_client_req = _make_req(scheme="upto", amount="350000", sponsored=False)
    unspons_upto_server_req = _make_req(scheme="upto", amount="1000000", sponsored=False)
    unspons_upto_payload = _make_payload(payer_kp, unspons_upto_client_req)
    unspons_upto_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=350_000)
    outbox_uu = SettlementOutboxManager(rpc_client=unspons_upto_rpc)
    res_uu = await outbox_uu.settle_async(
        unspons_upto_payload,
        requested_amount="350000",
        server_requirement=unspons_upto_server_req,
        min_amount="100000",
    )
    assert res_uu.success is True
    assert res_uu.settled_amount == "350000"
    assert SorobanSendStatus.PENDING.value == "PENDING"
    assert TransactionBuilder is not None


@pytest.mark.asyncio
async def test_s206_outbox_duplicate_try_again_timeout_not_found_and_terminal_states() -> None:
    """Covers cases 7-12: DUPLICATE, TRY_AGAIN_LATER, timeout->NOT_FOUND, RPC down, ERROR/FAILED."""
    from stellar_sdk import Keypair, Network, TransactionBuilder

    from stellar_paygate import (
        PaygateProtocolError,
        SendTransactionResult,
        SorobanSendStatus,
        SorobanTransactionStatus,
        TransactionStatusResult,
    )

    _make_req, _make_payload, _make_rpc = _make_s206_helpers()
    payer_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    req = _make_req(scheme="exact", amount="500000")

    # 7: DUPLICATE reconciliation
    dup_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)

    async def _send_dup(envelope_xdr: str) -> SendTransactionResult:
        env = TransactionBuilder.from_xdr(envelope_xdr, Network.TESTNET_NETWORK_PASSPHRASE)
        return SendTransactionResult(
            status=SorobanSendStatus.DUPLICATE,
            transaction_hash=env.hash().hex(),
            latest_ledger=500_001,
        )

    dup_rpc.send_transaction.side_effect = _send_dup
    ob_dup = SettlementOutboxManager(rpc_client=dup_rpc, sponsor_keypair=sponsor_kp)
    res_dup = await ob_dup.settle_async(_make_payload(payer_kp, req), server_requirement=req)
    assert res_dup.success is True
    dup_rpc.send_transaction.assert_awaited_once()
    dup_rpc.get_transaction.assert_awaited_once()

    # 8: TRY_AGAIN_LATER retains tx_hash and resumes polling without second send
    tal_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    tal_rpc.send_transaction.side_effect = None
    tal_rpc.send_transaction.return_value = SendTransactionResult(
        status=SorobanSendStatus.TRY_AGAIN_LATER,
        latest_ledger=500_001,
    )

    async def _not_found(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.NOT_FOUND,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
        )

    tal_rpc.get_transaction.side_effect = _not_found
    ob_tal = SettlementOutboxManager(
        rpc_client=tal_rpc, sponsor_keypair=sponsor_kp, max_poll_attempts=1
    )
    p_tal = _make_payload(payer_kp, req)
    res_tal_1 = await ob_tal.settle_async(p_tal, server_requirement=req)
    assert res_tal_1.success is False
    assert res_tal_1.transaction_hash is not None
    entry_tal = ob_tal.get_entry(compute_payload_fingerprint(p_tal))
    assert entry_tal is not None and entry_tal.state == OutboxSettlementState.PENDING

    async def _ok_tx(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_003,
            ledger=500_003,
            contract_events_xdr=[[_make_s206_contract_evt(payer_kp.public_key, 500_000)]],
        )

    tal_rpc.get_transaction.side_effect = _ok_tx
    res_tal_2 = await ob_tal.settle_async(p_tal, server_requirement=req)
    assert res_tal_2.success is True
    assert res_tal_2.transaction_hash == res_tal_1.transaction_hash
    assert tal_rpc.send_transaction.call_count == 1

    # 9 & 10: Timeout -> NOT_FOUND -> RPC unavailable -> retry confirms without resend
    rec_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    rec_rpc.send_transaction.side_effect = PaygateProtocolError(
        PayGateErrorCode.SETTLEMENT_FAILURE, "send timeout"
    )
    rec_rpc.get_transaction.side_effect = _not_found
    ob_rec = SettlementOutboxManager(
        rpc_client=rec_rpc, sponsor_keypair=sponsor_kp, max_poll_attempts=1
    )
    p_rec = _make_payload(payer_kp, req)
    r1 = await ob_rec.settle_async(p_rec, server_requirement=req)
    assert r1.success is False
    assert r1.transaction_hash is not None

    rec_rpc.get_transaction.side_effect = PaygateProtocolError(
        PayGateErrorCode.SETTLEMENT_FAILURE, "rpc unavailable"
    )
    r2 = await ob_rec.settle_async(p_rec, server_requirement=req)
    assert r2.success is False
    assert r2.transaction_hash == r1.transaction_hash
    assert rec_rpc.send_transaction.call_count == 1

    rec_rpc.get_transaction.side_effect = _ok_tx
    r3 = await ob_rec.settle_async(p_rec, server_requirement=req)
    assert r3.success is True
    assert r3.transaction_hash == r1.transaction_hash
    assert rec_rpc.send_transaction.call_count == 1

    # 11: ERROR and FAILED terminal handling -> DLQ
    err_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    err_rpc.send_transaction.side_effect = None
    err_rpc.send_transaction.return_value = SendTransactionResult(
        status=SorobanSendStatus.ERROR,
        latest_ledger=500_001,
        error_result_xdr="BAD_SEQ",
    )
    ob_err = SettlementOutboxManager(rpc_client=err_rpc, sponsor_keypair=sponsor_kp)
    res_err = await ob_err.settle_async(_make_payload(payer_kp, req), server_requirement=req)
    assert res_err.success is False
    assert len(ob_err.dead_letter_queue) == 1
    err_rpc.get_transaction.assert_not_called()

    fail_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)

    async def _failed_tx(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.FAILED,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
        )

    fail_rpc.get_transaction.side_effect = _failed_tx
    ob_fail = SettlementOutboxManager(rpc_client=fail_rpc, sponsor_keypair=sponsor_kp)
    res_fail = await ob_fail.settle_async(_make_payload(payer_kp, req), server_requirement=req)
    assert res_fail.success is False
    assert len(ob_fail.dead_letter_queue) == 1

    # 12: NOT_FOUND beyond expiration -> DLQ (EXPIRED_AUTHORIZATION)
    exp_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)

    async def _expired_nf(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.NOT_FOUND,
            transaction_hash=tx_hash,
            latest_ledger=500_100,
        )

    exp_rpc.get_transaction.side_effect = _expired_nf
    ob_exp = SettlementOutboxManager(
        rpc_client=exp_rpc, sponsor_keypair=sponsor_kp, max_poll_attempts=1
    )
    res_exp = await ob_exp.settle_async(_make_payload(payer_kp, req), server_requirement=req)
    assert res_exp.success is False
    assert res_exp.error_code == PayGateErrorCode.EXPIRED_AUTHORIZATION
    assert len(ob_exp.dead_letter_queue) == 1


@pytest.mark.asyncio
async def test_s206_outbox_cancellations_concurrency_and_validation_regressions() -> None:
    """Covers cases 13-19: cancellations, 20-way coalescing, same-nonce rejection, mismatches."""
    from stellar_sdk import Keypair

    from stellar_paygate import SorobanTransactionStatus, TransactionStatusResult

    _make_req, _make_payload, _make_rpc = _make_s206_helpers()
    payer_kp = Keypair.random()
    other_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    req = _make_req(scheme="exact", amount="500000")

    # 13: Cancellation during submission preserves tx_hash; retry confirms without resend
    cs_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    cs_rpc.send_transaction.side_effect = asyncio.CancelledError()
    ob_cs = SettlementOutboxManager(rpc_client=cs_rpc, sponsor_keypair=sponsor_kp)
    p_cs = _make_payload(payer_kp, req)
    with pytest.raises(asyncio.CancelledError):
        await ob_cs.settle_async(p_cs, server_requirement=req)
    res_cs = await ob_cs.settle_async(p_cs, server_requirement=req)
    assert res_cs.success is True
    assert cs_rpc.send_transaction.call_count == 1
    cs_rpc.get_transaction.assert_awaited_once()

    # 14: Cancellation during polling preserves PENDING state; retry confirms without resend
    cp_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    cp_rpc.get_transaction.side_effect = asyncio.CancelledError()
    ob_cp = SettlementOutboxManager(rpc_client=cp_rpc, sponsor_keypair=sponsor_kp)
    p_cp = _make_payload(payer_kp, req)
    with pytest.raises(asyncio.CancelledError):
        await ob_cp.settle_async(p_cp, server_requirement=req)

    async def _ok_tx(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            contract_events_xdr=[[_make_s206_contract_evt(payer_kp.public_key, 500_000)]],
        )

    cp_rpc.get_transaction.side_effect = _ok_tx
    res_cp = await ob_cp.settle_async(p_cp, server_requirement=req)
    assert res_cp.success is True
    assert cp_rpc.send_transaction.call_count == 1

    # 15: 20 identical concurrent requests coalesce cleanly
    c20_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    ob_c20 = SettlementOutboxManager(rpc_client=c20_rpc, sponsor_keypair=sponsor_kp)
    p_c20 = _make_payload(payer_kp, req)
    results_20 = await asyncio.gather(
        *[ob_c20.settle_async(p_c20, server_requirement=req) for _ in range(20)]
    )
    assert ob_c20.submission_count == 1
    assert c20_rpc.send_transaction.call_count == 1
    assert all(
        r.success and r.transaction_hash == results_20[0].transaction_hash for r in results_20
    )

    # 16: Different payloads sharing nonce_replay_key rejected (not coalesced)
    req_b = _make_req(scheme="exact", amount="500000", pay_to=other_kp.public_key)
    p_a = _make_payload(payer_kp, req, ledger=500_000)
    p_b = _make_payload(payer_kp, req_b, ledger=500_000)
    nonce_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    ob_nonce = SettlementOutboxManager(rpc_client=nonce_rpc, sponsor_keypair=sponsor_kp)
    ra, rb = await asyncio.gather(
        ob_nonce.settle_async(p_a, server_requirement=req),
        ob_nonce.settle_async(p_b, server_requirement=req_b),
    )
    assert ra.success is True
    assert rb.success is False
    assert rb.error_code == PayGateErrorCode.INVALID_PAYLOAD
    assert nonce_rpc.send_transaction.call_count == 1

    # 17 & 18: Server requirement & requested_amount mismatch on existing SETTLED/PENDING/DLQ
    bad_dest = _make_req(scheme="exact", amount="500000", pay_to=other_kp.public_key)
    res_mismatch_settled = await ob_c20.settle_async(p_c20, server_requirement=bad_dest)
    assert res_mismatch_settled.success is False
    assert res_mismatch_settled.error_code == PayGateErrorCode.INVALID_ADDRESS

    upto_req = _make_req(scheme="upto", amount="1000000")
    p_upto = _make_payload(payer_kp, upto_req)
    pend_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=350_000)

    async def _pend_nf(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.NOT_FOUND,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
        )

    pend_rpc.get_transaction.side_effect = _pend_nf
    ob_pend = SettlementOutboxManager(
        rpc_client=pend_rpc, sponsor_keypair=sponsor_kp, max_poll_attempts=1
    )
    assert (
        await ob_pend.settle_async(p_upto, requested_amount="350000", server_requirement=upto_req)
    ).success is False
    res_amt_mismatch = await ob_pend.settle_async(
        p_upto, requested_amount="400000", server_requirement=upto_req
    )
    assert res_amt_mismatch.success is False
    assert res_amt_mismatch.error_code == PayGateErrorCode.INVALID_PAYLOAD

    # 19: Upto underpayment boundary regression in outbox
    under_rpc = _make_rpc(sponsor_kp, payer_kp.public_key, amount=100_000)
    ob_under = SettlementOutboxManager(rpc_client=under_rpc, sponsor_keypair=sponsor_kp)
    res_under = await ob_under.settle_async(
        _make_payload(payer_kp, upto_req),
        requested_amount="350000",
        server_requirement=upto_req,
        min_amount="100000",
    )
    assert res_under.success is False
    assert res_under.error_code == PayGateErrorCode.AMOUNT_MISMATCH
    under_rpc.send_transaction.assert_not_called()
