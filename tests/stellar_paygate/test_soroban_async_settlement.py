"""Offline unit tests for Stage 2 S2-05 asynchronous Soroban Exact & Upto settlement."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest
from stellar_sdk import Keypair, Network, StrKey, TransactionBuilder, scval
from stellar_sdk import xdr as sx

from stellar_paygate import (
    ExactVerifier,
    KeypairSigner,
    PayGateErrorCode,
    PaygateProtocolError,
    PaymentPayload,
    PaymentRequired,
    PaymentRequirement,
    ResourceInfo,
    SendTransactionResult,
    SimulationResult,
    SorobanRpcClientPort,
    SorobanSendStatus,
    SorobanTransactionStatus,
    SpendPolicyGuard,
    StellarExtraConfig,
    TransactionStatusResult,
    UptoVerifier,
)

TEST_ASSET_CONTRACT = "CBIELTK6YBZJU5UP2WWQEUCYKLPU6AUNZ2BQ4WWFEIE3USCIHMXQDAMA"
OTHER_CONTRACT = StrKey.encode_contract(hashlib.sha256(b"other-token").digest())
TEST_MERCHANT = "GDNBCVESLDLI4Y4TDOM7VZR4OITGVJYRYN33KQYX4MRDVNM2QIRSEZLT"


def _make_requirement(
    scheme: Literal["exact", "upto"] = "exact",
    amount: str = "500000",
    asset: str = TEST_ASSET_CONTRACT,
    pay_to: str = TEST_MERCHANT,
    network: str = "stellar:testnet",
    sponsored: bool = True,
) -> PaymentRequirement:
    return PaymentRequirement(
        scheme=scheme,
        network=network,
        amount=amount,
        asset=asset,
        pay_to=pay_to,
        extra=StellarExtraConfig(are_fees_sponsored=sponsored),
    )


def _make_signed_payload(
    payer_kp: Keypair,
    requirement: PaymentRequirement,
    ledger: int = 500_000,
) -> PaymentPayload:
    guard = SpendPolicyGuard(signer=KeypairSigner(payer_kp), current_ledger=ledger)
    challenge = PaymentRequired(
        resource=ResourceInfo(url="https://api.example.com/v1/paid"),
        accepts=[requirement],
    )
    return guard.build_payment_payload_for_challenge(challenge)


def _make_contract_transfer_event_xdr(
    contract_id: str,
    payer: str,
    pay_to: str,
    amount: int,
) -> str:
    contract_hash = sx.ContractID(sx.Hash(StrKey.decode_contract(contract_id)))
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
                    scval.to_address(pay_to),
                ],
                data=scval.to_int128(amount),
            ),
        ),
    )
    return contract_event.to_xdr()


def _make_diag_transfer_event_xdr(
    contract_id: str,
    payer: str,
    pay_to: str,
    amount: int,
) -> str:
    contract_event = sx.ContractEvent.from_xdr(
        _make_contract_transfer_event_xdr(contract_id, payer, pay_to, amount)
    )
    return sx.DiagnosticEvent(in_successful_contract_call=True, event=contract_event).to_xdr()


def _make_mock_rpc(
    sponsor_kp: Keypair,
    payer: str,
    amount: int = 500_000,
    asset: str = TEST_ASSET_CONTRACT,
    pay_to: str = TEST_MERCHANT,
) -> AsyncMock:
    rpc = AsyncMock(spec=SorobanRpcClientPort)
    rpc.get_network.return_value = Network.TESTNET_NETWORK_PASSPHRASE
    rpc.get_latest_ledger.return_value = 500_000
    diag_evt = _make_diag_transfer_event_xdr(asset, payer, pay_to, amount)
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
        tx_hash = env.hash().hex()
        return SendTransactionResult(
            status=SorobanSendStatus.PENDING,
            transaction_hash=tx_hash,
            latest_ledger=500_001,
        )

    rpc.send_transaction.side_effect = _send

    conf_evt = _make_contract_transfer_event_xdr(asset, payer, pay_to, amount)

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


@pytest.mark.asyncio
async def test_exact_and_upto_async_settlement_confirmation() -> None:
    """Exact and Upto async settlement confirm via RPC and return real 64-hex tx_hash."""
    payer_kp = Keypair.random()
    sponsor_kp = Keypair.random()

    # 1. Exact payment
    exact_req = _make_requirement(scheme="exact", amount="500000")
    exact_payload = _make_signed_payload(payer_kp, exact_req)
    exact_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    exact_verifier = ExactVerifier(rpc_client=exact_rpc, sponsor_keypair=sponsor_kp)

    res = await exact_verifier.settle_async(exact_payload, server_requirement=exact_req)
    assert res.success is True
    assert res.settled_amount == "500000"
    assert res.transaction_hash is not None
    assert len(res.transaction_hash) == 64
    assert res.transaction_hash == res.transaction_hash.lower()
    exact_rpc.simulate_transaction.assert_awaited_once()
    exact_rpc.prepare_transaction.assert_awaited_once()
    exact_rpc.send_transaction.assert_awaited_once()
    exact_rpc.get_transaction.assert_awaited_once()

    # 2. Upto payment (ceiling 1_000_000, actual 350_000, min_amount 100_000)
    upto_req = _make_requirement(scheme="upto", amount="1000000")
    upto_payload = _make_signed_payload(payer_kp, upto_req)
    upto_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=350_000)
    upto_verifier = UptoVerifier(rpc_client=upto_rpc, sponsor_keypair=sponsor_kp)

    upto_res = await upto_verifier.settle_async(
        upto_payload,
        requested_amount="350000",
        server_requirement=upto_req,
        min_amount="100000",
    )
    assert upto_res.success is True
    assert upto_res.settled_amount == "350000"
    assert upto_res.transaction_hash is not None and len(upto_res.transaction_hash) == 64


@pytest.mark.asyncio
async def test_async_settlement_policy_and_validation_rejections_skip_rpc_submission() -> None:
    """Wrong payer/dest/token/amount, exceeded ceiling, min_amount, network mismatch, and policy."""
    payer_kp = Keypair.random()
    other_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    server_req = _make_requirement(scheme="exact", amount="500000")
    valid_payload = _make_signed_payload(payer_kp, server_req)

    # 1. Server requirement mismatches (token, dest, amount)
    rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)
    verifier = ExactVerifier(rpc_client=rpc, sponsor_keypair=sponsor_kp)

    for bad_payload in (
        _make_signed_payload(payer_kp, _make_requirement(asset=OTHER_CONTRACT)),
        _make_signed_payload(payer_kp, _make_requirement(pay_to=other_kp.public_key)),
        _make_signed_payload(payer_kp, _make_requirement(amount="100")),
    ):
        res = await verifier.settle_async(bad_payload, server_requirement=server_req)
        assert res.success is False
    rpc.simulate_transaction.assert_not_called()
    rpc.send_transaction.assert_not_called()

    # 2. Wrong payer (signer != payload.payer)
    wrong_payer_payload = valid_payload.model_copy(
        update={"payload": valid_payload.payload.model_copy(update={"payer": other_kp.public_key})}
    )
    wrong_payer_res = await verifier.settle_async(
        wrong_payer_payload, server_requirement=server_req
    )
    assert wrong_payer_res.success is False
    assert wrong_payer_res.error_code == PayGateErrorCode.INVALID_ADDRESS
    rpc.send_transaction.assert_not_called()

    # 3. Upto exceeded ceiling and below min_amount
    upto_req = _make_requirement(scheme="upto", amount="500000")
    upto_payload = _make_signed_payload(payer_kp, upto_req)
    upto_verifier = UptoVerifier(rpc_client=rpc, sponsor_keypair=sponsor_kp)

    over_res = await upto_verifier.settle_async(
        upto_payload, requested_amount="600000", server_requirement=upto_req
    )
    assert over_res.success is False
    assert over_res.error_code == PayGateErrorCode.EXCEEDS_MAX_UPTO

    under_res = await upto_verifier.settle_async(
        upto_payload, requested_amount="50000", server_requirement=upto_req, min_amount="100000"
    )
    assert under_res.success is False
    assert under_res.error_code == PayGateErrorCode.AMOUNT_MISMATCH
    rpc.send_transaction.assert_not_called()

    # 4. Network mismatch from RPC
    rpc.get_network.return_value = Network.PUBLIC_NETWORK_PASSPHRASE
    net_res = await verifier.settle_async(valid_payload, server_requirement=server_req)
    assert net_res.success is False
    assert net_res.error_code == PayGateErrorCode.UNSUPPORTED_NETWORK
    rpc.simulate_transaction.assert_not_called()

    # 5. Policy rejection (expired ledger) skips simulation & submission
    rpc.get_network.return_value = Network.TESTNET_NETWORK_PASSPHRASE
    expired_res = await verifier.settle_async(
        valid_payload, current_ledger=500_050, server_requirement=server_req
    )
    assert expired_res.success is False
    assert expired_res.error_code == PayGateErrorCode.EXPIRED_AUTHORIZATION
    rpc.simulate_transaction.assert_not_called()


@pytest.mark.asyncio
async def test_async_settlement_simulation_prep_submit_and_onchain_failures() -> None:
    """Verify simulation failure, prep failure, submission rejection, and on-chain FAILED."""
    payer_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    req = _make_requirement(scheme="exact", amount="500000")

    # 1. Simulation failure -> send_transaction not called
    sim_fail_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)
    sim_fail_rpc.simulate_transaction.return_value = SimulationResult(
        latest_ledger=500_000, error="HostError: Contract trap"
    )
    verifier = ExactVerifier(rpc_client=sim_fail_rpc, sponsor_keypair=sponsor_kp)
    res1 = await verifier.settle_async(_make_signed_payload(payer_kp, req), server_requirement=req)
    assert res1.success is False
    assert res1.error_code == PayGateErrorCode.SETTLEMENT_FAILURE
    sim_fail_rpc.send_transaction.assert_not_called()

    # 2. Preparation failure -> send_transaction not called
    prep_fail_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)
    prep_fail_rpc.prepare_transaction.side_effect = PaygateProtocolError(
        PayGateErrorCode.SETTLEMENT_FAILURE, "prep failed"
    )
    verifier2 = ExactVerifier(rpc_client=prep_fail_rpc, sponsor_keypair=sponsor_kp)
    res2 = await verifier2.settle_async(_make_signed_payload(payer_kp, req), server_requirement=req)
    assert res2.success is False
    prep_fail_rpc.send_transaction.assert_not_called()

    # 3. Submission ERROR
    err_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)
    err_rpc.send_transaction.side_effect = None
    err_rpc.send_transaction.return_value = SendTransactionResult(
        status=SorobanSendStatus.ERROR, latest_ledger=500_001, error_result_xdr="BAD_AUTH"
    )
    verifier3 = ExactVerifier(rpc_client=err_rpc, sponsor_keypair=sponsor_kp)
    res3 = await verifier3.settle_async(_make_signed_payload(payer_kp, req), server_requirement=req)
    assert res3.success is False
    err_rpc.get_transaction.assert_not_called()

    # 4. On-chain FAILED
    fail_tx_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)

    async def _failed_get_tx(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.FAILED,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
        )

    fail_tx_rpc.get_transaction.side_effect = _failed_get_tx
    verifier4 = ExactVerifier(rpc_client=fail_tx_rpc, sponsor_keypair=sponsor_kp)
    res4 = await verifier4.settle_async(_make_signed_payload(payer_kp, req), server_requirement=req)
    assert res4.success is False
    assert res4.error_code == PayGateErrorCode.SETTLEMENT_FAILURE


@pytest.mark.asyncio
async def test_timeout_not_found_pending_rpc_unavailable_and_idempotency() -> None:
    """Verify timeout -> lookup, NOT_FOUND reconciliation, pending -> confirmed, and concurrency."""
    payer_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    req = _make_requirement(scheme="exact", amount="500000")

    # 1. Submission timeout -> immediately looks up preserved tx_hash -> SUCCESS
    timeout_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)
    timeout_rpc.send_transaction.side_effect = PaygateProtocolError(
        PayGateErrorCode.SETTLEMENT_FAILURE, "send timeout"
    )
    verifier = ExactVerifier(rpc_client=timeout_rpc, sponsor_keypair=sponsor_kp)
    p1 = _make_signed_payload(payer_kp, req)
    res_timeout_ok = await verifier.settle_async(p1, server_requirement=req)
    assert res_timeout_ok.success is True
    assert res_timeout_ok.transaction_hash is not None
    timeout_rpc.get_transaction.assert_awaited_once()

    # 2. Timeout -> NOT_FOUND (pending), then RPC unavailable, then retry confirms WITHOUT resend
    reconcile_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)
    reconcile_rpc.send_transaction.side_effect = PaygateProtocolError(
        PayGateErrorCode.SETTLEMENT_FAILURE, "send timeout"
    )
    reconcile_rpc.get_transaction.side_effect = None

    async def _not_found(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.NOT_FOUND,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
        )

    reconcile_rpc.get_transaction.side_effect = _not_found
    verifier2 = ExactVerifier(
        rpc_client=reconcile_rpc, sponsor_keypair=sponsor_kp, max_confirmation_polls=2
    )
    p2 = _make_signed_payload(payer_kp, req)
    pending_res = await verifier2.settle_async(p2, server_requirement=req)
    assert pending_res.success is False
    assert pending_res.transaction_hash is not None
    preserved_hash = pending_res.transaction_hash

    # RPC unavailable during confirmation retry -> preserves hash, never resubmits
    reconcile_rpc.get_transaction.side_effect = PaygateProtocolError(
        PayGateErrorCode.SETTLEMENT_FAILURE, "rpc down"
    )
    unavail_res = await verifier2.settle_async(p2, server_requirement=req)
    assert unavail_res.success is False
    assert unavail_res.transaction_hash == preserved_hash
    assert reconcile_rpc.send_transaction.call_count == 1

    # Next retry -> NOT_FOUND then SUCCESS -> confirmed without second send_transaction
    poll_calls = {"count": 0}

    async def _pending_then_ok(tx_hash: str) -> TransactionStatusResult:
        poll_calls["count"] += 1
        if poll_calls["count"] == 1:
            return TransactionStatusResult(
                status=SorobanTransactionStatus.NOT_FOUND,
                transaction_hash=tx_hash,
                latest_ledger=500_003,
            )
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_004,
            ledger=500_004,
            contract_events_xdr=[
                [
                    _make_contract_transfer_event_xdr(
                        TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 500_000
                    )
                ]
            ],
        )

    reconcile_rpc.get_transaction.side_effect = _pending_then_ok
    final_res = await verifier2.settle_async(p2, server_requirement=req)
    assert final_res.success is True
    assert final_res.transaction_hash == preserved_hash
    assert reconcile_rpc.send_transaction.call_count == 1

    # 3. Repeated idempotency key returns cached result with 0 extra RPC calls
    cached_res = await verifier2.settle_async(p2, server_requirement=req)
    assert cached_res == final_res
    assert reconcile_rpc.send_transaction.call_count == 1

    # 4. Concurrent duplicate requests coalesce on per-fingerprint lock (1 submission)
    conc_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)
    conc_verifier = ExactVerifier(rpc_client=conc_rpc, sponsor_keypair=sponsor_kp)
    p3 = _make_signed_payload(payer_kp, req)
    r_a, r_b = await asyncio.gather(
        conc_verifier.settle_async(p3, server_requirement=req),
        conc_verifier.settle_async(p3, server_requirement=req),
    )
    assert r_a.success is True and r_b.success is True
    assert r_a.transaction_hash == r_b.transaction_hash
    assert conc_rpc.send_transaction.call_count == 1


def _make_system_diag_event_xdr() -> str:
    contract_event = sx.ContractEvent(
        ext=sx.ExtensionPoint(0),
        contract_id=None,
        type=sx.ContractEventType.DIAGNOSTIC,
        body=sx.ContractEventBody(
            v=0,
            v0=sx.ContractEventV0(
                topics=[scval.to_symbol("fn_call")],
                data=scval.to_void(),
            ),
        ),
    )
    return sx.DiagnosticEvent(in_successful_contract_call=True, event=contract_event).to_xdr()


def _make_unrelated_contract_event_xdr(contract_id: str, topic_name: str = "policy_ok") -> str:
    contract_hash = sx.ContractID(sx.Hash(StrKey.decode_contract(contract_id)))
    contract_event = sx.ContractEvent(
        ext=sx.ExtensionPoint(0),
        contract_id=contract_hash,
        type=sx.ContractEventType.CONTRACT,
        body=sx.ContractEventBody(
            v=0,
            v0=sx.ContractEventV0(
                topics=[scval.to_symbol(topic_name)],
                data=scval.to_uint64(1),
            ),
        ),
    )
    return sx.DiagnosticEvent(in_successful_contract_call=True, event=contract_event).to_xdr()


@pytest.mark.asyncio
async def test_simulation_event_validation_fail_closed_and_unrelated_events() -> None:
    """HIGH-001: Empty, malformed, or missing-transfer events fail closed; unrelated+transfer ok."""
    payer_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    req = _make_requirement(scheme="exact", amount="500000")

    # 1. Empty simulation events -> fail closed, no submission
    empty_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)
    empty_rpc.simulate_transaction.return_value = SimulationResult(
        latest_ledger=500_000,
        transaction_data="AAAA_SIM_DATA",
        min_resource_fee=40_000,
        events=[],
    )
    v_empty = ExactVerifier(rpc_client=empty_rpc, sponsor_keypair=sponsor_kp)
    res_empty = await v_empty.settle_async(
        _make_signed_payload(payer_kp, req), server_requirement=req
    )
    assert res_empty.success is False
    assert res_empty.error_code == PayGateErrorCode.INVALID_PAYLOAD
    empty_rpc.send_transaction.assert_not_called()

    # 2. Malformed diagnostic event XDR -> fail closed, no submission
    bad_xdr_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)
    bad_xdr_rpc.simulate_transaction.return_value = SimulationResult(
        latest_ledger=500_000,
        transaction_data="AAAA_SIM_DATA",
        min_resource_fee=40_000,
        events=["not-valid-base64-xdr"],
    )
    v_bad = ExactVerifier(rpc_client=bad_xdr_rpc, sponsor_keypair=sponsor_kp)
    res_bad = await v_bad.settle_async(_make_signed_payload(payer_kp, req), server_requirement=req)
    assert res_bad.success is False
    assert res_bad.error_code == PayGateErrorCode.SETTLEMENT_FAILURE
    bad_xdr_rpc.send_transaction.assert_not_called()

    # 3. Valid DIAGNOSTIC event only (no SEP-41 transfer evidence) -> fail closed
    diag_only_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key)
    diag_only_rpc.simulate_transaction.return_value = SimulationResult(
        latest_ledger=500_000,
        transaction_data="AAAA_SIM_DATA",
        min_resource_fee=40_000,
        events=[_make_system_diag_event_xdr()],
    )
    v_diag = ExactVerifier(rpc_client=diag_only_rpc, sponsor_keypair=sponsor_kp)
    res_diag = await v_diag.settle_async(
        _make_signed_payload(payer_kp, req), server_requirement=req
    )
    assert res_diag.success is False
    assert res_diag.error_code == PayGateErrorCode.INVALID_PAYLOAD
    diag_only_rpc.send_transaction.assert_not_called()

    # 4. Valid unrelated contract + diagnostic events alongside valid SEP-41 transfer -> succeeds
    ok_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    ok_rpc.simulate_transaction.return_value = SimulationResult(
        latest_ledger=500_000,
        transaction_data="AAAA_SIM_DATA",
        min_resource_fee=40_000,
        events=[
            _make_system_diag_event_xdr(),
            _make_unrelated_contract_event_xdr(OTHER_CONTRACT, "policy_ok"),
            _make_diag_transfer_event_xdr(
                TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 500_000
            ),
        ],
    )
    v_ok = ExactVerifier(rpc_client=ok_rpc, sponsor_keypair=sponsor_kp)
    res_ok = await v_ok.settle_async(_make_signed_payload(payer_kp, req), server_requirement=req)
    assert res_ok.success is True
    ok_rpc.send_transaction.assert_awaited_once()

    # 5. Anti-drain: rogue secondary transfer event -> rejected
    drain_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    drain_rpc.simulate_transaction.return_value = SimulationResult(
        latest_ledger=500_000,
        transaction_data="AAAA_SIM_DATA",
        min_resource_fee=40_000,
        events=[
            _make_diag_transfer_event_xdr(
                TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 500_000
            ),
            _make_diag_transfer_event_xdr(
                TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 100
            ),
        ],
    )
    v_drain = ExactVerifier(rpc_client=drain_rpc, sponsor_keypair=sponsor_kp)
    res_drain = await v_drain.settle_async(
        _make_signed_payload(payer_kp, req), server_requirement=req
    )
    assert res_drain.success is False
    drain_rpc.send_transaction.assert_not_called()


@pytest.mark.asyncio
async def test_upto_amount_boundaries_and_unsponsored_mode() -> None:
    """HIGH-002: Upto underpayment/overpayment/min/ceiling in sponsored & unsponsored modes."""
    payer_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    upto_req = _make_requirement(scheme="upto", amount="1000000")

    # 1. Sponsored upto underpayment in simulation event (100_000 < settled 350_000) -> rejected
    under_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=100_000)
    v_under = UptoVerifier(rpc_client=under_rpc, sponsor_keypair=sponsor_kp)
    res_under = await v_under.settle_async(
        _make_signed_payload(payer_kp, upto_req),
        requested_amount="350000",
        server_requirement=upto_req,
        min_amount="100000",
    )
    assert res_under.success is False
    assert res_under.error_code == PayGateErrorCode.AMOUNT_MISMATCH
    under_rpc.send_transaction.assert_not_called()

    # 2. Sponsored upto overpayment in simulation event (500_000 > settled 350_000) -> rejected
    over_evt_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    v_over = UptoVerifier(rpc_client=over_evt_rpc, sponsor_keypair=sponsor_kp)
    res_over_evt = await v_over.settle_async(
        _make_signed_payload(payer_kp, upto_req),
        requested_amount="350000",
        server_requirement=upto_req,
    )
    assert res_over_evt.success is False
    assert res_over_evt.error_code == PayGateErrorCode.AMOUNT_MISMATCH
    over_evt_rpc.send_transaction.assert_not_called()

    # 3. Minimum boundary (100_000 == min_amount succeeds; 99_999 fails)
    min_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=100_000)
    v_min = UptoVerifier(rpc_client=min_rpc, sponsor_keypair=sponsor_kp)
    res_min_ok = await v_min.settle_async(
        _make_signed_payload(payer_kp, upto_req),
        requested_amount="100000",
        server_requirement=upto_req,
        min_amount="100000",
    )
    assert res_min_ok.success is True
    assert res_min_ok.settled_amount == "100000"

    res_min_fail = await v_min.settle_async(
        _make_signed_payload(payer_kp, upto_req, ledger=500_001),
        requested_amount="99999",
        server_requirement=upto_req,
        min_amount="100000",
    )
    assert res_min_fail.success is False
    assert res_min_fail.error_code == PayGateErrorCode.AMOUNT_MISMATCH

    # 4. Ceiling boundary (1_000_000 == ceiling succeeds; 1_000_001 fails)
    ceil_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=1_000_000)
    v_ceil = UptoVerifier(rpc_client=ceil_rpc, sponsor_keypair=sponsor_kp)
    res_ceil_ok = await v_ceil.settle_async(
        _make_signed_payload(payer_kp, upto_req),
        requested_amount="1000000",
        server_requirement=upto_req,
    )
    assert res_ceil_ok.success is True
    res_ceil_fail = await v_ceil.settle_async(
        _make_signed_payload(payer_kp, upto_req, ledger=500_001),
        requested_amount="1000001",
        server_requirement=upto_req,
    )
    assert res_ceil_fail.success is False
    assert res_ceil_fail.error_code == PayGateErrorCode.EXCEEDS_MAX_UPTO

    # 5. Unsponsored Exact & Upto (and unsponsored upto underpayment rejected before simulation)
    unspons_exact_req = _make_requirement(scheme="exact", amount="500000", sponsored=False)
    unspons_exact_payload = _make_signed_payload(payer_kp, unspons_exact_req)
    unspons_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    v_unspons_exact = ExactVerifier(rpc_client=unspons_rpc)
    res_unspons_exact = await v_unspons_exact.settle_async(
        unspons_exact_payload, server_requirement=unspons_exact_req
    )
    assert res_unspons_exact.success is True
    assert res_unspons_exact.settled_amount == "500000"
    unspons_rpc.prepare_transaction.assert_not_called()

    # Unsponsored upto: client signed 1000000 (ceiling), settled_amount 350000 -> rejected
    unspons_upto_req = _make_requirement(scheme="upto", amount="1000000", sponsored=False)
    unspons_upto_payload = _make_signed_payload(payer_kp, unspons_upto_req)
    unspons_upto_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=350_000)
    v_unspons_upto = UptoVerifier(rpc_client=unspons_upto_rpc)
    res_unspons_mismatch = await v_unspons_upto.settle_async(
        unspons_upto_payload, requested_amount="350000", server_requirement=unspons_upto_req
    )
    assert res_unspons_mismatch.success is False
    assert res_unspons_mismatch.error_code == PayGateErrorCode.AMOUNT_MISMATCH
    unspons_upto_rpc.simulate_transaction.assert_not_called()


@pytest.mark.asyncio
async def test_cache_and_pending_validation_try_again_duplicate_and_stale_pending() -> None:
    """MEDIUM: cache/pending requirement checks, TRY_AGAIN_LATER, DUPLICATE, stale NOT_FOUND."""
    payer_kp = Keypair.random()
    other_kp = Keypair.random()
    sponsor_kp = Keypair.random()

    # 1. Cache-hit parameter mismatch (changed server_requirement rejected)
    req1 = _make_requirement(scheme="exact", amount="500000")
    p1 = _make_signed_payload(payer_kp, req1)
    rpc1 = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    v1 = ExactVerifier(rpc_client=rpc1, sponsor_keypair=sponsor_kp)
    assert (await v1.settle_async(p1, server_requirement=req1)).success is True

    changed_dest_req = _make_requirement(
        scheme="exact", amount="500000", pay_to=other_kp.public_key
    )
    res_changed_dest = await v1.settle_async(p1, server_requirement=changed_dest_req)
    assert res_changed_dest.success is False
    assert res_changed_dest.error_code == PayGateErrorCode.INVALID_ADDRESS

    changed_amt_req = _make_requirement(scheme="exact", amount="999999")
    res_changed_amt = await v1.settle_async(p1, server_requirement=changed_amt_req)
    assert res_changed_amt.success is False
    assert res_changed_amt.error_code == PayGateErrorCode.AMOUNT_MISMATCH

    # 2. Upto pending-hash requested_amount mismatch
    upto_req = _make_requirement(scheme="upto", amount="1000000")
    p_upto = _make_signed_payload(payer_kp, upto_req)
    pending_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=350_000)
    pending_rpc.get_transaction.side_effect = None
    pending_rpc.get_transaction.return_value = TransactionStatusResult(
        status=SorobanTransactionStatus.NOT_FOUND,
        transaction_hash="0" * 64,
        latest_ledger=500_005,
    )
    v_upto = UptoVerifier(
        rpc_client=pending_rpc, sponsor_keypair=sponsor_kp, max_confirmation_polls=1
    )
    res_pend = await v_upto.settle_async(
        p_upto, requested_amount="350000", server_requirement=upto_req
    )
    assert res_pend.success is False
    assert res_pend.transaction_hash is not None

    res_pend_mismatch = await v_upto.settle_async(
        p_upto, requested_amount="400000", server_requirement=upto_req
    )
    assert res_pend_mismatch.success is False
    assert res_pend_mismatch.error_code == PayGateErrorCode.INVALID_PAYLOAD
    assert pending_rpc.send_transaction.call_count == 1

    # 3. TRY_AGAIN_LATER preserves tx_hash, checks get_transaction, and never resubmits
    tal_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    tal_rpc.send_transaction.side_effect = None
    tal_rpc.send_transaction.return_value = SendTransactionResult(
        status=SorobanSendStatus.TRY_AGAIN_LATER,
        latest_ledger=500_001,
    )

    async def _tal_not_found(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.NOT_FOUND,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
        )

    tal_rpc.get_transaction.side_effect = _tal_not_found
    v_tal = ExactVerifier(rpc_client=tal_rpc, sponsor_keypair=sponsor_kp, max_confirmation_polls=1)
    p_tal = _make_signed_payload(payer_kp, req1)
    res_tal_1 = await v_tal.settle_async(p_tal, server_requirement=req1)
    assert res_tal_1.success is False
    assert res_tal_1.transaction_hash is not None

    async def _tal_ok(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_003,
            ledger=500_003,
            contract_events_xdr=[
                [
                    _make_contract_transfer_event_xdr(
                        TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 500_000
                    )
                ]
            ],
        )

    tal_rpc.get_transaction.side_effect = _tal_ok
    res_tal_2 = await v_tal.settle_async(p_tal, server_requirement=req1)
    assert res_tal_2.success is True
    assert res_tal_2.transaction_hash == res_tal_1.transaction_hash
    assert tal_rpc.send_transaction.call_count == 1

    # 4. DUPLICATE status polls get_transaction and confirms
    dup_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)

    async def _send_dup(envelope_xdr: str) -> SendTransactionResult:
        env = TransactionBuilder.from_xdr(envelope_xdr, Network.TESTNET_NETWORK_PASSPHRASE)
        return SendTransactionResult(
            status=SorobanSendStatus.DUPLICATE,
            transaction_hash=env.hash().hex(),
            latest_ledger=500_001,
        )

    dup_rpc.send_transaction.side_effect = _send_dup
    v_dup = ExactVerifier(rpc_client=dup_rpc, sponsor_keypair=sponsor_kp)
    res_dup = await v_dup.settle_async(
        _make_signed_payload(payer_kp, req1), server_requirement=req1
    )
    assert res_dup.success is True
    dup_rpc.get_transaction.assert_awaited_once()

    # 5. Stale pending hash: NOT_FOUND past expiration_ledger retires pending entry
    stale_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)

    async def _expired_not_found(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.NOT_FOUND,
            transaction_hash=tx_hash,
            latest_ledger=500_100,
        )

    stale_rpc.get_transaction.side_effect = _expired_not_found
    v_stale = ExactVerifier(
        rpc_client=stale_rpc, sponsor_keypair=sponsor_kp, max_confirmation_polls=1
    )
    p_stale = _make_signed_payload(payer_kp, req1)
    res_stale = await v_stale.settle_async(p_stale, server_requirement=req1)
    assert res_stale.success is False
    assert res_stale.error_code == PayGateErrorCode.EXPIRED_AUTHORIZATION
    assert not v_stale._pending_tx_hashes


@pytest.mark.asyncio
async def test_concurrent_same_nonce_and_task_cancellations() -> None:
    """Concurrent same nonce_replay_key serializes; cancellations preserve pending tx_hash."""
    payer_kp = Keypair.random()
    other_kp = Keypair.random()
    sponsor_kp = Keypair.random()

    # 1. Concurrent different payloads sharing nonce_replay_key (same payer, network, ledger, exp)
    req_a = _make_requirement(scheme="exact", amount="500000")
    req_b = _make_requirement(scheme="exact", amount="500000", pay_to=other_kp.public_key)
    p_a = _make_signed_payload(payer_kp, req_a, ledger=500_000)
    p_b = _make_signed_payload(payer_kp, req_b, ledger=500_000)
    # Use a shared mock RPC that accepts req_a's recipient
    shared_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    v_conc = ExactVerifier(rpc_client=shared_rpc, sponsor_keypair=sponsor_kp)

    res_a, res_b = await asyncio.gather(
        v_conc.settle_async(p_a, server_requirement=req_a),
        v_conc.settle_async(p_b, server_requirement=req_b),
    )
    assert res_a.success is True
    assert res_b.success is False
    assert res_b.error_code == PayGateErrorCode.INVALID_PAYLOAD
    assert "nonce replay" in (res_b.error_reason or "").lower()
    assert shared_rpc.send_transaction.call_count == 1

    # 2. Cancellation during send_transaction preserves tx_hash; retry confirms without resend
    cancel_send_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    cancel_send_rpc.send_transaction.side_effect = asyncio.CancelledError()
    v_cs = ExactVerifier(rpc_client=cancel_send_rpc, sponsor_keypair=sponsor_kp)
    p_cs = _make_signed_payload(payer_kp, req_a)

    with pytest.raises(asyncio.CancelledError):
        await v_cs.settle_async(p_cs, server_requirement=req_a)

    res_cs_retry = await v_cs.settle_async(p_cs, server_requirement=req_a)
    assert res_cs_retry.success is True
    assert cancel_send_rpc.send_transaction.call_count == 1
    cancel_send_rpc.get_transaction.assert_awaited_once()

    # 3. Cancellation during _poll_confirmation preserves tx_hash; retry confirms without resend
    cancel_poll_rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    cancel_poll_rpc.get_transaction.side_effect = asyncio.CancelledError()
    v_cp = ExactVerifier(rpc_client=cancel_poll_rpc, sponsor_keypair=sponsor_kp)
    p_cp = _make_signed_payload(payer_kp, req_a)

    with pytest.raises(asyncio.CancelledError):
        await v_cp.settle_async(p_cp, server_requirement=req_a)

    async def _ok_after_cancel(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            contract_events_xdr=[
                [
                    _make_contract_transfer_event_xdr(
                        TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 500_000
                    )
                ]
            ],
        )

    cancel_poll_rpc.get_transaction.side_effect = _ok_after_cancel
    res_cp_retry = await v_cp.settle_async(p_cp, server_requirement=req_a)
    assert res_cp_retry.success is True
    assert cancel_poll_rpc.send_transaction.call_count == 1


def _make_result_meta_xdr(contract_id: str, payer: str, pay_to: str, amount: int) -> str:
    contract_evt = sx.ContractEvent.from_xdr(
        _make_contract_transfer_event_xdr(contract_id, payer, pay_to, amount)
    )
    soroban_meta = sx.SorobanTransactionMeta(
        ext=sx.SorobanTransactionMetaExt(v=0),
        events=[contract_evt],
        return_value=sx.SCVal(sx.SCValType.SCV_VOID),
        diagnostic_events=[],
    )
    v3_meta = sx.TransactionMetaV3(
        ext=sx.ExtensionPoint(v=0),
        tx_changes_before=sx.LedgerEntryChanges([]),
        operations=[],
        tx_changes_after=sx.LedgerEntryChanges([]),
        soroban_meta=soroban_meta,
    )
    return sx.TransactionMeta(v=3, v3=v3_meta).to_xdr()


@pytest.mark.asyncio
async def test_confirmed_ledger_event_verification_and_outbox_parity() -> None:
    """S2-07 Task 1/4: Confirmed event checks in both BaseStellarVerifier and OutboxManager."""
    from stellar_paygate import OutboxSettlementState, SettlementOutboxManager

    payer_kp = Keypair.random()
    other_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    req = _make_requirement(scheme="exact", amount="500000")

    valid_evt = _make_contract_transfer_event_xdr(
        TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 500_000
    )

    # Helper to run a single-shot settlement with a custom TransactionStatusResult factory
    async def _run_with_tx_status(
        status_factory: Any,
        use_outbox: bool = False,
    ) -> Any:
        rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
        rpc.get_transaction.side_effect = status_factory
        payload = _make_signed_payload(payer_kp, req)
        if use_outbox:
            outbox = SettlementOutboxManager(rpc_client=rpc, sponsor_keypair=sponsor_kp)
            res = await outbox.settle_async(payload, server_requirement=req)
            entry = outbox.get_entry(
                __import__("stellar_paygate").compute_payload_fingerprint(payload)
            )
            return res, entry
        verifier = ExactVerifier(rpc_client=rpc, sponsor_keypair=sponsor_kp)
        return await verifier.settle_async(payload, server_requirement=req), None

    # 1. Wrong transaction hash
    async def _wrong_hash(tx_hash: str) -> TransactionStatusResult:
        wrong = ("a" if tx_hash[0] != "a" else "b") + tx_hash[1:]
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=wrong,
            latest_ledger=500_002,
            ledger=500_002,
            contract_events_xdr=[[valid_evt]],
        )

    r_hash, _ = await _run_with_tx_status(_wrong_hash)
    assert r_hash.success is False
    assert r_hash.error_code == PayGateErrorCode.SETTLEMENT_FAILURE

    # 2. Wrong ledger (exceeds expiration)
    async def _wrong_ledger(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_100,
            ledger=500_100,
            contract_events_xdr=[[valid_evt]],
        )

    r_ledger, _ = await _run_with_tx_status(_wrong_ledger)
    assert r_ledger.success is False
    assert r_ledger.error_code == PayGateErrorCode.EXPIRED_AUTHORIZATION

    # 3. Wrong contract / payer / recipient / amount
    bad_evts = [
        (
            _make_contract_transfer_event_xdr(
                OTHER_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 500_000
            ),
            PayGateErrorCode.INVALID_PAYLOAD,
        ),
        (
            _make_contract_transfer_event_xdr(
                TEST_ASSET_CONTRACT, other_kp.public_key, TEST_MERCHANT, 500_000
            ),
            PayGateErrorCode.INVALID_ADDRESS,
        ),
        (
            _make_contract_transfer_event_xdr(
                TEST_ASSET_CONTRACT, payer_kp.public_key, other_kp.public_key, 500_000
            ),
            PayGateErrorCode.INVALID_ADDRESS,
        ),
        (
            _make_contract_transfer_event_xdr(
                TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 499_999
            ),
            PayGateErrorCode.AMOUNT_MISMATCH,
        ),
    ]
    for bad_evt, expected_code in bad_evts:

        async def _bad_evt_tx(tx_hash: str, evt: str = bad_evt) -> TransactionStatusResult:
            return TransactionStatusResult(
                status=SorobanTransactionStatus.SUCCESS,
                transaction_hash=tx_hash,
                latest_ledger=500_002,
                ledger=500_002,
                contract_events_xdr=[[evt]],
            )

        r_bad, _ = await _run_with_tx_status(_bad_evt_tx)
        assert r_bad.success is False
        assert r_bad.error_code == expected_code

    # 4. Missing transfer event (no metadata) & multiple contradictory transfer events
    async def _missing_meta(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
        )

    r_miss, entry_miss = await _run_with_tx_status(_missing_meta, use_outbox=True)
    assert r_miss.success is False
    assert entry_miss is not None and entry_miss.state == OutboxSettlementState.DLQ

    async def _multi_evt(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            contract_events_xdr=[[valid_evt, valid_evt]],
        )

    r_multi, _ = await _run_with_tx_status(_multi_evt)
    assert r_multi.success is False
    assert r_multi.error_code == PayGateErrorCode.INVALID_PAYLOAD

    # 5. Malformed contract-event XDR
    async def _malformed_evt(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            contract_events_xdr=[["not-valid-base64-xdr"]],
        )

    r_mal, entry_mal = await _run_with_tx_status(_malformed_evt, use_outbox=True)
    assert r_mal.success is False
    assert r_mal.error_code == PayGateErrorCode.SETTLEMENT_FAILURE
    assert entry_mal is not None and entry_mal.state == OutboxSettlementState.DLQ

    # 6. result_meta_xdr fallback succeeds in both BaseStellarVerifier and OutboxManager
    meta_xdr = _make_result_meta_xdr(
        TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 500_000
    )

    async def _meta_fallback(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            result_meta_xdr=meta_xdr,
        )

    r_meta_v, _ = await _run_with_tx_status(_meta_fallback, use_outbox=False)
    assert r_meta_v.success is True
    r_meta_o, entry_meta_o = await _run_with_tx_status(_meta_fallback, use_outbox=True)
    assert r_meta_o.success is True
    assert entry_meta_o is not None and entry_meta_o.state == OutboxSettlementState.SETTLED

    # 7. Network mismatch via confirmed envelope_xdr
    wrong_net_env = (
        TransactionBuilder(
            source_account=__import__("stellar_sdk").Account(sponsor_kp.public_key, 1),
            network_passphrase=Network.PUBLIC_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_invoke_contract_function_op(
            contract_id=TEST_ASSET_CONTRACT,
            function_name="transfer",
            parameters=[
                scval.to_address(payer_kp.public_key),
                scval.to_address(TEST_MERCHANT),
                scval.to_int128(500_000),
            ],
        )
        .set_timeout(30)
        .build()
    ).to_xdr()

    async def _wrong_net_env(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            envelope_xdr=wrong_net_env,
            contract_events_xdr=[[valid_evt]],
        )

    r_net, _ = await _run_with_tx_status(_wrong_net_env)
    assert r_net.success is False
    assert r_net.error_code == PayGateErrorCode.UNSUPPORTED_NETWORK


@pytest.mark.asyncio
async def test_upto_authorization_limitation_documented() -> None:
    """S2-07 Task 2: Standard SEP-41 auth binds exact amount; actual == auth vs actual < auth."""
    payer_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    upto_req = _make_requirement(scheme="upto", amount="1000000")

    # 1. actual == authorized (1_000_000): auth entry root_invocation matches InvokeHostFunction
    payload_eq = _make_signed_payload(payer_kp, upto_req)
    auth_eq = sx.SorobanAuthorizationEntry.from_xdr(
        payload_eq.payload.authorization_entry_xdr or ""
    )
    assert auth_eq.root_invocation.function.contract_fn is not None
    auth_amt_eq = scval.from_int128(auth_eq.root_invocation.function.contract_fn.args[2])
    assert auth_amt_eq == 1_000_000

    rpc_eq = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=1_000_000)
    v_upto = UptoVerifier(rpc_client=rpc_eq, sponsor_keypair=sponsor_kp)
    res_eq = await v_upto.settle_async(
        payload_eq, requested_amount="1000000", server_requirement=upto_req
    )
    assert res_eq.success is True
    assert res_eq.settled_amount == "1000000"

    # 2. actual < authorized (350_000 < 1_000_000): standard SEP-41 auth still binds 1_000_000
    # Offline mocked RPC accepts it, but live Soroban host requires approve/transfer_from or
    # custom metered ABI when actual < authorized.
    payload_lt = _make_signed_payload(payer_kp, upto_req, ledger=500_001)
    auth_lt = sx.SorobanAuthorizationEntry.from_xdr(
        payload_lt.payload.authorization_entry_xdr or ""
    )
    assert auth_lt.root_invocation.function.contract_fn is not None
    assert scval.from_int128(auth_lt.root_invocation.function.contract_fn.args[2]) == 1_000_000

    rpc_lt = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=350_000)
    res_lt = await v_upto.settle_async(
        payload_lt,
        requested_amount="350000",
        server_requirement=upto_req,
        min_amount="100000",
        rpc_client=rpc_lt,
    )
    assert res_lt.success is True
    assert res_lt.settled_amount == "350000"


def _make_result_meta_v4_xdr(operations_events: list[list[sx.ContractEvent]]) -> str:
    ops = [
        sx.OperationMetaV2(
            ext=sx.ExtensionPoint(0),
            changes=sx.LedgerEntryChanges([]),
            events=op_events,
        )
        for op_events in operations_events
    ]
    meta_v4 = sx.TransactionMetaV4(
        ext=sx.ExtensionPoint(0),
        tx_changes_before=sx.LedgerEntryChanges([]),
        operations=ops,
        tx_changes_after=sx.LedgerEntryChanges([]),
        soroban_meta=sx.SorobanTransactionMetaV2(
            ext=sx.SorobanTransactionMetaExt(0),
            return_value=None,
        ),
        events=[],
        diagnostic_events=[],
    )
    return sx.TransactionMeta(v=4, v4=meta_v4).to_xdr()


@pytest.mark.asyncio
async def test_transaction_meta_v4_and_event_fallback_remediation() -> None:
    """S2-07 remediation: V4 operations[*].events, [[]] fallback, and diagnostic non-authority."""
    from stellar_paygate import OutboxSettlementState, SettlementOutboxManager

    payer_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    req = _make_requirement(scheme="exact", amount="500000")

    valid_contract_evt = sx.ContractEvent.from_xdr(
        _make_contract_transfer_event_xdr(
            TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 500_000
        )
    )
    unrelated_contract_evt = sx.ContractEvent(
        ext=sx.ExtensionPoint(0),
        contract_id=sx.ContractID(sx.Hash(StrKey.decode_contract(OTHER_CONTRACT))),
        type=sx.ContractEventType.CONTRACT,
        body=sx.ContractEventBody(
            v=0,
            v0=sx.ContractEventV0(
                topics=[scval.to_symbol("policy_check")],
                data=scval.to_uint64(1),
            ),
        ),
    )

    async def _run(status_factory: Any, use_outbox: bool = False) -> tuple[Any, Any]:
        rpc = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
        rpc.get_transaction.side_effect = status_factory
        payload = _make_signed_payload(payer_kp, req)
        if use_outbox:
            outbox = SettlementOutboxManager(rpc_client=rpc, sponsor_keypair=sponsor_kp)
            res = await outbox.settle_async(payload, server_requirement=req)
            entry = outbox.get_entry(
                __import__("stellar_paygate").compute_payload_fingerprint(payload)
            )
            return res, entry
        verifier = ExactVerifier(rpc_client=rpc, sponsor_keypair=sponsor_kp)
        return await verifier.settle_async(payload, server_requirement=req), None

    # 1. Valid TransactionMetaV4 with multiple operations (op0 unrelated, op1 transfer)
    v4_xdr = _make_result_meta_v4_xdr([[unrelated_contract_evt], [valid_contract_evt]])

    async def _v4_multi_op(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            contract_events_xdr=[[]],  # empty nested list must fall through to result_meta_xdr
            result_meta_xdr=v4_xdr,
        )

    r_v4, _ = await _run(_v4_multi_op, use_outbox=False)
    assert r_v4.success is True
    assert r_v4.settled_amount == "500000"

    r_v4_outbox, entry_v4 = await _run(_v4_multi_op, use_outbox=True)
    assert r_v4_outbox.success is True
    assert entry_v4 is not None and entry_v4.state == OutboxSettlementState.SETTLED

    # 2. V4 with contradictory duplicate transfer events across operations fails closed
    v4_dup_xdr = _make_result_meta_v4_xdr([[valid_contract_evt], [valid_contract_evt]])

    async def _v4_dup(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            result_meta_xdr=v4_dup_xdr,
        )

    r_dup, _ = await _run(_v4_dup)
    assert r_dup.success is False
    assert r_dup.error_code == PayGateErrorCode.INVALID_PAYLOAD

    # 3. Diagnostic events alone (no contract_events_xdr and no result_meta_xdr) are rejected
    diag_only = _make_diag_transfer_event_xdr(
        TEST_ASSET_CONTRACT, payer_kp.public_key, TEST_MERCHANT, 500_000
    )

    async def _diag_only_tx(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            contract_events_xdr=[[]],
            diagnostic_events_xdr=[diag_only],
            result_meta_xdr=None,
        )

    r_diag, entry_diag = await _run(_diag_only_tx, use_outbox=True)
    assert r_diag.success is False
    assert r_diag.error_code == PayGateErrorCode.SETTLEMENT_FAILURE
    assert entry_diag is not None and entry_diag.state == OutboxSettlementState.DLQ

    # 4. Malformed result_meta_xdr fails closed
    async def _malformed_meta(tx_hash: str) -> TransactionStatusResult:
        return TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=tx_hash,
            latest_ledger=500_002,
            ledger=500_002,
            result_meta_xdr="not-valid-meta-xdr",
        )

    r_bad_meta, _ = await _run(_malformed_meta)
    assert r_bad_meta.success is False
    assert r_bad_meta.error_code == PayGateErrorCode.SETTLEMENT_FAILURE


@pytest.mark.asyncio
async def test_send_transaction_hash_integrity_and_reconciliation() -> None:
    """S2-07 remediation: preserve local hash, accept case-insensitive match, reconcile mismatch."""
    from stellar_paygate import (
        OutboxSettlementState,
        SettlementOutboxManager,
        compute_payload_fingerprint,
    )

    payer_kp = Keypair.random()
    sponsor_kp = Keypair.random()
    req = _make_requirement(scheme="exact", amount="500000")

    # 1. Matching hash with uppercase casing succeeds
    rpc_upper = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)

    async def _send_upper(envelope_xdr: str) -> SendTransactionResult:
        env = TransactionBuilder.from_xdr(envelope_xdr, Network.TESTNET_NETWORK_PASSPHRASE)
        return SendTransactionResult(
            status=SorobanSendStatus.PENDING,
            transaction_hash=env.hash().hex().upper(),
            latest_ledger=500_001,
        )

    rpc_upper.send_transaction.side_effect = _send_upper
    verifier_upper = ExactVerifier(rpc_client=rpc_upper, sponsor_keypair=sponsor_kp)
    res_upper = await verifier_upper.settle_async(
        _make_signed_payload(payer_kp, req), server_requirement=req
    )
    assert res_upper.success is True

    # 2. Mismatched RPC hash in normal ExactVerifier path preserves local hash & reconciles
    rpc_mismatch = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    captured_local_hashes: list[str] = []

    async def _send_mismatch(envelope_xdr: str) -> SendTransactionResult:
        env = TransactionBuilder.from_xdr(envelope_xdr, Network.TESTNET_NETWORK_PASSPHRASE)
        local_hash = env.hash().hex()
        captured_local_hashes.append(local_hash)
        wrong_hash = ("0" if local_hash[0] != "0" else "1") + local_hash[1:]
        return SendTransactionResult(
            status=SorobanSendStatus.PENDING,
            transaction_hash=wrong_hash,
            latest_ledger=500_001,
        )

    rpc_mismatch.send_transaction.side_effect = _send_mismatch
    payload_norm = _make_signed_payload(payer_kp, req)
    verifier_norm = ExactVerifier(rpc_client=rpc_mismatch, sponsor_keypair=sponsor_kp)
    first_res = await verifier_norm.settle_async(payload_norm, server_requirement=req)
    assert first_res.success is False
    assert first_res.error_code == PayGateErrorCode.SETTLEMENT_FAILURE
    assert first_res.transaction_hash == captured_local_hashes[0]
    assert rpc_mismatch.send_transaction.await_count == 1
    assert rpc_mismatch.get_transaction.await_count == 0

    # Retry reconciles using preserved local hash without a second send_transaction
    retry_res = await verifier_norm.settle_async(payload_norm, server_requirement=req)
    assert retry_res.success is True
    assert retry_res.transaction_hash == captured_local_hashes[0]
    assert rpc_mismatch.send_transaction.await_count == 1
    rpc_mismatch.get_transaction.assert_awaited_once_with(captured_local_hashes[0])

    # 3. Mismatched RPC hash in SettlementOutboxManager preserves PENDING & reconciles
    rpc_outbox = _make_mock_rpc(sponsor_kp, payer_kp.public_key, amount=500_000)
    outbox_local_hashes: list[str] = []

    async def _send_mismatch_outbox(envelope_xdr: str) -> SendTransactionResult:
        env = TransactionBuilder.from_xdr(envelope_xdr, Network.TESTNET_NETWORK_PASSPHRASE)
        local_hash = env.hash().hex()
        outbox_local_hashes.append(local_hash)
        wrong_hash = ("f" if local_hash[0] != "f" else "e") + local_hash[1:]
        return SendTransactionResult(
            status=SorobanSendStatus.PENDING,
            transaction_hash=wrong_hash,
            latest_ledger=500_001,
        )

    rpc_outbox.send_transaction.side_effect = _send_mismatch_outbox
    payload_outbox = _make_signed_payload(payer_kp, req)
    fp = compute_payload_fingerprint(payload_outbox)
    outbox = SettlementOutboxManager(rpc_client=rpc_outbox, sponsor_keypair=sponsor_kp)

    outbox_first = await outbox.settle_async(payload_outbox, server_requirement=req)
    assert outbox_first.success is False
    assert outbox_first.error_code == PayGateErrorCode.SETTLEMENT_FAILURE
    assert outbox_first.transaction_hash == outbox_local_hashes[0]
    entry = outbox.get_entry(fp)
    assert entry is not None
    assert entry.state == OutboxSettlementState.PENDING
    assert entry.transaction_hash == outbox_local_hashes[0]
    assert rpc_outbox.send_transaction.await_count == 1

    outbox_retry = await outbox.settle_async(payload_outbox, server_requirement=req)
    assert outbox_retry.success is True
    assert outbox_retry.transaction_hash == outbox_local_hashes[0]
    entry_after = outbox.get_entry(fp)
    assert entry_after is not None and entry_after.state == OutboxSettlementState.SETTLED
    assert rpc_outbox.send_transaction.await_count == 1
    rpc_outbox.get_transaction.assert_awaited_once_with(outbox_local_hashes[0])
