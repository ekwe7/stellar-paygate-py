"""Codec utilities for stellar-paygate-py.

Base64-JSON encoder/decoder for the HTTP 402 payment protocol, plus
cryptographic helpers for:
- CAP-67 muxed address normalization and multi-event simulation scanning
  (supporting both ``SCV_MAP`` data payloads and 4-topic muxed event IDs).
- Multi-signer weighted threshold Ed25519 signature vector verification.
- Unsponsored ``TransactionEnvelope`` and ``FeeBumpTransactionEnvelope``
  verification.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from stellar_sdk import (
    Address,
    FeeBumpTransactionEnvelope,
    InvokeHostFunction,
    Keypair,
    MuxedAccount,
    Network,
    StrKey,
    TransactionBuilder,
    TransactionEnvelope,
    scval,
)
from stellar_sdk import (
    auth as stellar_auth,
)
from stellar_sdk import (
    xdr as stellar_xdr,
)

from .types import (
    PayGateErrorCode,
    PaygateProtocolError,
    PaymentPayload,
    PaymentRequired,
    SettlementResponse,
)

# ---------------------------------------------------------------------------
# Header name constants – exported for external code
# ---------------------------------------------------------------------------

PAYMENT_REQUIRED_HEADER = "PAYMENT-REQUIRED"
PAYMENT_SIGNATURE_HEADER = "PAYMENT-SIGNATURE"
PAYMENT_RESPONSE_HEADER = "PAYMENT-RESPONSE"

# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------


def _b64_decode(value: str) -> bytes:
    """Decode a Base64 string, raising a protocol error on failure."""
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_HEADER, f"Base64 decode failed: {exc}"
        ) from exc


def _b64_encode(data: str) -> str:
    """Encode a UTF-8 string to Base64."""
    return base64.b64encode(data.encode("utf-8")).decode("ascii")


def _json_load(data: bytes) -> Any:
    """Parse JSON bytes, ensuring the top-level object is a dict.

    Returns the parsed object or raises ``PaygateProtocolError``.
    """
    try:
        obj = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD, f"JSON decode failed: {exc}"
        ) from exc
    if not isinstance(obj, dict):
        raise PaygateProtocolError(PayGateErrorCode.INVALID_PAYLOAD, "JSON root must be an object")
    return obj


# ---------------------------------------------------------------------------
# Public encode / decode functions
# ---------------------------------------------------------------------------


def encode_payment_required(msg: PaymentRequired) -> str:
    """Serialize ``PaymentRequired`` to a Base64-encoded JSON string.

    The model is dumped with ``by_alias=True`` and ``exclude_none=True``.
    """
    json_str = msg.model_dump_json(by_alias=True, exclude_none=True)
    return _b64_encode(json_str)


def decode_payment_required(header: str) -> PaymentRequired:
    """Decode a ``PAYMENT-REQUIRED`` header into a ``PaymentRequired``.

    Validation errors are wrapped as ``PaygateProtocolError``.
    """
    raw = _b64_decode(header)
    obj = _json_load(raw)
    try:
        return PaymentRequired.model_validate(obj)
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD, f"PaymentRequired validation error: {exc}"
        ) from exc


def encode_payment_signature(msg: PaymentPayload) -> str:
    """Serialize ``PaymentPayload`` for the ``PAYMENT-SIGNATURE`` header."""
    json_str = msg.model_dump_json(by_alias=True, exclude_none=True)
    return _b64_encode(json_str)


def decode_payment_signature(header: str) -> PaymentPayload:
    """Decode a ``PAYMENT-SIGNATURE`` header into ``PaymentPayload``."""
    raw = _b64_decode(header)
    obj = _json_load(raw)
    try:
        return PaymentPayload.model_validate(obj)
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD, f"PaymentPayload validation error: {exc}"
        ) from exc


def encode_payment_response(msg: SettlementResponse) -> str:
    """Serialize ``SettlementResponse`` for the ``PAYMENT-RESPONSE`` header."""
    json_str = msg.model_dump_json(by_alias=True, exclude_none=True)
    return _b64_encode(json_str)


def decode_payment_response(header: str) -> SettlementResponse:
    """Decode a ``PAYMENT-RESPONSE`` header into ``SettlementResponse``."""
    raw = _b64_decode(header)
    obj = _json_load(raw)
    try:
        return SettlementResponse.model_validate(obj)
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD, f"SettlementResponse validation error: {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# CAP-67 Muxed Address Normalization & Multi-Event Simulation Scanner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SimulationEventScanResult:
    """Result of scanning Soroban simulation events for a SEP-41 transfer."""

    transferred_amount: int
    base_recipient_address: str
    muxed_destination_id: int | None
    policy_events_observed: tuple[str, ...]


@dataclass(frozen=True)
class Ed25519SignatureEntry:
    """Single Ed25519 public key and signature entry inside a multi-sig vector."""

    public_key: str | bytes
    signature: str | bytes


@dataclass(frozen=True)
class UnsponsoredEnvelopeVerificationResult:
    """Verified metadata extracted from an unsponsored Transaction or FeeBump envelope."""

    is_fee_bump: bool
    inner_source_account: str
    fee_source_account: str
    operation_count: int
    matched_amount: Decimal | None


def normalize_stellar_recipient_address(
    recipient_address: str,
    expected_muxed_id: int | None = None,
) -> tuple[str, int | None]:
    """Normalize a ``G...``, ``C...``, or CAP-67 ``M...`` address into ``(base_address, muxed_id)``.

    If ``recipient_address`` is a valid 69-character ``M...`` address decoded via
    :class:`stellar_sdk.MuxedAccount`, extracts the underlying ``G...`` address
    and 64-bit integer ``account_muxed_id``.
    """
    cleaned_address: str = recipient_address.strip()
    if not cleaned_address:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            "Recipient address cannot be empty",
        )

    if cleaned_address.startswith("M"):
        try:
            muxed_account = MuxedAccount.from_account(cleaned_address)
            resolved_muxed_id: int | None = (
                expected_muxed_id
                if expected_muxed_id is not None
                else muxed_account.account_muxed_id
            )
            return muxed_account.account_id, resolved_muxed_id
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_ADDRESS,
                f"Invalid CAP-67 muxed M-address '{cleaned_address}': {exc}",
            ) from exc

    if cleaned_address.startswith("G") and StrKey.is_valid_ed25519_public_key(cleaned_address):
        return cleaned_address, expected_muxed_id

    if cleaned_address.startswith("C") and StrKey.is_valid_contract(cleaned_address):
        return cleaned_address, expected_muxed_id

    raise PaygateProtocolError(
        PayGateErrorCode.INVALID_ADDRESS,
        f"Invalid Stellar recipient address: '{cleaned_address}'",
    )


def _is_sac_asset_identifier(value: str) -> bool:
    """Return True if ``value`` is a standard SEP-41 SAC asset name."""
    if value == "native":
        return True
    if ":" not in value:
        return False
    code, issuer = value.split(":", 1)
    if not code or len(code) > 12 or not code.isascii() or not code.isalnum():
        return False
    return StrKey.is_valid_ed25519_public_key(issuer)


def _extract_event_amount_and_muxed_id(
    event_topics: Sequence[Any],
    event_data: Any,
) -> tuple[int, int | None]:
    """Extract ``(amount, to_muxed_id)`` from CAP-67 map data or 4-topic fallback."""
    extracted_amount: int
    extracted_muxed_id: int | None = None

    if isinstance(event_data, Mapping):
        if "amount" not in event_data:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                "Transfer event data map is missing required 'amount' key",
            )
        raw_amount = event_data["amount"]
        if isinstance(raw_amount, bool) or not isinstance(raw_amount, (int, str)):
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Invalid transfer event amount in data map: {raw_amount!r}",
            )
        extracted_amount = int(str(raw_amount).strip())

        raw_muxed_id = event_data.get("to_muxed_id")
        if raw_muxed_id is not None:
            if isinstance(raw_muxed_id, bool) or not isinstance(raw_muxed_id, (int, str)):
                raise PaygateProtocolError(
                    PayGateErrorCode.INVALID_PAYLOAD,
                    f"Invalid CAP-67 to_muxed_id in data map: {raw_muxed_id!r}",
                )
            extracted_muxed_id = int(str(raw_muxed_id).strip())
    elif not isinstance(event_data, bool) and isinstance(event_data, (int, str)):
        try:
            extracted_amount = int(str(event_data).strip())
        except ValueError as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Transfer event data is not an integer amount: {event_data!r}",
            ) from exc
    else:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Unsupported transfer event data payload: {event_data!r}",
        )

    # 4th topic classification:
    # - int (non-bool, uint64 range): CAP-67 4-topic muxed ID (SCV_U64)
    # - str matching SAC asset identifier ("native" or "CODE:ISSUER"): SAC asset name (SCV_STRING)
    if extracted_muxed_id is None and len(event_topics) >= 4 and event_topics[3] is not None:
        fourth_topic = event_topics[3]
        if isinstance(fourth_topic, bool):
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Invalid 4-topic CAP-67 muxed ID in topics[3]: {fourth_topic!r}",
            )
        if isinstance(fourth_topic, int):
            if fourth_topic < 0 or fourth_topic >= 2**64:
                raise PaygateProtocolError(
                    PayGateErrorCode.INVALID_PAYLOAD,
                    f"Out-of-range uint64 muxed ID in topics[3]: {fourth_topic!r}",
                )
            extracted_muxed_id = fourth_topic
        elif isinstance(fourth_topic, str):
            if not _is_sac_asset_identifier(fourth_topic):
                raise PaygateProtocolError(
                    PayGateErrorCode.INVALID_PAYLOAD,
                    f"Unsupported or malformed 4th topic in transfer event: {fourth_topic!r}",
                )
        else:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Invalid 4-topic CAP-67 muxed ID in topics[3]: {fourth_topic!r}",
            )

    if extracted_amount <= 0:
        raise PaygateProtocolError(
            PayGateErrorCode.AMOUNT_MISMATCH,
            f"Transfer event amount must be positive, got {extracted_amount}",
        )

    return extracted_amount, extracted_muxed_id


def scan_simulation_events_for_transfer(
    simulation_events: Sequence[Mapping[str, Any]],
    expected_asset_contract: str,
    expected_payer: str,
    expected_pay_to: str,
    expected_amount: int | str,
    expected_muxed_id: int | None = None,
    allow_upto_ceiling: bool = False,
) -> SimulationEventScanResult:
    """Scan Soroban simulation events for the authorized SEP-41 token transfer.

    * Ignores events with ``in_successful_contract_call == False`` or
      ``event_type != "contract"``.
    * Records non-``transfer`` smart-account policy events in
      ``policy_events_observed``.
    * Supports both CAP-67 ``SCV_MAP`` event data (``{amount, to_muxed_id}``)
      and the 4-topic muxed ID fallback (``topics[3] = to_muxed_id``).
    * Enforces the anti-drain invariant: rejects any rogue secondary ``transfer``
      event or any transfer mismatching asset, sender, recipient, muxed ID, or
      amount/ceiling.
    """
    expected_base_recipient, required_muxed_id = normalize_stellar_recipient_address(
        recipient_address=expected_pay_to,
        expected_muxed_id=expected_muxed_id,
    )
    target_amount: int = int(str(expected_amount).strip())

    policy_events_observed: list[str] = []
    matched_transfer_amount: int | None = None
    matched_muxed_id: int | None = None

    for event_entry in simulation_events:
        if not event_entry.get("in_successful_contract_call", True):
            continue

        event_type: str = str(event_entry.get("type", "contract")).lower()
        if event_type != "contract":
            continue

        emitting_contract_id: str = str(event_entry.get("contract_id", "")).strip()
        raw_topics = event_entry.get("topics", ())
        if not isinstance(raw_topics, Sequence) or isinstance(raw_topics, (str, bytes)):
            continue
        if len(raw_topics) == 0:
            continue

        event_name_topic: str = str(raw_topics[0]).strip()
        if event_name_topic != "transfer":
            policy_events_observed.append(f"{emitting_contract_id}:{event_name_topic}")
            continue

        # Anti-drain check: only 1 transfer event is permitted
        if matched_transfer_amount is not None:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                "Unexpected secondary token transfer event detected during simulation",
            )

        if emitting_contract_id != expected_asset_contract.strip():
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Transfer event emitted by unexpected token contract '{emitting_contract_id}'",
            )

        if len(raw_topics) < 3:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                "SEP-41 transfer event requires at least 3 topics: ['transfer', from, to]",
            )

        event_sender: str = str(raw_topics[1]).strip()
        event_recipient: str = str(raw_topics[2]).strip()

        if event_sender != expected_payer.strip():
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_ADDRESS,
                f"Transfer event sender '{event_sender}' does not match payer '{expected_payer}'",
            )

        if event_recipient != expected_base_recipient:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_ADDRESS,
                f"Transfer event recipient '{event_recipient}' does not match "
                f"expected destination '{expected_base_recipient}'",
            )

        event_amount, event_muxed_id = _extract_event_amount_and_muxed_id(
            event_topics=raw_topics,
            event_data=event_entry.get("data"),
        )

        if required_muxed_id is not None and event_muxed_id != required_muxed_id:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_ADDRESS,
                f"CAP-67 muxed destination ID mismatch: expected {required_muxed_id}, "
                f"observed {event_muxed_id}",
            )

        if allow_upto_ceiling:
            if event_amount > target_amount:
                raise PaygateProtocolError(
                    PayGateErrorCode.EXCEEDS_MAX_UPTO,
                    f"Simulated transfer {event_amount} exceeds upto ceiling {target_amount}",
                )
        elif event_amount != target_amount:
            raise PaygateProtocolError(
                PayGateErrorCode.AMOUNT_MISMATCH,
                f"Simulated transfer amount {event_amount} does not match expected {target_amount}",
            )

        matched_transfer_amount = event_amount
        matched_muxed_id = event_muxed_id

    if matched_transfer_amount is None:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            "Simulation produced zero matching SEP-41 transfer events",
        )

    return SimulationEventScanResult(
        transferred_amount=matched_transfer_amount,
        base_recipient_address=expected_base_recipient,
        muxed_destination_id=matched_muxed_id,
        policy_events_observed=tuple(policy_events_observed),
    )


# ---------------------------------------------------------------------------
# Multi-Signer Weighted Threshold Ed25519 Signature Vector Verification
# ---------------------------------------------------------------------------


def _resolve_keypair_and_raw_public_key(public_key_input: str | bytes) -> tuple[Keypair, bytes]:
    """Convert a G-address, hex string, or 32-byte key into ``(Keypair, raw_32_bytes)``."""
    try:
        if isinstance(public_key_input, bytes):
            if len(public_key_input) != 32:
                raise ValueError("Raw public key must be exactly 32 bytes")
            keypair = Keypair.from_raw_ed25519_public_key(public_key_input)
            return keypair, public_key_input

        cleaned_key: str = public_key_input.strip()
        if cleaned_key.startswith("G"):
            keypair = Keypair.from_public_key(cleaned_key)
            return keypair, keypair.raw_public_key()

        raw_key_bytes = bytes.fromhex(cleaned_key)
        if len(raw_key_bytes) != 32:
            raise ValueError("Hex public key must decode to 32 bytes")
        keypair = Keypair.from_raw_ed25519_public_key(raw_key_bytes)
        return keypair, raw_key_bytes
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            f"Invalid Ed25519 signer public key: {exc}",
        ) from exc


def _resolve_signature_bytes(signature_input: str | bytes) -> bytes:
    """Convert a 64-byte raw signature, hex string, or Base64 string into raw bytes."""
    if isinstance(signature_input, bytes):
        if len(signature_input) != 64:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Ed25519 signature must be 64 bytes, got {len(signature_input)}",
            )
        return signature_input

    cleaned_sig: str = signature_input.strip()
    try:
        decoded_bytes = bytes.fromhex(cleaned_sig)
    except ValueError:
        try:
            decoded_bytes = base64.b64decode(cleaned_sig.encode("ascii"), validate=True)
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Signature is neither valid hex nor Base64: {exc}",
            ) from exc

    if len(decoded_bytes) != 64:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Decoded Ed25519 signature must be 64 bytes, got {len(decoded_bytes)}",
        )
    return decoded_bytes


def verify_multisig_ed25519_signatures(
    preimage_bytes: bytes,
    signature_entries: Sequence[Ed25519SignatureEntry | Mapping[str, str | bytes]],
) -> int:
    """Verify $N \\ge 1$ Ed25519 signatures over a Soroban authorization preimage.

    Enforces:
    1. Non-empty signature vector ($N \\ge 1$).
    2. Strict ascending 32-byte raw public-key order across all signers.
    3. Zero duplicate public keys.
    4. Cryptographic Ed25519 signature validity for every entry against ``preimage_bytes``.

    Returns the number of verified signers.
    """
    if not signature_entries:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            "SorobanAuthorizationEntry signature vector cannot be empty",
        )

    previous_raw_public_key: bytes | None = None

    for entry in signature_entries:
        if isinstance(entry, Ed25519SignatureEntry):
            public_key_val = entry.public_key
            signature_val = entry.signature
        elif isinstance(entry, Mapping):
            if "public_key" not in entry or "signature" not in entry:
                raise PaygateProtocolError(
                    PayGateErrorCode.INVALID_PAYLOAD,
                    "Signature entry mapping must contain 'public_key' and 'signature'",
                )
            public_key_val = entry["public_key"]
            signature_val = entry["signature"]
        else:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Invalid signature entry type: {type(entry).__name__}",
            )

        verifier_keypair, current_raw_public_key = _resolve_keypair_and_raw_public_key(
            public_key_val
        )
        signature_bytes = _resolve_signature_bytes(signature_val)

        if previous_raw_public_key is not None:
            if current_raw_public_key == previous_raw_public_key:
                raise PaygateProtocolError(
                    PayGateErrorCode.INVALID_PAYLOAD,
                    f"Duplicate signer public key detected: {verifier_keypair.public_key}",
                )
            if current_raw_public_key < previous_raw_public_key:
                raise PaygateProtocolError(
                    PayGateErrorCode.INVALID_PAYLOAD,
                    "Multi-signer public keys must be sorted in strict ascending 32-byte order",
                )

        try:
            verifier_keypair.verify(preimage_bytes, signature_bytes)
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Ed25519 signature verification failed for signer {verifier_keypair.public_key}",
            ) from exc

        previous_raw_public_key = current_raw_public_key

    return len(signature_entries)


# ---------------------------------------------------------------------------
# Unsponsored TransactionEnvelope & FeeBumpTransactionEnvelope Verification
# ---------------------------------------------------------------------------


def _verify_envelope_signature_for_account(
    envelope: TransactionEnvelope | FeeBumpTransactionEnvelope,
    account_id: str,
) -> None:
    """Verify ``envelope.signatures`` contains a valid Ed25519 signature from ``account_id``."""
    if not envelope.signatures:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Transaction envelope contains no signatures for account {account_id}",
        )

    signer_keypair = Keypair.from_public_key(account_id)
    envelope_hash: bytes = envelope.hash()

    for decorated_signature in envelope.signatures:
        try:
            signer_keypair.verify(envelope_hash, decorated_signature.signature)
            return
        except Exception:
            continue

    raise PaygateProtocolError(
        PayGateErrorCode.INVALID_PAYLOAD,
        f"Missing or invalid Ed25519 signature for account {account_id}",
    )


def verify_unsponsored_transaction_envelope(
    xdr_string: str,
    network_passphrase: str = Network.TESTNET_NETWORK_PASSPHRASE,
    expected_amount: str | Decimal | int | None = None,
    expected_destination: str | None = None,
) -> UnsponsoredEnvelopeVerificationResult:
    """Verify an unsponsored ``TransactionEnvelope`` or ``FeeBumpTransactionEnvelope`` XDR.

    Supports both standard client-paid transactions and ``FeeBumpTransactionEnvelope``
    wrappers (Drips Wave Issue #5):
    * Unwraps ``FeeBumpTransactionEnvelope`` to inspect the inner ``TransactionEnvelope``
      while verifying both the outer fee-source signature and the inner transaction
      source signature.
    * Validates that the inner transaction contains at least one operation and
      matches ``expected_amount`` / ``expected_destination`` when specified.
    """
    try:
        parsed_envelope = TransactionBuilder.from_xdr(
            xdr=xdr_string.strip(),
            network_passphrase=network_passphrase,
        )
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Failed to parse transaction envelope XDR: {exc}",
        ) from exc

    is_fee_bump: bool = isinstance(parsed_envelope, FeeBumpTransactionEnvelope)
    inner_envelope: TransactionEnvelope
    fee_source_account_id: str

    if isinstance(parsed_envelope, FeeBumpTransactionEnvelope):
        fee_source_account_id = parsed_envelope.transaction.fee_source.account_id
        _verify_envelope_signature_for_account(parsed_envelope, fee_source_account_id)
        inner_envelope = parsed_envelope.transaction.inner_transaction_envelope
    else:
        inner_envelope = parsed_envelope
        fee_source_account_id = inner_envelope.transaction.source.account_id

    inner_source_account_id: str = inner_envelope.transaction.source.account_id
    _verify_envelope_signature_for_account(inner_envelope, inner_source_account_id)

    operations = inner_envelope.transaction.operations
    if not operations:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            "Unsponsored transaction envelope contains zero operations",
        )

    target_decimal_amount: Decimal | None = (
        Decimal(str(expected_amount).strip().split()[0]) if expected_amount is not None else None
    )
    matched_amount: Decimal | None = None

    for operation in operations:
        op_amount_attr = getattr(operation, "amount", None)
        if op_amount_attr is None:
            continue

        op_decimal_amount = Decimal(str(op_amount_attr))
        if target_decimal_amount is not None and op_decimal_amount != target_decimal_amount:
            continue

        if expected_destination is not None:
            op_destination = getattr(operation, "destination", None)
            op_dest_account_id = (
                getattr(op_destination, "account_id", str(op_destination))
                if op_destination is not None
                else ""
            )
            expected_base_dest, _mux = normalize_stellar_recipient_address(expected_destination)
            if op_dest_account_id != expected_base_dest:
                continue

        matched_amount = op_decimal_amount
        break

    if (expected_amount is not None or expected_destination is not None) and matched_amount is None:
        raise PaygateProtocolError(
            PayGateErrorCode.AMOUNT_MISMATCH,
            "Inner transaction operations did not match expected payment amount or destination",
        )

    return UnsponsoredEnvelopeVerificationResult(
        is_fee_bump=is_fee_bump,
        inner_source_account=inner_source_account_id,
        fee_source_account=fee_source_account_id,
        operation_count=len(operations),
        matched_amount=matched_amount,
    )


@dataclass(frozen=True)
class Sep41TransferInvocation:
    """Decoded and validated Soroban SEP-41 ``transfer`` contract invocation."""

    contract_id: str
    function_name: str
    source_address: str
    destination_address: str
    destination_muxed_id: int | None
    amount: int


@dataclass(frozen=True)
class SorobanAuthorizationVerificationResult:
    """Result of verifying a Soroban ``SorobanAuthorizationEntry`` signature and invocation."""

    credential_address: str
    nonce: int
    signature_expiration_ledger: int
    signer_public_key: str
    transfer: Sep41TransferInvocation


def _extract_scval_address_str(value: stellar_xdr.SCVal, field_name: str) -> str:
    if value.type != stellar_xdr.SCValType.SCV_ADDRESS:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"SEP-41 {field_name} argument must be SCV_ADDRESS, got {value.type}",
        )
    try:
        return scval.from_address(value).address
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            f"Invalid SEP-41 {field_name} SCAddress: {exc}",
        ) from exc


def inspect_sep41_transfer_invocation(
    invoke_contract_args: stellar_xdr.InvokeContractArgs,
    expected_asset_contract: str | None = None,
    expected_payer: str | None = None,
    expected_pay_to: str | None = None,
    expected_amount: int | str | None = None,
    allow_upto_ceiling: bool = False,
) -> Sep41TransferInvocation:
    """Inspect and validate a Soroban ``InvokeContractArgs`` as a SEP-41 ``transfer``.

    Validates contract address, ``transfer`` function name, 3-argument signature
    ``(from: Address, to: Address, amount: i128)``, StrKey validity, positive
    amount, and optional expected payment terms.
    """
    try:
        contract_id: str = Address.from_xdr_sc_address(
            invoke_contract_args.contract_address
        ).address
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            f"Invalid SEP-41 contract address in invocation: {exc}",
        ) from exc

    if not StrKey.is_valid_contract(contract_id):
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            f"SEP-41 invocation target must be a valid C-contract address, got '{contract_id}'",
        )

    try:
        function_name: str = invoke_contract_args.function_name.sc_symbol.decode("utf-8")
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Invalid contract function symbol: {exc}",
        ) from exc

    if function_name != "transfer":
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Expected SEP-41 'transfer' function, got '{function_name}'",
        )

    args = invoke_contract_args.args
    if len(args) != 3:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"SEP-41 transfer requires exactly 3 arguments, got {len(args)}",
        )

    source_address = _extract_scval_address_str(args[0], "from")
    if not (
        StrKey.is_valid_ed25519_public_key(source_address)
        or StrKey.is_valid_contract(source_address)
    ):
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            f"Invalid SEP-41 source address '{source_address}'",
        )

    raw_dest_address = _extract_scval_address_str(args[1], "to")
    dest_base_address, dest_muxed_id = normalize_stellar_recipient_address(raw_dest_address)

    if args[2].type != stellar_xdr.SCValType.SCV_I128:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"SEP-41 amount argument must be SCV_I128, got {args[2].type}",
        )
    amount: int = scval.from_int128(args[2])
    if amount <= 0:
        raise PaygateProtocolError(
            PayGateErrorCode.AMOUNT_MISMATCH,
            f"SEP-41 transfer amount must be positive, got {amount}",
        )

    if expected_asset_contract is not None and contract_id != expected_asset_contract.strip():
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            f"SEP-41 contract '{contract_id}' does not match expected '{expected_asset_contract}'",
        )

    if expected_payer is not None and source_address != expected_payer.strip():
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            f"SEP-41 source '{source_address}' does not match expected payer '{expected_payer}'",
        )

    if expected_pay_to is not None:
        exp_base, exp_muxed = normalize_stellar_recipient_address(expected_pay_to)
        if dest_base_address != exp_base or (exp_muxed is not None and dest_muxed_id != exp_muxed):
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_ADDRESS,
                f"SEP-41 destination '{raw_dest_address}' does not match '{expected_pay_to}'",
            )

    if expected_amount is not None:
        target_amount: int = int(str(expected_amount).strip())
        if allow_upto_ceiling:
            if amount > target_amount:
                raise PaygateProtocolError(
                    PayGateErrorCode.EXCEEDS_MAX_UPTO,
                    f"SEP-41 amount ({amount}) exceeds upto ceiling ({target_amount})",
                )
        elif amount != target_amount:
            raise PaygateProtocolError(
                PayGateErrorCode.AMOUNT_MISMATCH,
                f"SEP-41 amount ({amount}) does not match expected ({target_amount})",
            )

    return Sep41TransferInvocation(
        contract_id=contract_id,
        function_name=function_name,
        source_address=source_address,
        destination_address=dest_base_address,
        destination_muxed_id=dest_muxed_id,
        amount=amount,
    )


def inspect_soroban_transfer_transaction(
    xdr_string: str,
    network_passphrase: str = Network.TESTNET_NETWORK_PASSPHRASE,
    expected_asset_contract: str | None = None,
    expected_payer: str | None = None,
    expected_pay_to: str | None = None,
    expected_amount: int | str | None = None,
    allow_upto_ceiling: bool = False,
) -> Sep41TransferInvocation:
    """Verify an unsponsored Soroban ``TransactionEnvelope`` and inspect its SEP-41 transfer.

    Enforces outer/inner envelope signatures, requires a single unambiguous
    ``InvokeHostFunction`` operation (``HOST_FUNCTION_TYPE_INVOKE_CONTRACT``),
    and validates the SEP-41 ``transfer`` arguments.
    """
    cleaned_xdr = xdr_string.strip()
    if not cleaned_xdr:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            "Transaction envelope XDR cannot be empty",
        )

    try:
        parsed_envelope = TransactionBuilder.from_xdr(
            xdr=cleaned_xdr,
            network_passphrase=network_passphrase,
        )
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Failed to parse Soroban transaction envelope XDR: {exc}",
        ) from exc

    inner_envelope: TransactionEnvelope
    if isinstance(parsed_envelope, FeeBumpTransactionEnvelope):
        fee_source_account_id = parsed_envelope.transaction.fee_source.account_id
        _verify_envelope_signature_for_account(parsed_envelope, fee_source_account_id)
        inner_envelope = parsed_envelope.transaction.inner_transaction_envelope
    else:
        inner_envelope = parsed_envelope

    inner_source_account_id = inner_envelope.transaction.source.account_id
    _verify_envelope_signature_for_account(inner_envelope, inner_source_account_id)

    operations = inner_envelope.transaction.operations
    if len(operations) != 1:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Soroban transfer transaction must contain exactly 1 operation, got {len(operations)}",
        )

    op = operations[0]
    if not isinstance(op, InvokeHostFunction):
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Expected InvokeHostFunction operation, got {type(op).__name__}",
        )

    if (
        op.host_function.type != stellar_xdr.HostFunctionType.HOST_FUNCTION_TYPE_INVOKE_CONTRACT
        or op.host_function.invoke_contract is None
    ):
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Unsupported Soroban HostFunctionType: {op.host_function.type}",
        )

    transfer = inspect_sep41_transfer_invocation(
        invoke_contract_args=op.host_function.invoke_contract,
        expected_asset_contract=expected_asset_contract,
        expected_payer=expected_payer,
        expected_pay_to=expected_pay_to,
        expected_amount=expected_amount,
        allow_upto_ceiling=allow_upto_ceiling,
    )

    # Bind transaction source to SEP-41 transfer source:
    # - When inner_source_account_id == transfer.source_address, the envelope signature
    #   from inner_source_account_id authorizes the invocation directly.
    # - When inner_source_account_id != transfer.source_address (e.g., relayer/sponsor tx),
    #   op.auth MUST carry a valid signed SorobanAuthorizationEntry from transfer.source_address
    #   for the exact transfer invocation.
    if inner_source_account_id != transfer.source_address:
        auth_entries = op.auth or []
        if not auth_entries:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_ADDRESS,
                f"Transaction source '{inner_source_account_id}' does not match SEP-41 "
                f"transfer source '{transfer.source_address}' and carries no operation auth",
            )
        has_valid_transfer_auth = False
        for auth_entry in auth_entries:
            try:
                verify_soroban_authorization_entry(
                    entry_xdr=auth_entry.to_xdr(),
                    network_passphrase=network_passphrase,
                    expected_asset_contract=transfer.contract_id,
                    expected_payer=transfer.source_address,
                    expected_pay_to=expected_pay_to,
                    expected_amount=transfer.amount,
                    allow_upto_ceiling=allow_upto_ceiling,
                )
                has_valid_transfer_auth = True
                break
            except PaygateProtocolError:
                continue

        if not has_valid_transfer_auth:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Transaction source '{inner_source_account_id}' lacks valid Soroban "
                f"operation authorization for transfer source '{transfer.source_address}'",
            )

    return transfer


def _extract_account_ed25519_signatures(
    signature_scval: stellar_xdr.SCVal,
) -> list[tuple[bytes, bytes]]:
    if signature_scval.type != stellar_xdr.SCValType.SCV_VEC or signature_scval.vec is None:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Soroban authorization signature must be SCV_VEC, got {signature_scval.type}",
        )

    entries: list[tuple[bytes, bytes]] = []
    for item in signature_scval.vec.sc_vec:
        if item.type != stellar_xdr.SCValType.SCV_MAP or item.map is None:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                "Soroban authorization signature entry must be SCV_MAP",
            )
        pub_bytes: bytes | None = None
        sig_bytes: bytes | None = None
        for map_entry in item.map.sc_map:
            if map_entry.key.type != stellar_xdr.SCValType.SCV_SYMBOL or map_entry.key.sym is None:
                continue
            key_name = map_entry.key.sym.sc_symbol.decode("utf-8", errors="replace")
            if (
                key_name == "public_key"
                and map_entry.val.type == stellar_xdr.SCValType.SCV_BYTES
                and map_entry.val.bytes is not None
            ):
                pub_bytes = map_entry.val.bytes.sc_bytes
            elif (
                key_name == "signature"
                and map_entry.val.type == stellar_xdr.SCValType.SCV_BYTES
                and map_entry.val.bytes is not None
            ):
                sig_bytes = map_entry.val.bytes.sc_bytes

        if pub_bytes is None or sig_bytes is None:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                "Soroban signature entry must contain 'public_key' and 'signature' bytes",
            )
        if len(pub_bytes) != 32:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Soroban signature public_key must be 32 bytes, got {len(pub_bytes)}",
            )
        if len(sig_bytes) != 64:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Soroban Ed25519 signature must be 64 bytes, got {len(sig_bytes)}",
            )
        entries.append((pub_bytes, sig_bytes))

    if not entries:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            "Soroban authorization entry contains zero signatures",
        )
    return entries


def verify_soroban_authorization_entry(
    entry_xdr: str,
    network_passphrase: str = Network.TESTNET_NETWORK_PASSPHRASE,
    expected_asset_contract: str | None = None,
    expected_payer: str | None = None,
    expected_pay_to: str | None = None,
    expected_amount: int | str | None = None,
    allow_upto_ceiling: bool = False,
    current_ledger: int | None = None,
    expected_nonce: int | None = None,
) -> SorobanAuthorizationVerificationResult:
    """Verify a signed ``SorobanAuthorizationEntry`` Base64 XDR for a SEP-41 transfer.

    Verifies protocol-defined ``HashIDPreimage`` (``ENVELOPE_TYPE_SOROBAN_AUTHORIZATION``
    or ``ENVELOPE_TYPE_SOROBAN_AUTHORIZATION_WITH_ADDRESS``), Ed25519 signature
    cryptographically against SHA-256 of the preimage XDR, nonce/expiration fields,
    and the root SEP-41 ``transfer`` invocation.
    """
    cleaned_xdr = entry_xdr.strip()
    if not cleaned_xdr:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            "SorobanAuthorizationEntry XDR cannot be empty",
        )

    try:
        entry = stellar_xdr.SorobanAuthorizationEntry.from_xdr(cleaned_xdr)
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Malformed SorobanAuthorizationEntry XDR: {exc}",
        ) from exc

    cred_type = entry.credentials.type
    if cred_type == stellar_xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_ADDRESS:
        addr_auth = entry.credentials.address
    elif cred_type == stellar_xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_ADDRESS_V2:
        addr_auth = entry.credentials.address_v2
    else:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Unsupported SorobanCredentialsType for sponsored authorization: {cred_type}",
        )

    if addr_auth is None:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            "SorobanAuthorizationEntry is missing address credentials payload",
        )

    try:
        credential_address = Address.from_xdr_sc_address(addr_auth.address).address
    except Exception as exc:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            f"Invalid credential SCAddress: {exc}",
        ) from exc

    if not StrKey.is_valid_ed25519_public_key(credential_address):
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            f"Credential address must be a valid G-account, got '{credential_address}'",
        )

    if expected_payer is not None and credential_address != expected_payer.strip():
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_ADDRESS,
            f"Credential address '{credential_address}' does not match expected '{expected_payer}'",
        )

    nonce_val = int(addr_auth.nonce.int64)
    if expected_nonce is not None and nonce_val != expected_nonce:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Authorization nonce {nonce_val} does not match expected {expected_nonce}",
        )

    sig_exp_ledger = int(addr_auth.signature_expiration_ledger.uint32)
    if sig_exp_ledger <= 0:
        raise PaygateProtocolError(
            PayGateErrorCode.EXPIRED_AUTHORIZATION,
            f"signature_expiration_ledger must be positive, got {sig_exp_ledger}",
        )
    if current_ledger is not None and sig_exp_ledger <= current_ledger:
        raise PaygateProtocolError(
            PayGateErrorCode.EXPIRED_AUTHORIZATION,
            f"Authorization expired at ledger {sig_exp_ledger} (current {current_ledger})",
        )

    root_inv = entry.root_invocation
    if root_inv.sub_invocations:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            "Unexpected sub-invocations in SEP-41 transfer authorization",
        )
    if (
        root_inv.function.type
        != stellar_xdr.SorobanAuthorizedFunctionType.SOROBAN_AUTHORIZED_FUNCTION_TYPE_CONTRACT_FN
        or root_inv.function.contract_fn is None
    ):
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Unsupported SorobanAuthorizedFunctionType: {root_inv.function.type}",
        )

    transfer = inspect_sep41_transfer_invocation(
        invoke_contract_args=root_inv.function.contract_fn,
        expected_asset_contract=expected_asset_contract,
        expected_payer=expected_payer or credential_address,
        expected_pay_to=expected_pay_to,
        expected_amount=expected_amount,
        allow_upto_ceiling=allow_upto_ceiling,
    )

    preimage = stellar_auth.build_authorization_preimage(
        entry=entry,
        valid_until_ledger_sequence=sig_exp_ledger,
        network_passphrase=network_passphrase,
    )
    payload_hash = stellar_auth.authorization_payload_hash(preimage)
    sig_entries = _extract_account_ed25519_signatures(addr_auth.signature)

    expected_raw_pub = Keypair.from_public_key(credential_address).raw_public_key()
    verified_signer: str | None = None
    for pub_bytes, sig_bytes in sig_entries:
        if pub_bytes != expected_raw_pub:
            continue
        try:
            kp = Keypair.from_raw_ed25519_public_key(pub_bytes)
            kp.verify(payload_hash, sig_bytes)
            verified_signer = kp.public_key
            break
        except Exception:
            continue

    if verified_signer is None:
        raise PaygateProtocolError(
            PayGateErrorCode.INVALID_PAYLOAD,
            f"Missing or invalid Ed25519 Soroban authorization signature for {credential_address}",
        )

    return SorobanAuthorizationVerificationResult(
        credential_address=credential_address,
        nonce=nonce_val,
        signature_expiration_ledger=sig_exp_ledger,
        signer_public_key=verified_signer,
        transfer=transfer,
    )


__all__ = [
    "PAYMENT_REQUIRED_HEADER",
    "PAYMENT_SIGNATURE_HEADER",
    "PAYMENT_RESPONSE_HEADER",
    "SimulationEventScanResult",
    "Ed25519SignatureEntry",
    "UnsponsoredEnvelopeVerificationResult",
    "Sep41TransferInvocation",
    "SorobanAuthorizationVerificationResult",
    "encode_payment_required",
    "decode_payment_required",
    "encode_payment_signature",
    "decode_payment_signature",
    "encode_payment_response",
    "decode_payment_response",
    "normalize_stellar_recipient_address",
    "scan_simulation_events_for_transfer",
    "verify_multisig_ed25519_signatures",
    "verify_unsponsored_transaction_envelope",
    "inspect_sep41_transfer_invocation",
    "inspect_soroban_transfer_transaction",
    "verify_soroban_authorization_entry",
]
