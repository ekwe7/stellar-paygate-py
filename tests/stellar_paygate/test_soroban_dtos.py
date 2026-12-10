"""Unit tests for Stage 2 S2-01 Soroban payload fields and RPC result DTOs."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from stellar_paygate import (
    FeeMode,
    SendTransactionResult,
    SimulationResult,
    SorobanSendStatus,
    SorobanTransactionStatus,
    StellarPaymentPayloadData,
    TransactionStatusResult,
)

SAMPLE_PAYER = "GA5WV3TZVKBIDAXXNPOYWRJBXWLTAJW3JMK3ALCDKXUR6SOX4LTNADR6"
SAMPLE_TX_HASH = "a" * 64


def test_stellar_payment_payload_data_backward_compatibility_and_optional_fields() -> None:
    """Existing StellarPaymentPayloadData usage remains valid; new XDR/nonce fields round-trip."""
    legacy_payload = StellarPaymentPayloadData(
        payer=SAMPLE_PAYER,
        network="stellar:testnet",
        ledger=500_000,
        expiration_ledger=500_012,
        fee_mode=FeeMode.SPONSORED,
    )
    assert legacy_payload.authorization_entry_xdr is None
    assert legacy_payload.transaction_envelope_xdr is None
    assert legacy_payload.nonce is None

    sponsored_payload = StellarPaymentPayloadData.model_validate(
        {
            "payer": SAMPLE_PAYER,
            "network": "stellar:testnet",
            "ledger": 500_000,
            "expirationLedger": 500_012,
            "feeMode": "sponsored",
            "authorizationEntryXdr": "AAAAAQAAAA==",
            "nonce": "987654321",
        }
    )
    assert sponsored_payload.authorization_entry_xdr == "AAAAAQAAAA=="
    assert sponsored_payload.nonce == "987654321"
    dumped = sponsored_payload.model_dump(by_alias=True, exclude_none=True)
    assert dumped["authorizationEntryXdr"] == "AAAAAQAAAA=="
    assert dumped["nonce"] == "987654321"

    unsponsored_payload = StellarPaymentPayloadData(
        payer=SAMPLE_PAYER,
        network="stellar:testnet",
        ledger=500_000,
        expiration_ledger=500_012,
        fee_mode=FeeMode.UNSPONSORED,
        transaction_envelope_xdr="AAAAAgAAAA==",
    )
    assert unsponsored_payload.transaction_envelope_xdr == "AAAAAgAAAA=="


def test_stellar_payment_payload_data_rejects_ambiguous_or_blank_xdr_fields() -> None:
    """Reject simultaneous auth entry + tx envelope XDRs and blank optional strings."""
    with pytest.raises(ValidationError, match="mutually exclusive"):
        StellarPaymentPayloadData(
            payer=SAMPLE_PAYER,
            network="stellar:testnet",
            ledger=500_000,
            expiration_ledger=500_012,
            fee_mode=FeeMode.SPONSORED,
            authorization_entry_xdr="AAAAAQAAAA==",
            transaction_envelope_xdr="AAAAAgAAAA==",
        )

    for bad_kwargs in (
        {"authorization_entry_xdr": "   "},
        {"transaction_envelope_xdr": ""},
        {"nonce": "  \t "},
    ):
        with pytest.raises(ValidationError):
            StellarPaymentPayloadData(
                payer=SAMPLE_PAYER,
                network="stellar:testnet",
                ledger=500_000,
                expiration_ledger=500_012,
                fee_mode=FeeMode.SPONSORED,
                **bad_kwargs,
            )


def test_simulation_result_success_error_and_restore_states() -> None:
    """SimulationResult distinguishes valid simulation from RPC error or missing data."""
    ok_sim = SimulationResult(
        latest_ledger=500_010,
        transaction_data="AAAA...",
        min_resource_fee=42_000,
        events=["evt1"],
        results_xdr=["res1"],
    )
    assert ok_sim.is_success is True

    # Missing transaction_data or min_resource_fee never silently reports success
    incomplete_sim = SimulationResult(latest_ledger=500_010)
    assert incomplete_sim.is_success is False

    err_sim = SimulationResult(
        latest_ledger=500_010,
        transaction_data="AAAA...",
        min_resource_fee=42_000,
        error="HostError: Error(Contract, #1)",
    )
    assert err_sim.is_success is False

    restore_sim = SimulationResult(
        latest_ledger=500_010,
        transaction_data="AAAA...",
        min_resource_fee=42_000,
        restore_required=True,
    )
    assert restore_sim.is_success is False

    with pytest.raises(ValidationError):
        SimulationResult(latest_ledger=500_010, error="   ")
    with pytest.raises(ValidationError):
        SimulationResult(latest_ledger=500_010, min_resource_fee=-1)


def test_send_transaction_result_statuses_and_hash_validation() -> None:
    """SendTransactionResult validates 64-hex hash and never treats ERROR/TRY_AGAIN as accepted."""
    pending = SendTransactionResult(
        status=SorobanSendStatus.PENDING,
        transaction_hash=SAMPLE_TX_HASH.upper(),
        latest_ledger=500_011,
        latest_ledger_close_time=1700000000,
    )
    assert pending.is_accepted is True
    assert pending.transaction_hash == SAMPLE_TX_HASH

    duplicate = SendTransactionResult(
        status=SorobanSendStatus.DUPLICATE,
        transaction_hash=SAMPLE_TX_HASH,
        latest_ledger=500_011,
    )
    assert duplicate.is_accepted is True

    error_res = SendTransactionResult(
        status=SorobanSendStatus.ERROR,
        latest_ledger=500_011,
        error_result_xdr="AAAA...",
        diagnostic_events_xdr=["diag1"],
    )
    assert error_res.is_accepted is False

    try_again = SendTransactionResult(
        status=SorobanSendStatus.TRY_AGAIN_LATER,
        latest_ledger=500_011,
    )
    assert try_again.is_accepted is False

    with pytest.raises(ValidationError, match="requires a non-empty transaction_hash"):
        SendTransactionResult(status=SorobanSendStatus.PENDING, latest_ledger=500_011)

    with pytest.raises(ValidationError, match="64 hex characters"):
        SendTransactionResult(
            status=SorobanSendStatus.PENDING,
            transaction_hash="not_a_real_hash",
            latest_ledger=500_011,
        )


def test_transaction_status_result_pending_success_failed_and_roundtrip() -> None:
    """TransactionStatusResult enforces ledger on SUCCESS and validates hash."""
    not_found = TransactionStatusResult(
        status=SorobanTransactionStatus.NOT_FOUND,
        transaction_hash=SAMPLE_TX_HASH,
        latest_ledger=500_012,
    )
    assert not_found.is_confirmed is False

    failed = TransactionStatusResult(
        status=SorobanTransactionStatus.FAILED,
        transaction_hash=SAMPLE_TX_HASH,
        latest_ledger=500_013,
        ledger=500_013,
        result_xdr="AAAA...",
    )
    assert failed.is_confirmed is False

    confirmed = TransactionStatusResult(
        status=SorobanTransactionStatus.SUCCESS,
        transaction_hash=SAMPLE_TX_HASH,
        latest_ledger=500_015,
        ledger=500_014,
        application_order=1,
        contract_events_xdr=[["evtA"]],
    )
    assert confirmed.is_confirmed is True
    restored = TransactionStatusResult.model_validate_json(confirmed.model_dump_json(by_alias=True))
    assert restored == confirmed

    with pytest.raises(ValidationError, match="must include a ledger sequence"):
        TransactionStatusResult(
            status=SorobanTransactionStatus.SUCCESS,
            transaction_hash=SAMPLE_TX_HASH,
            latest_ledger=500_015,
        )

    with pytest.raises(ValidationError, match="hexadecimal"):
        TransactionStatusResult(
            status=SorobanTransactionStatus.NOT_FOUND,
            transaction_hash="z" * 64,
            latest_ledger=500_015,
        )
