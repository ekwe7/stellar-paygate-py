"""Unit tests for Stage 2 S2-03 SignerPort, KeypairSigner, and SpendPolicyGuard signing."""

from __future__ import annotations

import pytest
from stellar_sdk import Asset, Keypair, Network

from stellar_paygate import (
    KeypairSigner,
    PayGateErrorCode,
    PaygateProtocolError,
    PaymentRequired,
    PaymentRequirement,
    ResourceInfo,
    SignerPort,
    SpendPolicyGuard,
    StellarExtraConfig,
    inspect_soroban_transfer_transaction,
    verify_soroban_authorization_entry,
)

TEST_ASSET_CONTRACT = "CBIELTK6YBZJU5UP2WWQEUCYKLPU6AUNZ2BQ4WWFEIE3USCIHMXQDAMA"
TEST_MERCHANT = "GDNBCVESLDLI4Y4TDOM7VZR4OITGVJYRYN33KQYX4MRDVNM2QIRSEZLT"


def _make_challenge(
    amount: str = "500000",
    asset: str = TEST_ASSET_CONTRACT,
    network: str = "stellar:testnet",
    are_fees_sponsored: bool = True,
) -> PaymentRequired:
    return PaymentRequired(
        resource=ResourceInfo(url="https://api.example.com/v1/resource"),
        accepts=[
            PaymentRequirement(
                scheme="exact",
                network=network,
                amount=amount,
                asset=asset,
                pay_to=TEST_MERCHANT,
                extra=StellarExtraConfig(are_fees_sponsored=are_fees_sponsored),
            )
        ],
    )


def test_keypair_signer_and_sponsored_soroban_auth_signing() -> None:
    """SpendPolicyGuard with KeypairSigner produces S2-02-verified sponsored auth XDR."""
    payer_kp = Keypair.random()
    signer = KeypairSigner(payer_kp)
    assert isinstance(signer, SignerPort)
    assert signer.address == payer_kp.public_key

    guard = SpendPolicyGuard(signer=signer, current_ledger=500_000)
    assert guard.payer_address == payer_kp.public_key

    payload = guard.build_payment_payload_for_challenge(
        _make_challenge(amount="500000", are_fees_sponsored=True),
        request_fingerprint="req-sponsored-1",
    )
    assert payload.payload.authorization_entry_xdr is not None
    assert payload.payload.transaction_envelope_xdr is None
    assert payload.payload.nonce is not None

    verified = verify_soroban_authorization_entry(
        entry_xdr=payload.payload.authorization_entry_xdr,
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
        expected_asset_contract=TEST_ASSET_CONTRACT,
        expected_payer=payer_kp.public_key,
        expected_pay_to=TEST_MERCHANT,
        expected_amount=500_000,
        current_ledger=500_000,
        expected_nonce=int(payload.payload.nonce),
    )
    assert verified.signer_public_key == payer_kp.public_key
    assert verified.transfer.amount == 500_000


def test_unsponsored_soroban_envelope_signing_and_native_sac_resolution() -> None:
    """Unsponsored mode produces S2-02-verified InvokeHostFunction envelope; native maps to SAC."""
    payer_kp = Keypair.random()
    signer = KeypairSigner(payer_kp)
    guard = SpendPolicyGuard(signer=signer, current_ledger=500_000, source_sequence=42)

    payload = guard.build_payment_payload_for_challenge(
        _make_challenge(amount="250000", asset="native", are_fees_sponsored=False),
        request_fingerprint="req-unsponsored-1",
    )
    assert payload.payload.transaction_envelope_xdr is not None
    assert payload.payload.authorization_entry_xdr is None

    expected_sac = Asset.native().contract_id(Network.TESTNET_NETWORK_PASSPHRASE)
    inspected = inspect_soroban_transfer_transaction(
        xdr_string=payload.payload.transaction_envelope_xdr,
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
        expected_asset_contract=expected_sac,
        expected_payer=payer_kp.public_key,
        expected_pay_to=TEST_MERCHANT,
        expected_amount=250_000,
    )
    assert inspected.contract_id == expected_sac
    assert inspected.amount == 250_000


def test_spend_policy_guard_signer_guardrails_and_rollback() -> None:
    """Policy rejection skips signing; signing errors roll back budget; bad init fails."""
    payer_kp = Keypair.random()
    signer = KeypairSigner(payer_kp)

    with pytest.raises(ValueError, match="must match signer.address"):
        SpendPolicyGuard(signer=signer, payer_address=TEST_MERCHANT)
    with pytest.raises(ValueError, match="non-negative"):
        SpendPolicyGuard(signer=signer, source_sequence=-1)

    guard = SpendPolicyGuard(signer=signer, max_per_call=100_000, max_budget=500_000)

    # Policy cap exceeded before signing
    with pytest.raises(PaygateProtocolError) as exc_cap:
        guard.build_payment_payload_for_challenge(
            _make_challenge(amount="200000"),
            request_fingerprint="req-over-cap",
        )
    assert exc_cap.value.code == PayGateErrorCode.AMOUNT_MISMATCH
    assert guard.consumed_budget == 0

    # Invalid asset address during signing rolls back consumed_budget
    with pytest.raises(PaygateProtocolError) as exc_asset:
        guard.build_payment_payload_for_challenge(
            _make_challenge(amount="50000", asset="INVALID_ASSET"),
            request_fingerprint="req-bad-asset",
        )
    assert exc_asset.value.code == PayGateErrorCode.INVALID_ADDRESS
    assert guard.consumed_budget == 0
    assert guard.get_cached_payload("req-bad-asset") is None

    # Backward compatibility when signer=None
    unsigned_guard = SpendPolicyGuard(current_ledger=500_000)
    unsigned_payload = unsigned_guard.build_payment_payload_for_challenge(_make_challenge())
    assert unsigned_payload.payload.authorization_entry_xdr is None
    assert unsigned_payload.payload.transaction_envelope_xdr is None
