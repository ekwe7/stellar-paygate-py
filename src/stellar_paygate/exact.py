"""Verification and idempotent settlement engine for stellar-paygate-py.

Implements ``VerificationPort``, ``VerifierConfig``, ``ExactVerifier``, and
``UptoVerifier`` inside the pure domain core layer. This module enforces
protocol version checks, network compatibility, classic/smart/muxed Stellar
address validation, ledger expiration windows, clock-skew tolerance,
fee sponsorship rules, refundable fee safety margins, and idempotent
settlement replay protection with zero web-framework or HTTP dependencies.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import math
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from stellar_sdk import (
    Account,
    Asset,
    Keypair,
    Network,
    StrKey,
    TransactionBuilder,
    scval,
)
from stellar_sdk import (
    xdr as stellar_xdr,
)

from .codec import (
    inspect_soroban_transfer_transaction,
    scan_simulation_events_for_transfer,
    verify_soroban_authorization_entry,
)
from .types import (
    FeeMode,
    PayGateErrorCode,
    PaygateProtocolError,
    PaymentPayload,
    PaymentRequirement,
    Scheme,
    SendTransactionResult,
    SettleResponse,
    SimulationResult,
    SorobanSendStatus,
    SorobanTransactionStatus,
    TransactionStatusResult,
    VerifyResponse,
)

_NETWORK_PASSPHRASES: dict[str, str] = {
    "stellar:testnet": Network.TESTNET_NETWORK_PASSPHRASE,
    "stellar:pubnet": Network.PUBLIC_NETWORK_PASSPHRASE,
}

SUPPORTED_STELLAR_NETWORKS: frozenset[str] = frozenset(
    {
        "stellar:testnet",
        "stellar:pubnet",
    }
)

CLASSIC_AND_CONTRACT_ADDRESS_LENGTH: int = 56
MUXED_ACCOUNT_ADDRESS_LENGTH: int = 69
SECONDS_PER_STELLAR_LEDGER: int = 5
BASIS_POINTS_DIVISOR: int = 10_000


@dataclass(frozen=True)
class VerifierConfig:
    """Configuration parameters for Stellar payment verification and settlement."""

    skew_tolerance_ledgers: int = 5
    allow_unsponsored_fees: bool = True
    refundable_fee_margin_basis_points: int = 1500
    classic_account_fee_ceiling_stroops: int = 50_000
    smart_account_fee_ceiling_stroops: int = 250_000
    supported_networks: frozenset[str] = field(default_factory=lambda: SUPPORTED_STELLAR_NETWORKS)
    force_settlement_failure: bool = False


@runtime_checkable
class VerificationPort(Protocol):
    """Hexagonal port interface for payment verification and settlement engines."""

    def verify(
        self,
        payment_payload: PaymentPayload,
        current_ledger: int | None = None,
        requested_amount: int | str | None = None,
    ) -> VerifyResponse:
        """Validate a payment payload before settlement."""

    def settle(
        self,
        payment_payload: PaymentPayload,
        current_ledger: int | None = None,
        requested_amount: int | str | None = None,
    ) -> SettleResponse:
        """Verify and settle a payment payload idempotently."""


@runtime_checkable
class SorobanRpcClientPort(Protocol):
    """Async hexagonal port interface for Soroban JSON-RPC lifecycle operations."""

    async def get_latest_ledger(self) -> int:
        """Return the latest ledger sequence observed by the Soroban RPC node."""

    async def get_network(self) -> str:
        """Return and validate the Soroban RPC node's network passphrase."""

    async def simulate_transaction(self, envelope_xdr: str) -> SimulationResult:
        """Simulate a Base64-encoded TransactionEnvelope XDR without submitting it."""

    async def prepare_transaction(
        self,
        envelope_xdr: str,
        simulation_result: SimulationResult | None = None,
    ) -> str:
        """Prepare a TransactionEnvelope XDR with Soroban simulation data and fees."""

    async def send_transaction(self, envelope_xdr: str) -> SendTransactionResult:
        """Submit a signed TransactionEnvelope/FeeBumpTransactionEnvelope XDR once."""

    async def get_transaction(self, tx_hash: str) -> TransactionStatusResult:
        """Query on-chain status for a 64-character hexadecimal transaction hash."""


def is_valid_stellar_address(
    address_candidate: str,
    allow_muxed_account: bool = True,
    allow_native_keyword: bool = False,
    allow_classic_account: bool = True,
    allow_contract: bool = True,
) -> bool:
    """Validate whether a string is a valid Stellar StrKey G-, C-, or M-address."""
    cleaned_address: str = address_candidate.strip()
    if not cleaned_address:
        return False

    if allow_native_keyword and cleaned_address == "native":
        return True

    address_prefix: str = cleaned_address[0]
    if address_prefix == "G" and allow_classic_account:
        return bool(StrKey.is_valid_ed25519_public_key(cleaned_address))

    if address_prefix == "C" and allow_contract:
        return bool(StrKey.is_valid_contract(cleaned_address))

    if address_prefix == "M" and allow_muxed_account:
        return bool(StrKey.is_valid_med25519_public_key(cleaned_address))

    return False


def calculate_padded_resource_fee_stroops(
    simulated_resource_fee_stroops: int,
    payer_address: str,
    verifier_config: VerifierConfig | None = None,
) -> int:
    """Calculate the padded resource fee in stroops with the refundable safety margin.

    Applies ``refundable_fee_margin_basis_points`` (+15% by default) and caps
    the result at the account-aware fee ceiling (50,000 stroops for G-accounts
    or 250,000 stroops for C-address smart accounts).
    """
    active_config: VerifierConfig = verifier_config or VerifierConfig()
    if simulated_resource_fee_stroops < 0:
        raise ValueError("simulated_resource_fee_stroops must be non-negative")

    is_smart_account_payer: bool = payer_address.strip().startswith("C")
    applicable_fee_ceiling: int = (
        active_config.smart_account_fee_ceiling_stroops
        if is_smart_account_payer
        else active_config.classic_account_fee_ceiling_stroops
    )

    margin_multiplier: float = (
        1.0 + active_config.refundable_fee_margin_basis_points / BASIS_POINTS_DIVISOR
    )
    padded_fee_stroops: int = math.ceil(simulated_resource_fee_stroops * margin_multiplier)
    return min(padded_fee_stroops, applicable_fee_ceiling)


def compute_payload_fingerprint(payment_payload: PaymentPayload) -> str:
    """Compute a deterministic SHA-256 hexadecimal fingerprint for a payment payload."""
    canonical_json: str = payment_payload.model_dump_json(
        by_alias=True,
        exclude_none=True,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest().upper()


def compute_nonce_replay_key(payment_payload: PaymentPayload) -> str:
    """Compute a deterministic nonce key from the payer and ledger validity window.

     binds the payer address, network, creation ledger, and signature expiration
    ledger to detect cross-payload replay attempts where a different destination
    or amount reuses the same authorization window.
    """
    payload_data = payment_payload.payload
    effective_expiration_ledger: int = (
        payload_data.signature_expiration_ledger
        if payload_data.signature_expiration_ledger is not None
        else payload_data.expiration_ledger
    )
    return (
        f"{payload_data.network}:{payload_data.payer}:"
        f"{payload_data.ledger}:{effective_expiration_ledger}"
    )


def parse_positive_atomic_amount(raw_amount_value: int | str) -> int | None:
    """Parse an atomic integer string or int and ensure it is strictly positive."""
    if isinstance(raw_amount_value, bool):
        return None
    if isinstance(raw_amount_value, int):
        return raw_amount_value if raw_amount_value > 0 else None

    stripped_value: str = raw_amount_value.strip()
    if not stripped_value or not stripped_value.isdigit():
        return None

    parsed_integer: int = int(stripped_value)
    return parsed_integer if parsed_integer > 0 else None


@dataclass(frozen=True)
class _PreparedSorobanTransaction:
    """Prepared Soroban transaction envelope and metadata computed before submission."""

    final_xdr: str
    preserved_tx_hash: str
    settled_amount_int: int
    expiration_ledger: int
    nonce_replay_key: str


class BaseStellarVerifier:
    """Shared verification and idempotent settlement logic for Stellar schemes."""

    expected_scheme: Scheme

    def __init__(
        self,
        config: VerifierConfig | None = None,
        rpc_client: SorobanRpcClientPort | None = None,
        sponsor_keypair: Keypair | None = None,
        sponsor_sequence: int = 1,
        max_confirmation_polls: int = 5,
        poll_interval_seconds: float = 0.0,
    ) -> None:
        if max_confirmation_polls <= 0:
            raise ValueError("max_confirmation_polls must be a positive integer")
        if poll_interval_seconds < 0.0:
            raise ValueError("poll_interval_seconds must be non-negative")
        self.config: VerifierConfig = config or VerifierConfig()
        self.rpc_client: SorobanRpcClientPort | None = rpc_client
        self.sponsor_keypair: Keypair | None = sponsor_keypair
        self.sponsor_sequence: int = sponsor_sequence
        self.max_confirmation_polls: int = max_confirmation_polls
        self.poll_interval_seconds: float = poll_interval_seconds
        self._settled_responses_by_fingerprint: dict[str, SettleResponse] = {}
        self._consumed_nonce_fingerprints: dict[str, str] = {}
        self._inflight_locks: dict[str, asyncio.Lock] = {}
        self._pending_tx_hashes: dict[str, str] = {}
        self._pending_settled_amounts: dict[str, int] = {}

    def _validate_server_requirement(
        self,
        payment_payload: PaymentPayload,
        server_requirement: PaymentRequirement,
    ) -> VerifyResponse | None:
        req = payment_payload.requirement
        if req.scheme != server_requirement.scheme:
            return self._build_failed_verify_response(
                payment_payload,
                PayGateErrorCode.UNSUPPORTED_SCHEME,
                f"Expected scheme '{server_requirement.scheme}', got '{req.scheme}'",
            )
        if req.network != server_requirement.network:
            return self._build_failed_verify_response(
                payment_payload,
                PayGateErrorCode.UNSUPPORTED_NETWORK,
                f"Expected network '{server_requirement.network}', got '{req.network}'",
            )
        if req.asset != server_requirement.asset:
            return self._build_failed_verify_response(
                payment_payload,
                PayGateErrorCode.INVALID_ADDRESS,
                f"Expected asset '{server_requirement.asset}', got '{req.asset}'",
            )
        if req.pay_to != server_requirement.pay_to:
            return self._build_failed_verify_response(
                payment_payload,
                PayGateErrorCode.INVALID_ADDRESS,
                f"Expected payTo '{server_requirement.pay_to}', got '{req.pay_to}'",
            )
        return None

    @staticmethod
    def _decode_scval(value: stellar_xdr.SCVal) -> Any:
        """Decode a Soroban ``SCVal`` into a typed Python primitive or XDR fallback."""
        if value.type == stellar_xdr.SCValType.SCV_SYMBOL and value.sym is not None:
            return value.sym.sc_symbol.decode("utf-8", errors="replace")
        if value.type == stellar_xdr.SCValType.SCV_STRING and value.str is not None:
            try:
                return scval.from_string(value).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PaygateProtocolError(
                    PayGateErrorCode.INVALID_PAYLOAD,
                    f"Malformed UTF-8 in Soroban SCV_STRING: {exc}",
                ) from exc
        if value.type == stellar_xdr.SCValType.SCV_ADDRESS:
            return scval.from_address(value).address
        if value.type == stellar_xdr.SCValType.SCV_U64:
            return scval.from_uint64(value)
        if value.type == stellar_xdr.SCValType.SCV_I128:
            return scval.from_int128(value)
        return value.to_xdr()

    def _decode_contract_event(
        self,
        evt: stellar_xdr.ContractEvent,
        in_successful_call: bool = True,
    ) -> dict[str, Any] | None:
        if evt.type != stellar_xdr.ContractEventType.CONTRACT or evt.body.v0 is None:
            return None
        contract_id = (
            StrKey.encode_contract(evt.contract_id.contract_id.hash)
            if evt.contract_id is not None
            else ""
        )
        topics: list[Any] = [self._decode_scval(t) for t in evt.body.v0.topics]
        data_val: Any = None
        raw_data = evt.body.v0.data
        if raw_data.type == stellar_xdr.SCValType.SCV_I128:
            data_val = scval.from_int128(raw_data)
        elif raw_data.type == stellar_xdr.SCValType.SCV_MAP and raw_data.map is not None:
            map_dict: dict[str, Any] = {}
            for entry in raw_data.map.sc_map:
                if entry.key.type == stellar_xdr.SCValType.SCV_SYMBOL and entry.key.sym is not None:
                    k = entry.key.sym.sc_symbol.decode("utf-8", errors="replace")
                    if entry.val.type == stellar_xdr.SCValType.SCV_I128:
                        map_dict[k] = scval.from_int128(entry.val)
                    elif entry.val.type == stellar_xdr.SCValType.SCV_U64:
                        map_dict[k] = scval.from_uint64(entry.val)
            data_val = map_dict
        return {
            "type": "contract",
            "in_successful_contract_call": in_successful_call,
            "contract_id": contract_id,
            "topics": topics,
            "data": data_val,
        }

    def _decode_diagnostic_events(self, events_xdr: list[str]) -> list[dict[str, Any]]:
        decoded: list[dict[str, Any]] = []
        for raw_evt in events_xdr:
            try:
                diag = stellar_xdr.DiagnosticEvent.from_xdr(raw_evt)
                decoded_evt = self._decode_contract_event(
                    diag.event, in_successful_call=diag.in_successful_contract_call
                )
                if decoded_evt is not None:
                    decoded.append(decoded_evt)
            except Exception as exc:
                raise PaygateProtocolError(
                    PayGateErrorCode.SETTLEMENT_FAILURE,
                    f"Malformed Soroban simulation diagnostic event XDR: {exc}",
                ) from exc
        return decoded

    def _extract_confirmed_contract_events(
        self, tx_status: TransactionStatusResult
    ) -> list[dict[str, Any]]:
        """Decode confirmed contract events from ``contract_events_xdr`` or ``result_meta_xdr``."""
        if any(op_events for op_events in tx_status.contract_events_xdr):
            decoded: list[dict[str, Any]] = []
            for op_events in tx_status.contract_events_xdr:
                for raw_evt in op_events:
                    try:
                        evt = stellar_xdr.ContractEvent.from_xdr(raw_evt)
                        decoded_evt = self._decode_contract_event(evt, in_successful_call=True)
                        if decoded_evt is not None:
                            decoded.append(decoded_evt)
                    except Exception as exc:
                        raise PaygateProtocolError(
                            PayGateErrorCode.SETTLEMENT_FAILURE,
                            f"Malformed confirmed contract event XDR: {exc}",
                        ) from exc
            return decoded

        if tx_status.result_meta_xdr is not None:
            try:
                meta = stellar_xdr.TransactionMeta.from_xdr(tx_status.result_meta_xdr)
            except Exception as exc:
                raise PaygateProtocolError(
                    PayGateErrorCode.SETTLEMENT_FAILURE,
                    f"Malformed confirmed result_meta_xdr: {exc}",
                ) from exc
            raw_events: list[stellar_xdr.ContractEvent] = []
            if meta.v == 3 and meta.v3 is not None and meta.v3.soroban_meta is not None:
                raw_events = list(meta.v3.soroban_meta.events)
            elif meta.v == 4 and meta.v4 is not None:
                for op_meta in meta.v4.operations:
                    raw_events.extend(op_meta.events)
            else:
                raise PaygateProtocolError(
                    PayGateErrorCode.SETTLEMENT_FAILURE,
                    f"Unsupported or incomplete confirmed TransactionMeta version v{meta.v}",
                )
            decoded_meta: list[dict[str, Any]] = []
            for evt in raw_events:
                decoded_evt = self._decode_contract_event(evt, in_successful_call=True)
                if decoded_evt is not None:
                    decoded_meta.append(decoded_evt)
            return decoded_meta

        if tx_status.diagnostic_events_xdr:
            # Decode to detect malformed XDR, but never accept diagnostic events alone as proof.
            self._decode_diagnostic_events(tx_status.diagnostic_events_xdr)
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                "Confirmed transaction lacks authoritative contract event metadata "
                "(diagnostic events alone are insufficient)",
            )

        raise PaygateProtocolError(
            PayGateErrorCode.SETTLEMENT_FAILURE,
            "Confirmed transaction response lacks contract event metadata",
        )

    def _verify_confirmed_transaction(
        self,
        tx_status: TransactionStatusResult,
        payment_payload: PaymentPayload,
        expected_tx_hash: str,
        settled_amount_int: int,
        effective_expiration: int,
    ) -> None:
        """Independently verify confirmed on-chain transaction hash, ledger, network, and event."""
        if not tx_status.is_confirmed or tx_status.ledger is None or tx_status.ledger <= 0:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                "Transaction is not confirmed with a valid ledger sequence",
            )
        if tx_status.transaction_hash.lower() != expected_tx_hash.lower():
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Confirmed transaction hash '{tx_status.transaction_hash}' does not match "
                f"expected '{expected_tx_hash}'",
            )
        if tx_status.ledger > effective_expiration:
            raise PaygateProtocolError(
                PayGateErrorCode.EXPIRED_AUTHORIZATION,
                f"Confirmed ledger {tx_status.ledger} exceeds expiration {effective_expiration}",
            )

        expected_passphrase = _NETWORK_PASSPHRASES.get(payment_payload.requirement.network)
        if expected_passphrase is None:
            raise PaygateProtocolError(
                PayGateErrorCode.UNSUPPORTED_NETWORK,
                f"Unsupported network '{payment_payload.requirement.network}'",
            )
        if tx_status.envelope_xdr is not None:
            try:
                confirmed_env = TransactionBuilder.from_xdr(
                    tx_status.envelope_xdr, expected_passphrase
                )
                env_hash = confirmed_env.hash().hex()
            except Exception as exc:
                raise PaygateProtocolError(
                    PayGateErrorCode.SETTLEMENT_FAILURE,
                    f"Malformed confirmed envelope_xdr: {exc}",
                ) from exc
            if env_hash.lower() != expected_tx_hash.lower():
                raise PaygateProtocolError(
                    PayGateErrorCode.UNSUPPORTED_NETWORK,
                    "Confirmed envelope_xdr network/hash does not match expected transaction hash",
                )

        asset_contract = payment_payload.requirement.asset.strip()
        if asset_contract == "native":
            asset_contract = Asset.native().contract_id(expected_passphrase)

        confirmed_events = self._extract_confirmed_contract_events(tx_status)
        scan_simulation_events_for_transfer(
            simulation_events=confirmed_events,
            expected_asset_contract=asset_contract,
            expected_payer=payment_payload.payload.payer,
            expected_pay_to=payment_payload.requirement.pay_to,
            expected_amount=settled_amount_int,
            allow_upto_ceiling=False,
        )

    def _effective_expiration_ledger(self, payment_payload: PaymentPayload) -> int:
        payload_data = payment_payload.payload
        if payload_data.signature_expiration_ledger is not None:
            return min(payload_data.expiration_ledger, payload_data.signature_expiration_ledger)
        return payload_data.expiration_ledger

    def _validate_settlement_bounds(
        self,
        payment_payload: PaymentPayload,
        settled_amount_int: int,
        server_requirement: PaymentRequirement | None,
        min_amount: int | str | None,
    ) -> SettleResponse | None:
        if server_requirement is not None:
            if self.expected_scheme == Scheme.EXACT:
                server_amt = parse_positive_atomic_amount(server_requirement.amount)
                if server_amt is None or settled_amount_int != server_amt:
                    return self._build_failed_settle_response(
                        payment_payload,
                        PayGateErrorCode.AMOUNT_MISMATCH,
                        f"Exact scheme requires server amount {server_requirement.amount}, "
                        f"got {settled_amount_int}",
                    )
            elif self.expected_scheme == Scheme.UPTO:
                server_ceiling = parse_positive_atomic_amount(server_requirement.amount)
                if server_ceiling is None or settled_amount_int > server_ceiling:
                    return self._build_failed_settle_response(
                        payment_payload,
                        PayGateErrorCode.EXCEEDS_MAX_UPTO,
                        f"Requested amount {settled_amount_int} exceeds server ceiling",
                    )
        if min_amount is not None:
            parsed_min = parse_positive_atomic_amount(min_amount)
            if parsed_min is None or settled_amount_int < parsed_min:
                return self._build_failed_settle_response(
                    payment_payload,
                    PayGateErrorCode.AMOUNT_MISMATCH,
                    f"Settled amount {settled_amount_int} is below minimum {min_amount}",
                )
        return None

    async def _poll_confirmation(
        self,
        rpc_client: SorobanRpcClientPort,
        payment_payload: PaymentPayload,
        payload_fingerprint: str,
        tx_hash: str,
        settled_amount_int: int,
    ) -> SettleResponse:
        for attempt in range(self.max_confirmation_polls):
            if attempt > 0 and self.poll_interval_seconds > 0.0:
                await asyncio.sleep(self.poll_interval_seconds)
            try:
                tx_status = await rpc_client.get_transaction(tx_hash)
            except PaygateProtocolError as exc:
                self._pending_tx_hashes[payload_fingerprint] = tx_hash
                self._pending_settled_amounts[payload_fingerprint] = settled_amount_int
                return SettleResponse(
                    success=False,
                    scheme=payment_payload.requirement.scheme,
                    network=payment_payload.requirement.network,
                    payer=payment_payload.payload.payer,
                    transaction_hash=tx_hash,
                    settled_amount=None,
                    error_code=exc.code,
                    error_reason=(
                        f"RPC unavailable during confirmation for {tx_hash}; "
                        "retry with same payload to reconcile"
                    ),
                )

            if tx_status.is_confirmed:
                self._pending_tx_hashes.pop(payload_fingerprint, None)
                self._pending_settled_amounts.pop(payload_fingerprint, None)
                try:
                    self._verify_confirmed_transaction(
                        tx_status=tx_status,
                        payment_payload=payment_payload,
                        expected_tx_hash=tx_hash,
                        settled_amount_int=settled_amount_int,
                        effective_expiration=self._effective_expiration_ledger(payment_payload),
                    )
                except PaygateProtocolError as exc:
                    return self._build_failed_settle_response(
                        payment_payload, exc.code, exc.detail or str(exc)
                    )
                response = SettleResponse(
                    success=True,
                    scheme=payment_payload.requirement.scheme,
                    network=payment_payload.requirement.network,
                    payer=payment_payload.payload.payer,
                    transaction_hash=tx_status.transaction_hash,
                    settled_amount=str(settled_amount_int),
                )
                self._settled_responses_by_fingerprint[payload_fingerprint] = response
                return response

            if tx_status.status == SorobanTransactionStatus.FAILED:
                self._pending_tx_hashes.pop(payload_fingerprint, None)
                self._pending_settled_amounts.pop(payload_fingerprint, None)
                return self._build_failed_settle_response(
                    payment_payload,
                    PayGateErrorCode.SETTLEMENT_FAILURE,
                    f"Soroban transaction {tx_hash} failed on-chain",
                )

            effective_expiration = self._effective_expiration_ledger(payment_payload)
            if (
                tx_status.status == SorobanTransactionStatus.NOT_FOUND
                and tx_status.latest_ledger > effective_expiration
            ):
                self._pending_tx_hashes.pop(payload_fingerprint, None)
                self._pending_settled_amounts.pop(payload_fingerprint, None)
                return self._build_failed_settle_response(
                    payment_payload,
                    PayGateErrorCode.EXPIRED_AUTHORIZATION,
                    f"Pending transaction {tx_hash} expired at ledger {effective_expiration} "
                    f"(latest ledger {tx_status.latest_ledger})",
                )

        # Still NOT_FOUND after polling budget: preserve tx_hash for idempotent reconciliation
        self._pending_tx_hashes[payload_fingerprint] = tx_hash
        self._pending_settled_amounts[payload_fingerprint] = settled_amount_int
        return SettleResponse(
            success=False,
            scheme=payment_payload.requirement.scheme,
            network=payment_payload.requirement.network,
            payer=payment_payload.payload.payer,
            transaction_hash=tx_hash,
            settled_amount=None,
            error_code=PayGateErrorCode.SETTLEMENT_FAILURE,
            error_reason=(
                f"Transaction {tx_hash} confirmation pending (NOT_FOUND); "
                "retry with same payload to reconcile"
            ),
        )

    async def settle_async(
        self,
        payment_payload: PaymentPayload,
        current_ledger: int | None = None,
        requested_amount: int | str | None = None,
        server_requirement: PaymentRequirement | None = None,
        min_amount: int | str | None = None,
        rpc_client: SorobanRpcClientPort | None = None,
    ) -> SettleResponse:
        """Asynchronously verify, simulate, submit, and confirm Soroban SEP-41 settlement."""
        payload_fingerprint = compute_payload_fingerprint(payment_payload)
        nonce_replay_key = compute_nonce_replay_key(payment_payload)
        lock = self._inflight_locks.setdefault(nonce_replay_key, asyncio.Lock())

        async with lock:
            if server_requirement is not None:
                req_failure = self._validate_server_requirement(payment_payload, server_requirement)
                if req_failure is not None:
                    return self._build_failed_settle_response(
                        payment_payload,
                        req_failure.error_code or PayGateErrorCode.INVALID_PAYLOAD,
                        req_failure.error_reason or "Payload mismatched server requirement",
                    )

            cached = self._settled_responses_by_fingerprint.get(payload_fingerprint)
            if cached is not None:
                if requested_amount is not None and cached.settled_amount is not None:
                    parsed_req = parse_positive_atomic_amount(requested_amount)
                    if parsed_req is None or str(parsed_req) != cached.settled_amount:
                        return self._build_failed_settle_response(
                            payment_payload,
                            PayGateErrorCode.INVALID_PAYLOAD,
                            "Payload already settled with a different metered usage amount",
                        )
                if cached.settled_amount is not None:
                    bounds_failure = self._validate_settlement_bounds(
                        payment_payload=payment_payload,
                        settled_amount_int=int(cached.settled_amount),
                        server_requirement=server_requirement,
                        min_amount=min_amount,
                    )
                    if bounds_failure is not None:
                        return bounds_failure
                return cached

            active_rpc = rpc_client or self.rpc_client
            if active_rpc is None:
                return self._build_failed_settle_response(
                    payment_payload,
                    PayGateErrorCode.SETTLEMENT_FAILURE,
                    "No SorobanRpcClientPort configured for async settlement",
                )

            # Resume polling if this payload already has a preserved tx_hash (timeout/NOT_FOUND)
            preserved_hash = self._pending_tx_hashes.get(payload_fingerprint)
            if preserved_hash is not None:
                pending_amt = self._pending_settled_amounts[payload_fingerprint]
                if requested_amount is not None:
                    parsed_req = parse_positive_atomic_amount(requested_amount)
                    if parsed_req is None or parsed_req != pending_amt:
                        return self._build_failed_settle_response(
                            payment_payload,
                            PayGateErrorCode.INVALID_PAYLOAD,
                            "Payload has a pending settlement with a different usage amount",
                        )
                bounds_failure = self._validate_settlement_bounds(
                    payment_payload=payment_payload,
                    settled_amount_int=pending_amt,
                    server_requirement=server_requirement,
                    min_amount=min_amount,
                )
                if bounds_failure is not None:
                    return bounds_failure
                return await self._poll_confirmation(
                    rpc_client=active_rpc,
                    payment_payload=payment_payload,
                    payload_fingerprint=payload_fingerprint,
                    tx_hash=preserved_hash,
                    settled_amount_int=pending_amt,
                )

            effective_requested = requested_amount
            prep_or_failure = await self._prepare_soroban_transaction(
                rpc_client=active_rpc,
                payment_payload=payment_payload,
                current_ledger=current_ledger,
                requested_amount=effective_requested,
                server_requirement=server_requirement,
                min_amount=min_amount,
            )
            if isinstance(prep_or_failure, SettleResponse):
                return prep_or_failure

            self._consumed_nonce_fingerprints[prep_or_failure.nonce_replay_key] = (
                payload_fingerprint
            )
            self._pending_tx_hashes[payload_fingerprint] = prep_or_failure.preserved_tx_hash
            self._pending_settled_amounts[payload_fingerprint] = prep_or_failure.settled_amount_int

            # 7. Submit once; on ambiguous timeout/transport error, proceed to get_transaction
            try:
                send_res = await active_rpc.send_transaction(prep_or_failure.final_xdr)
            except PaygateProtocolError:
                return await self._poll_confirmation(
                    rpc_client=active_rpc,
                    payment_payload=payment_payload,
                    payload_fingerprint=payload_fingerprint,
                    tx_hash=prep_or_failure.preserved_tx_hash,
                    settled_amount_int=prep_or_failure.settled_amount_int,
                )

            if send_res.status == SorobanSendStatus.ERROR:
                self._pending_tx_hashes.pop(payload_fingerprint, None)
                self._pending_settled_amounts.pop(payload_fingerprint, None)
                return self._build_failed_settle_response(
                    payment_payload,
                    PayGateErrorCode.SETTLEMENT_FAILURE,
                    send_res.error_result_xdr or "Soroban RPC rejected transaction (ERROR)",
                )

            if (
                send_res.transaction_hash is not None
                and send_res.transaction_hash.strip().lower()
                != prep_or_failure.preserved_tx_hash.lower()
            ):
                # Preserve pending local hash so retry reconciles without resubmission.
                return SettleResponse(
                    success=False,
                    scheme=payment_payload.requirement.scheme,
                    network=payment_payload.requirement.network,
                    payer=payment_payload.payload.payer,
                    transaction_hash=prep_or_failure.preserved_tx_hash,
                    settled_amount=None,
                    error_code=PayGateErrorCode.SETTLEMENT_FAILURE,
                    error_reason=(
                        f"Soroban RPC sendTransaction returned mismatched hash "
                        f"'{send_res.transaction_hash}' (expected "
                        f"'{prep_or_failure.preserved_tx_hash}'); retry with same payload "
                        "to reconcile"
                    ),
                )

            if send_res.status == SorobanSendStatus.TRY_AGAIN_LATER:
                return await self._poll_confirmation(
                    rpc_client=active_rpc,
                    payment_payload=payment_payload,
                    payload_fingerprint=payload_fingerprint,
                    tx_hash=prep_or_failure.preserved_tx_hash,
                    settled_amount_int=prep_or_failure.settled_amount_int,
                )

            return await self._poll_confirmation(
                rpc_client=active_rpc,
                payment_payload=payment_payload,
                payload_fingerprint=payload_fingerprint,
                tx_hash=prep_or_failure.preserved_tx_hash,
                settled_amount_int=prep_or_failure.settled_amount_int,
            )

    async def _prepare_soroban_transaction(
        self,
        rpc_client: SorobanRpcClientPort,
        payment_payload: PaymentPayload,
        current_ledger: int | None,
        requested_amount: int | str | None,
        server_requirement: PaymentRequirement | None,
        min_amount: int | str | None,
    ) -> _PreparedSorobanTransaction | SettleResponse:
        """Validate, inspect, simulate, and prepare a Soroban transaction before submission."""
        effective_requested = requested_amount
        if self.expected_scheme == Scheme.EXACT and server_requirement is not None:
            effective_requested = server_requirement.amount

        # 2. Verify RPC network matches payload network
        expected_passphrase = _NETWORK_PASSPHRASES.get(payment_payload.requirement.network)
        if expected_passphrase is None:
            return self._build_failed_settle_response(
                payment_payload,
                PayGateErrorCode.UNSUPPORTED_NETWORK,
                f"Unsupported network '{payment_payload.requirement.network}'",
            )

        try:
            rpc_passphrase = await rpc_client.get_network()
        except PaygateProtocolError as exc:
            return self._build_failed_settle_response(
                payment_payload, exc.code, exc.detail or str(exc)
            )
        if rpc_passphrase != expected_passphrase:
            return self._build_failed_settle_response(
                payment_payload,
                PayGateErrorCode.UNSUPPORTED_NETWORK,
                f"Soroban RPC network '{rpc_passphrase}' mismatches '{expected_passphrase}'",
            )

        effective_ledger = current_ledger
        if effective_ledger is None:
            try:
                effective_ledger = await rpc_client.get_latest_ledger()
            except PaygateProtocolError as exc:
                return self._build_failed_settle_response(
                    payment_payload, exc.code, exc.detail or str(exc)
                )

        # 3. Domain policy & ledger window checks
        verify_res: VerifyResponse = self.verify(
            payment_payload=payment_payload,
            current_ledger=effective_ledger,
            requested_amount=effective_requested,
        )
        if not verify_res.success:
            return self._build_failed_settle_response(
                payment_payload,
                verify_res.error_code or PayGateErrorCode.INVALID_PAYLOAD,
                verify_res.error_reason or "Payment verification failed",
            )

        settled_amount_int = (
            int(str(effective_requested).strip())
            if effective_requested is not None
            else int(payment_payload.requirement.amount.strip())
        )
        bounds_failure = self._validate_settlement_bounds(
            payment_payload=payment_payload,
            settled_amount_int=settled_amount_int,
            server_requirement=server_requirement,
            min_amount=min_amount,
        )
        if bounds_failure is not None:
            return bounds_failure

        if self.config.force_settlement_failure:
            return self._build_failed_settle_response(
                payment_payload,
                PayGateErrorCode.SETTLEMENT_FAILURE,
                "Simulated Soroban RPC settlement submission failure",
            )

        # 4. S2-02 Cryptographic XDR & SEP-41 inspection
        payload_data = payment_payload.payload
        asset_contract = payment_payload.requirement.asset.strip()
        if asset_contract == "native":
            asset_contract = Asset.native().contract_id(expected_passphrase)

        candidate_envelope_xdr: str
        allow_upto = self.expected_scheme == Scheme.UPTO
        expected_xdr_amount = (
            int(payment_payload.requirement.amount.strip()) if allow_upto else settled_amount_int
        )
        try:
            if payload_data.fee_mode == FeeMode.SPONSORED:
                if not payload_data.authorization_entry_xdr:
                    return self._build_failed_settle_response(
                        payment_payload,
                        PayGateErrorCode.INVALID_PAYLOAD,
                        "Sponsored Soroban settlement requires authorization_entry_xdr",
                    )
                expected_nonce_int = int(payload_data.nonce.strip()) if payload_data.nonce else None
                verify_soroban_authorization_entry(
                    entry_xdr=payload_data.authorization_entry_xdr,
                    network_passphrase=expected_passphrase,
                    expected_asset_contract=asset_contract,
                    expected_payer=payload_data.payer,
                    expected_pay_to=payment_payload.requirement.pay_to,
                    expected_amount=expected_xdr_amount,
                    allow_upto_ceiling=allow_upto,
                    current_ledger=effective_ledger,
                    expected_nonce=expected_nonce_int,
                )
                auth_entry = stellar_xdr.SorobanAuthorizationEntry.from_xdr(
                    payload_data.authorization_entry_xdr.strip()
                )
                sponsor_kp = self.sponsor_keypair or Keypair.from_public_key(payload_data.payer)
                candidate_env = (
                    TransactionBuilder(
                        source_account=Account(sponsor_kp.public_key, self.sponsor_sequence),
                        network_passphrase=expected_passphrase,
                        base_fee=100,
                    )
                    .append_invoke_contract_function_op(
                        contract_id=asset_contract,
                        function_name="transfer",
                        parameters=[
                            scval.to_address(payload_data.payer),
                            scval.to_address(payment_payload.requirement.pay_to),
                            scval.to_int128(settled_amount_int),
                        ],
                        auth=[auth_entry],
                    )
                    .set_timeout(payment_payload.requirement.max_timeout_seconds)
                    .build()
                )
                candidate_envelope_xdr = candidate_env.to_xdr()
            else:
                if not payload_data.transaction_envelope_xdr:
                    return self._build_failed_settle_response(
                        payment_payload,
                        PayGateErrorCode.INVALID_PAYLOAD,
                        "Unsponsored Soroban settlement requires transaction_envelope_xdr",
                    )
                inspect_soroban_transfer_transaction(
                    xdr_string=payload_data.transaction_envelope_xdr,
                    network_passphrase=expected_passphrase,
                    expected_asset_contract=asset_contract,
                    expected_payer=payload_data.payer,
                    expected_pay_to=payment_payload.requirement.pay_to,
                    expected_amount=settled_amount_int,
                    allow_upto_ceiling=False,
                )
                candidate_envelope_xdr = payload_data.transaction_envelope_xdr.strip()
        except PaygateProtocolError as exc:
            return self._build_failed_settle_response(
                payment_payload, exc.code, exc.detail or str(exc)
            )

        # 5. Simulate & scan simulation events
        try:
            sim_res = await rpc_client.simulate_transaction(candidate_envelope_xdr)
        except PaygateProtocolError as exc:
            return self._build_failed_settle_response(
                payment_payload, exc.code, exc.detail or str(exc)
            )
        if not sim_res.is_success:
            return self._build_failed_settle_response(
                payment_payload,
                PayGateErrorCode.SETTLEMENT_FAILURE,
                sim_res.error or "Soroban transaction simulation failed or requires restore",
            )

        try:
            decoded_events = self._decode_diagnostic_events(sim_res.events)
            scan_simulation_events_for_transfer(
                simulation_events=decoded_events,
                expected_asset_contract=asset_contract,
                expected_payer=payload_data.payer,
                expected_pay_to=payment_payload.requirement.pay_to,
                expected_amount=settled_amount_int,
                allow_upto_ceiling=False,
            )
        except PaygateProtocolError as exc:
            return self._build_failed_settle_response(
                payment_payload, exc.code, exc.detail or str(exc)
            )

        # 6. Prepare envelope (sponsored) & compute real tx_hash BEFORE send_transaction
        final_xdr = candidate_envelope_xdr
        if payload_data.fee_mode == FeeMode.SPONSORED:
            try:
                final_xdr = await rpc_client.prepare_transaction(
                    candidate_envelope_xdr, simulation_result=sim_res
                )
            except PaygateProtocolError as exc:
                return self._build_failed_settle_response(
                    payment_payload, exc.code, exc.detail or str(exc)
                )
            if self.sponsor_keypair is not None:
                prepared_env = TransactionBuilder.from_xdr(final_xdr, expected_passphrase)
                prepared_env.sign(self.sponsor_keypair)
                final_xdr = prepared_env.to_xdr()

        final_env = TransactionBuilder.from_xdr(final_xdr, expected_passphrase)
        preserved_tx_hash = final_env.hash().hex()

        return _PreparedSorobanTransaction(
            final_xdr=final_xdr,
            preserved_tx_hash=preserved_tx_hash,
            settled_amount_int=settled_amount_int,
            expiration_ledger=self._effective_expiration_ledger(payment_payload),
            nonce_replay_key=compute_nonce_replay_key(payment_payload),
        )

    def verify(
        self,
        payment_payload: PaymentPayload,
        current_ledger: int | None = None,
        requested_amount: int | str | None = None,
    ) -> VerifyResponse:
        """Validate a payment payload before settlement."""
        raise NotImplementedError

    def _build_failed_verify_response(
        self,
        payment_payload: PaymentPayload,
        error_code: PayGateErrorCode,
        error_reason: str,
    ) -> VerifyResponse:
        return VerifyResponse(
            success=False,
            scheme=payment_payload.requirement.scheme,
            network=payment_payload.requirement.network,
            payer=payment_payload.payload.payer,
            error_code=error_code,
            error_reason=error_reason,
        )

    def _build_failed_settle_response(
        self,
        payment_payload: PaymentPayload,
        error_code: PayGateErrorCode,
        error_reason: str,
    ) -> SettleResponse:
        return SettleResponse(
            success=False,
            scheme=payment_payload.requirement.scheme,
            network=payment_payload.requirement.network,
            payer=payment_payload.payload.payer,
            transaction_hash=None,
            settled_amount=None,
            error_code=error_code,
            error_reason=error_reason,
        )

    def _validate_common_invariants(
        self,
        payment_payload: PaymentPayload,
        current_ledger: int | None,
    ) -> VerifyResponse | None:
        requirement = payment_payload.requirement
        payload_data = payment_payload.payload

        # 1. Protocol version check
        if payment_payload.x402_version != 2:
            return self._build_failed_verify_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.INVALID_X402_VERSION,
                error_reason=(f"Unsupported x402 protocol version: {payment_payload.x402_version}"),
            )

        # 2. Scheme check
        if requirement.scheme != self.expected_scheme.value:
            return self._build_failed_verify_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.UNSUPPORTED_SCHEME,
                error_reason=(
                    f"Verifier expects scheme '{self.expected_scheme.value}', "
                    f"received '{requirement.scheme}'"
                ),
            )

        # 3. Network compatibility and consistency check
        if (
            requirement.network not in self.config.supported_networks
            or payload_data.network not in self.config.supported_networks
            or requirement.network != payload_data.network
        ):
            return self._build_failed_verify_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.UNSUPPORTED_NETWORK,
                error_reason=(
                    f"Unsupported or mismatched Stellar network: "
                    f"requirement='{requirement.network}', payload='{payload_data.network}'"
                ),
            )

        # 4. Address validation (payer, pay_to, asset)
        if not is_valid_stellar_address(
            payload_data.payer,
            allow_muxed_account=True,
            allow_native_keyword=False,
        ):
            return self._build_failed_verify_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.INVALID_ADDRESS,
                error_reason=f"Invalid Stellar payer address: '{payload_data.payer}'",
            )

        if not is_valid_stellar_address(
            requirement.pay_to,
            allow_muxed_account=True,
            allow_native_keyword=False,
        ):
            return self._build_failed_verify_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.INVALID_ADDRESS,
                error_reason=f"Invalid Stellar destination address: '{requirement.pay_to}'",
            )

        if not is_valid_stellar_address(
            requirement.asset,
            allow_muxed_account=False,
            allow_native_keyword=True,
            allow_classic_account=False,
        ):
            return self._build_failed_verify_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.INVALID_ADDRESS,
                error_reason=f"Invalid Stellar asset identifier: '{requirement.asset}'",
            )

        # 5. Fee sponsorship mode and fee ceiling check
        if payload_data.fee_mode == FeeMode.UNSPONSORED:
            if not self.config.allow_unsponsored_fees:
                return self._build_failed_verify_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.INVALID_PAYLOAD,
                    error_reason="Unsponsored fee mode is disabled by verifier policy",
                )
        elif (
            payload_data.fee_mode == FeeMode.SPONSORED and not requirement.extra.are_fees_sponsored
        ):
            return self._build_failed_verify_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.INVALID_PAYLOAD,
                error_reason=(
                    "Requirement specifies unsponsored fees, but payload claims sponsored feeMode"
                ),
            )

        configured_fee_stroops: int | None = requirement.extra.max_transaction_fee_stroops
        if configured_fee_stroops is not None:
            is_smart_account: bool = payload_data.payer.startswith("C")
            applicable_ceiling: int = (
                self.config.smart_account_fee_ceiling_stroops
                if is_smart_account
                else self.config.classic_account_fee_ceiling_stroops
            )
            if configured_fee_stroops <= 0 or configured_fee_stroops > applicable_ceiling:
                return self._build_failed_verify_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.INVALID_PAYLOAD,
                    error_reason=(
                        f"Configured maxTransactionFeeStroops ({configured_fee_stroops}) "
                        f"exceeds ceiling ({applicable_ceiling})"
                    ),
                )

        # 6. Ledger window & clock-skew validation
        if current_ledger is not None:
            effective_expiration_ledger: int = (
                payload_data.signature_expiration_ledger
                if payload_data.signature_expiration_ledger is not None
                else payload_data.expiration_ledger
            )

            if (
                payload_data.expiration_ledger <= current_ledger
                or effective_expiration_ledger <= current_ledger
                or payload_data.expiration_ledger <= payload_data.ledger
            ):
                return self._build_failed_verify_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.EXPIRED_AUTHORIZATION,
                    error_reason=(
                        f"Authorization expired at ledger {effective_expiration_ledger} "
                        f"(current ledger {current_ledger})"
                    ),
                )

            if (
                payload_data.valid_after_ledger is not None
                and current_ledger < payload_data.valid_after_ledger
            ):
                return self._build_failed_verify_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.CLOCK_SKEW_EXCEEDED,
                    error_reason=(
                        f"Current ledger {current_ledger} is earlier than "
                        f"validAfterLedger {payload_data.valid_after_ledger}"
                    ),
                )

            max_ledger_offset: int = math.ceil(
                requirement.max_timeout_seconds / SECONDS_PER_STELLAR_LEDGER
            )
            max_allowed_expiration_ledger: int = (
                current_ledger + max_ledger_offset + self.config.skew_tolerance_ledgers
            )
            ledger_delta: int = payload_data.ledger - current_ledger

            if (
                abs(ledger_delta) > self.config.skew_tolerance_ledgers
                or effective_expiration_ledger > max_allowed_expiration_ledger
            ):
                return self._build_failed_verify_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.CLOCK_SKEW_EXCEEDED,
                    error_reason=(
                        f"Ledger skew or expiration window exceeded tolerance "
                        f"(tolerance={self.config.skew_tolerance_ledgers} ledgers)"
                    ),
                )
        else:
            effective_expiration_ledger = (
                payload_data.signature_expiration_ledger
                if payload_data.signature_expiration_ledger is not None
                else payload_data.expiration_ledger
            )
            if (
                payload_data.expiration_ledger <= payload_data.ledger
                or effective_expiration_ledger <= payload_data.ledger
            ):
                return self._build_failed_verify_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.EXPIRED_AUTHORIZATION,
                    error_reason=(
                        f"Authorization expiration ledger ({effective_expiration_ledger}) "
                        f"must exceed creation ledger ({payload_data.ledger})"
                    ),
                )
            if (
                payload_data.valid_after_ledger is not None
                and payload_data.ledger < payload_data.valid_after_ledger
            ):
                return self._build_failed_verify_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.CLOCK_SKEW_EXCEEDED,
                    error_reason=(
                        f"Creation ledger {payload_data.ledger} is earlier than "
                        f"validAfterLedger {payload_data.valid_after_ledger}"
                    ),
                )

        # 7. Cross-payload nonce replay detection
        payload_fingerprint: str = compute_payload_fingerprint(payment_payload)
        nonce_replay_key: str = compute_nonce_replay_key(payment_payload)
        existing_fingerprint: str | None = self._consumed_nonce_fingerprints.get(nonce_replay_key)
        if existing_fingerprint is not None and existing_fingerprint != payload_fingerprint:
            return self._build_failed_verify_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.INVALID_PAYLOAD,
                error_reason="Cross-payload authorization nonce replay detected",
            )

        return None


class ExactVerifier(BaseStellarVerifier):
    """Concrete verification and settlement engine for the fixed-price ``exact`` scheme."""

    expected_scheme: Scheme = Scheme.EXACT

    def verify(
        self,
        payment_payload: PaymentPayload,
        current_ledger: int | None = None,
        requested_amount: int | str | None = None,
    ) -> VerifyResponse:
        """Verify an ``exact`` payment payload against protocol and amount rules."""
        common_failure = self._validate_common_invariants(
            payment_payload=payment_payload,
            current_ledger=current_ledger,
        )
        if common_failure is not None:
            return common_failure

        authorized_amount: int | None = parse_positive_atomic_amount(
            payment_payload.requirement.amount
        )
        if authorized_amount is None:
            return self._build_failed_verify_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.AMOUNT_MISMATCH,
                error_reason=(
                    f"Requirement amount must be a positive integer string, "
                    f"got '{payment_payload.requirement.amount}'"
                ),
            )

        if requested_amount is not None:
            parsed_requested_amount: int | None = parse_positive_atomic_amount(requested_amount)
            if parsed_requested_amount is None or parsed_requested_amount != authorized_amount:
                return self._build_failed_verify_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.AMOUNT_MISMATCH,
                    error_reason=(
                        f"Exact scheme requires amount {authorized_amount}, "
                        f"but requested amount was '{requested_amount}'"
                    ),
                )

        return VerifyResponse(
            success=True,
            scheme=payment_payload.requirement.scheme,
            network=payment_payload.requirement.network,
            payer=payment_payload.payload.payer,
        )

    def settle(
        self,
        payment_payload: PaymentPayload,
        current_ledger: int | None = None,
        requested_amount: int | str | None = None,
    ) -> SettleResponse:
        """Verify and settle an ``exact`` payment payload idempotently."""
        payload_fingerprint: str = compute_payload_fingerprint(payment_payload)
        cached_settlement: SettleResponse | None = self._settled_responses_by_fingerprint.get(
            payload_fingerprint
        )
        if cached_settlement is not None:
            return cached_settlement

        verification_result: VerifyResponse = self.verify(
            payment_payload=payment_payload,
            current_ledger=current_ledger,
            requested_amount=requested_amount,
        )
        if not verification_result.success:
            return self._build_failed_settle_response(
                payment_payload=payment_payload,
                error_code=verification_result.error_code or PayGateErrorCode.INVALID_PAYLOAD,
                error_reason=verification_result.error_reason or "Payment verification failed",
            )

        if self.config.force_settlement_failure:
            return self._build_failed_settle_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.SETTLEMENT_FAILURE,
                error_reason="Simulated Soroban RPC settlement submission failure",
            )

        nonce_replay_key: str = compute_nonce_replay_key(payment_payload)
        self._consumed_nonce_fingerprints[nonce_replay_key] = payload_fingerprint

        settlement_response = SettleResponse(
            success=True,
            scheme=payment_payload.requirement.scheme,
            network=payment_payload.requirement.network,
            payer=payment_payload.payload.payer,
            transaction_hash=payload_fingerprint,
            settled_amount=str(int(payment_payload.requirement.amount.strip())),
        )
        self._settled_responses_by_fingerprint[payload_fingerprint] = settlement_response
        return settlement_response


class UptoVerifier(BaseStellarVerifier):
    """Concrete verification and settlement engine for the metered ``upto`` scheme."""

    expected_scheme: Scheme = Scheme.UPTO

    def verify(
        self,
        payment_payload: PaymentPayload,
        current_ledger: int | None = None,
        requested_amount: int | str | None = None,
    ) -> VerifyResponse:
        """Verify an ``upto`` payment payload and ensure requested usage is within ceiling."""
        common_failure = self._validate_common_invariants(
            payment_payload=payment_payload,
            current_ledger=current_ledger,
        )
        if common_failure is not None:
            return common_failure

        authorized_ceiling_amount: int | None = parse_positive_atomic_amount(
            payment_payload.requirement.amount
        )
        if authorized_ceiling_amount is None:
            return self._build_failed_verify_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.AMOUNT_MISMATCH,
                error_reason=(
                    f"Authorized ceiling amount must be a positive integer string, "
                    f"got '{payment_payload.requirement.amount}'"
                ),
            )

        if requested_amount is not None:
            parsed_requested_amount: int | None = parse_positive_atomic_amount(requested_amount)
            if parsed_requested_amount is None:
                return self._build_failed_verify_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.AMOUNT_MISMATCH,
                    error_reason=(
                        f"Requested settlement amount must be a positive integer, "
                        f"got '{requested_amount}'"
                    ),
                )
            if parsed_requested_amount > authorized_ceiling_amount:
                return self._build_failed_verify_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.EXCEEDS_MAX_UPTO,
                    error_reason=(
                        f"Requested amount ({parsed_requested_amount}) exceeds "
                        f"authorized upto ceiling ({authorized_ceiling_amount})"
                    ),
                )

        return VerifyResponse(
            success=True,
            scheme=payment_payload.requirement.scheme,
            network=payment_payload.requirement.network,
            payer=payment_payload.payload.payer,
        )

    def settle(
        self,
        payment_payload: PaymentPayload,
        current_ledger: int | None = None,
        requested_amount: int | str | None = None,
    ) -> SettleResponse:
        """Verify and settle an ``upto`` payment payload at the requested usage amount."""
        payload_fingerprint: str = compute_payload_fingerprint(payment_payload)
        cached_settlement: SettleResponse | None = self._settled_responses_by_fingerprint.get(
            payload_fingerprint
        )
        if cached_settlement is not None:
            if (
                requested_amount is not None
                and str(requested_amount).strip() != cached_settlement.settled_amount
            ):
                return self._build_failed_settle_response(
                    payment_payload=payment_payload,
                    error_code=PayGateErrorCode.INVALID_PAYLOAD,
                    error_reason=("Payload already settled with a different metered usage amount"),
                )
            return cached_settlement

        verification_result: VerifyResponse = self.verify(
            payment_payload=payment_payload,
            current_ledger=current_ledger,
            requested_amount=requested_amount,
        )
        if not verification_result.success:
            return self._build_failed_settle_response(
                payment_payload=payment_payload,
                error_code=verification_result.error_code or PayGateErrorCode.INVALID_PAYLOAD,
                error_reason=verification_result.error_reason or "Upto payment verification failed",
            )

        if self.config.force_settlement_failure:
            return self._build_failed_settle_response(
                payment_payload=payment_payload,
                error_code=PayGateErrorCode.SETTLEMENT_FAILURE,
                error_reason="Simulated Soroban RPC settlement submission failure",
            )

        effective_settled_amount: int = (
            int(str(requested_amount).strip())
            if requested_amount is not None
            else int(payment_payload.requirement.amount.strip())
        )

        nonce_replay_key: str = compute_nonce_replay_key(payment_payload)
        self._consumed_nonce_fingerprints[nonce_replay_key] = payload_fingerprint

        settlement_response = SettleResponse(
            success=True,
            scheme=payment_payload.requirement.scheme,
            network=payment_payload.requirement.network,
            payer=payment_payload.payload.payer,
            transaction_hash=payload_fingerprint,
            settled_amount=str(effective_settled_amount),
        )
        self._settled_responses_by_fingerprint[payload_fingerprint] = settlement_response
        return settlement_response


_DEFAULT_EXACT_VERIFIER = ExactVerifier()
_DEFAULT_UPTO_VERIFIER = UptoVerifier()


def get_verifier_for_scheme(
    scheme: str | Scheme,
    config: VerifierConfig | None = None,
) -> VerificationPort:
    """Return an ``ExactVerifier`` or ``UptoVerifier`` matching the requested scheme."""
    normalized_scheme: str = scheme.value if isinstance(scheme, Scheme) else scheme
    if config is not None:
        if normalized_scheme == Scheme.UPTO.value:
            return UptoVerifier(config=config)
        return ExactVerifier(config=config)

    if normalized_scheme == Scheme.UPTO.value:
        return _DEFAULT_UPTO_VERIFIER
    return _DEFAULT_EXACT_VERIFIER


def verify_payload(
    payload: PaymentPayload,
    current_ledger: int | None = None,
    requested_amount: int | str | None = None,
    config: VerifierConfig | None = None,
) -> VerifyResponse:
    """Verify a ``PaymentPayload`` using the scheme-appropriate verifier."""
    verifier: VerificationPort = get_verifier_for_scheme(
        scheme=payload.requirement.scheme,
        config=config,
    )
    return verifier.verify(
        payment_payload=payload,
        current_ledger=current_ledger,
        requested_amount=requested_amount,
    )


def settle_payload(
    payload: PaymentPayload,
    current_ledger: int | None = None,
    requested_amount: int | str | None = None,
    config: VerifierConfig | None = None,
) -> SettleResponse:
    """Verify and settle a ``PaymentPayload`` idempotently."""
    verifier: VerificationPort = get_verifier_for_scheme(
        scheme=payload.requirement.scheme,
        config=config,
    )
    return verifier.settle(
        payment_payload=payload,
        current_ledger=current_ledger,
        requested_amount=requested_amount,
    )


class SettlementDriftTracker:
    """Rolling-median settlement drift tracker for ``upto`` metered endpoints.

    Tracks the rolling window of settled atomic amounts against an endpoint's
    advertised ``typical_amount`` to detect sellers whose settled amounts
    consistently exceed their declared typical cost by more than
    ``drift_threshold_ratio`` (default 50%).
    """

    def __init__(
        self,
        drift_threshold_ratio: float = 0.50,
        max_window_size: int = 100,
    ) -> None:
        if drift_threshold_ratio < 0.0:
            raise ValueError("drift_threshold_ratio must be non-negative")
        if max_window_size <= 0:
            raise ValueError("max_window_size must be a positive integer")

        self.drift_threshold_ratio: float = drift_threshold_ratio
        self.max_window_size: int = max_window_size
        self._declared_typical_by_url: dict[str, int] = {}
        self._settled_history_by_url: dict[str, deque[int]] = {}

    def record_settlement(
        self,
        resource_url: str,
        declared_typical_atomic: int | str,
        settled_atomic: int | str,
    ) -> None:
        """Record a single settled atomic amount for a metered resource URL."""
        cleaned_resource_url: str = resource_url.strip()
        if not cleaned_resource_url:
            raise ValueError("resource_url cannot be empty")

        parsed_typical_atomic: int | None = parse_positive_atomic_amount(declared_typical_atomic)
        if parsed_typical_atomic is None:
            raise ValueError(
                "declared_typical_atomic must be a positive integer, "
                f"got '{declared_typical_atomic}'"
            )

        parsed_settled_atomic: int | None = parse_positive_atomic_amount(settled_atomic)
        if parsed_settled_atomic is None:
            raise ValueError(f"settled_atomic must be a positive integer, got '{settled_atomic}'")

        self._declared_typical_by_url[cleaned_resource_url] = parsed_typical_atomic
        history_window: deque[int] | None = self._settled_history_by_url.get(cleaned_resource_url)
        if history_window is None:
            history_window = deque(maxlen=self.max_window_size)
            self._settled_history_by_url[cleaned_resource_url] = history_window
        history_window.append(parsed_settled_atomic)

    def get_rolling_median_atomic(self, resource_url: str) -> int | None:
        """Return the rolling median of settled atomic amounts for ``resource_url``."""
        cleaned_resource_url: str = resource_url.strip()
        history_window: deque[int] | None = self._settled_history_by_url.get(cleaned_resource_url)
        if not history_window:
            return None

        sorted_amounts: list[int] = sorted(history_window)
        sample_count: int = len(sorted_amounts)
        middle_index: int = sample_count // 2
        if sample_count % 2 == 1:
            return sorted_amounts[middle_index]
        return (sorted_amounts[middle_index - 1] + sorted_amounts[middle_index]) // 2

    def is_drifting(self, resource_url: str) -> bool:
        """Return ``True`` when the rolling median exceeds declared typical by > threshold."""
        cleaned_resource_url: str = resource_url.strip()
        rolling_median_atomic: int | None = self.get_rolling_median_atomic(cleaned_resource_url)
        declared_typical_atomic: int | None = self._declared_typical_by_url.get(
            cleaned_resource_url
        )
        if rolling_median_atomic is None or declared_typical_atomic is None:
            return False

        maximum_non_drifting_atomic: float = declared_typical_atomic * (
            1.0 + self.drift_threshold_ratio
        )
        return float(rolling_median_atomic) > maximum_non_drifting_atomic


class OutboxSettlementState(StrEnum):
    """Lifecycle states for an asynchronous pending-settlement outbox record."""

    VERIFIED = "VERIFIED"
    SUBMITTED = "SUBMITTED"
    PENDING = "PENDING"
    SETTLED = "SETTLED"
    DLQ = "DLQ"


@dataclass
class OutboxEntry:
    """In-memory state machine record tracked by :class:`SettlementOutboxManager`."""

    payload_fingerprint: str
    state: OutboxSettlementState
    attempts: int = 0
    settlement_response: SettleResponse | None = None
    last_error: str | None = None
    history: list[OutboxSettlementState] = field(default_factory=list)
    transaction_hash: str | None = None
    nonce_replay_key: str | None = None
    settled_amount_int: int | None = None
    expiration_ledger: int | None = None


RpcSubmissionOutcome = OutboxSettlementState | SettleResponse | str
RpcSubmissionCallback = Callable[
    [PaymentPayload, int],
    RpcSubmissionOutcome | Awaitable[RpcSubmissionOutcome],
]


class SettlementOutboxManager:
    """Asynchronous pending-settlement outbox state machine with per-fingerprint lock coalescing.

    Coalesces concurrent ``settle_async`` requests for the same signed
    ``PaymentPayload`` using per-fingerprint :class:`asyncio.Lock` instances so
    only a single underlying Soroban RPC submission executes. Supports
    multi-poll ``VERIFIED -> SUBMITTED -> PENDING -> SETTLED`` transitions with
    configurable backoff and moves exhausted or unrecoverable submissions into a
    Dead-Letter Queue (``OutboxSettlementState.DLQ``).
    """

    def __init__(
        self,
        config: VerifierConfig | None = None,
        max_poll_attempts: int = 3,
        initial_backoff_seconds: float = 0.0,
        rpc_submit_callback: RpcSubmissionCallback | None = None,
        rpc_client: SorobanRpcClientPort | None = None,
        sponsor_keypair: Keypair | None = None,
        sponsor_sequence: int = 1,
    ) -> None:
        if max_poll_attempts <= 0:
            raise ValueError("max_poll_attempts must be a positive integer")
        if initial_backoff_seconds < 0.0:
            raise ValueError("initial_backoff_seconds must be non-negative")

        self.config: VerifierConfig = config or VerifierConfig()
        self.max_poll_attempts: int = max_poll_attempts
        self.initial_backoff_seconds: float = initial_backoff_seconds
        self.rpc_submit_callback: RpcSubmissionCallback | None = rpc_submit_callback
        self.rpc_client: SorobanRpcClientPort | None = rpc_client
        self.sponsor_keypair: Keypair | None = sponsor_keypair
        self.sponsor_sequence: int = sponsor_sequence
        self.submission_count: int = 0
        self._entries_by_fingerprint: dict[str, OutboxEntry] = {}
        self._locks_by_fingerprint: dict[str, asyncio.Lock] = {}
        self._consumed_nonce_fingerprints: dict[str, str] = {}
        self._verifiers_by_scheme: dict[str, BaseStellarVerifier] = {}

    @property
    def dead_letter_queue(self) -> list[OutboxEntry]:
        """Return all outbox entries currently in the Dead-Letter Queue (``DLQ``) state."""
        return [
            entry
            for entry in self._entries_by_fingerprint.values()
            if entry.state == OutboxSettlementState.DLQ
        ]

    def get_entry(self, payload_fingerprint: str) -> OutboxEntry | None:
        """Retrieve the current :class:`OutboxEntry` for ``payload_fingerprint``."""
        return self._entries_by_fingerprint.get(payload_fingerprint)

    def _get_or_create_lock(self, payload_fingerprint: str) -> asyncio.Lock:
        existing_lock: asyncio.Lock | None = self._locks_by_fingerprint.get(payload_fingerprint)
        if existing_lock is None:
            existing_lock = asyncio.Lock()
            self._locks_by_fingerprint[payload_fingerprint] = existing_lock
        return existing_lock

    @staticmethod
    def _record_state_transition(
        entry: OutboxEntry,
        next_state: OutboxSettlementState,
    ) -> None:
        entry.state = next_state
        if not entry.history or entry.history[-1] != next_state:
            entry.history.append(next_state)

    async def _invoke_rpc_callback(
        self,
        payment_payload: PaymentPayload,
        attempt_number: int,
    ) -> RpcSubmissionOutcome:
        assert self.rpc_submit_callback is not None
        callback_result = self.rpc_submit_callback(payment_payload, attempt_number)
        if inspect.isawaitable(callback_result):
            return await callback_result
        return callback_result

    def _get_verifier(self, scheme: str) -> BaseStellarVerifier:
        verifier = self._verifiers_by_scheme.get(scheme)
        if verifier is None:
            verifier = (
                UptoVerifier(
                    config=self.config,
                    rpc_client=self.rpc_client,
                    sponsor_keypair=self.sponsor_keypair,
                    sponsor_sequence=self.sponsor_sequence,
                    max_confirmation_polls=self.max_poll_attempts,
                    poll_interval_seconds=self.initial_backoff_seconds,
                )
                if scheme == Scheme.UPTO.value
                else ExactVerifier(
                    config=self.config,
                    rpc_client=self.rpc_client,
                    sponsor_keypair=self.sponsor_keypair,
                    sponsor_sequence=self.sponsor_sequence,
                    max_confirmation_polls=self.max_poll_attempts,
                    poll_interval_seconds=self.initial_backoff_seconds,
                )
            )
            verifier._consumed_nonce_fingerprints = self._consumed_nonce_fingerprints
            self._verifiers_by_scheme[scheme] = verifier
        return verifier

    async def _poll_outbox_confirmation(
        self,
        rpc_client: SorobanRpcClientPort,
        verifier: BaseStellarVerifier,
        payment_payload: PaymentPayload,
        outbox_entry: OutboxEntry,
    ) -> SettleResponse:
        tx_hash = outbox_entry.transaction_hash
        assert tx_hash is not None
        settled_amount_int = outbox_entry.settled_amount_int or int(
            payment_payload.requirement.amount.strip()
        )
        effective_expiration = (
            outbox_entry.expiration_ledger
            if outbox_entry.expiration_ledger is not None
            else verifier._effective_expiration_ledger(payment_payload)
        )

        for attempt in range(1, self.max_poll_attempts + 1):
            outbox_entry.attempts += 1
            if attempt > 1 and self.initial_backoff_seconds > 0.0:
                await asyncio.sleep(self.initial_backoff_seconds * (2 ** (attempt - 2)))
            try:
                tx_status = await rpc_client.get_transaction(tx_hash)
            except PaygateProtocolError as exc:
                self._record_state_transition(outbox_entry, OutboxSettlementState.PENDING)
                outbox_entry.last_error = exc.detail or str(exc)
                return SettleResponse(
                    success=False,
                    scheme=payment_payload.requirement.scheme,
                    network=payment_payload.requirement.network,
                    payer=payment_payload.payload.payer,
                    transaction_hash=tx_hash,
                    settled_amount=None,
                    error_code=exc.code,
                    error_reason=(
                        f"RPC unavailable during confirmation for {tx_hash}; "
                        "retry with same payload to reconcile"
                    ),
                )

            if tx_status.is_confirmed:
                try:
                    verifier._verify_confirmed_transaction(
                        tx_status=tx_status,
                        payment_payload=payment_payload,
                        expected_tx_hash=tx_hash,
                        settled_amount_int=settled_amount_int,
                        effective_expiration=effective_expiration,
                    )
                except PaygateProtocolError as exc:
                    failed_confirm = verifier._build_failed_settle_response(
                        payment_payload, exc.code, exc.detail or str(exc)
                    )
                    outbox_entry.settlement_response = failed_confirm
                    outbox_entry.last_error = failed_confirm.error_reason
                    self._record_state_transition(outbox_entry, OutboxSettlementState.DLQ)
                    return failed_confirm
                confirmed_resp = SettleResponse(
                    success=True,
                    scheme=payment_payload.requirement.scheme,
                    network=payment_payload.requirement.network,
                    payer=payment_payload.payload.payer,
                    transaction_hash=tx_status.transaction_hash,
                    settled_amount=str(settled_amount_int),
                )
                outbox_entry.settlement_response = confirmed_resp
                outbox_entry.last_error = None
                self._record_state_transition(outbox_entry, OutboxSettlementState.SETTLED)
                return confirmed_resp

            if tx_status.status == SorobanTransactionStatus.FAILED:
                failed_resp = verifier._build_failed_settle_response(
                    payment_payload,
                    PayGateErrorCode.SETTLEMENT_FAILURE,
                    f"Soroban transaction {tx_hash} failed on-chain",
                )
                outbox_entry.settlement_response = failed_resp
                outbox_entry.last_error = failed_resp.error_reason
                self._record_state_transition(outbox_entry, OutboxSettlementState.DLQ)
                return failed_resp

            if (
                tx_status.status == SorobanTransactionStatus.NOT_FOUND
                and tx_status.latest_ledger > effective_expiration
            ):
                expired_resp = verifier._build_failed_settle_response(
                    payment_payload,
                    PayGateErrorCode.EXPIRED_AUTHORIZATION,
                    f"Pending transaction {tx_hash} expired at ledger {effective_expiration} "
                    f"(latest ledger {tx_status.latest_ledger})",
                )
                outbox_entry.settlement_response = expired_resp
                outbox_entry.last_error = expired_resp.error_reason
                self._record_state_transition(outbox_entry, OutboxSettlementState.DLQ)
                return expired_resp

        self._record_state_transition(outbox_entry, OutboxSettlementState.PENDING)
        outbox_entry.last_error = (
            f"Transaction {tx_hash} confirmation pending (NOT_FOUND); "
            "retry with same payload to reconcile"
        )
        return SettleResponse(
            success=False,
            scheme=payment_payload.requirement.scheme,
            network=payment_payload.requirement.network,
            payer=payment_payload.payload.payer,
            transaction_hash=tx_hash,
            settled_amount=None,
            error_code=PayGateErrorCode.SETTLEMENT_FAILURE,
            error_reason=outbox_entry.last_error,
        )

    async def _settle_with_soroban_rpc(
        self,
        rpc_client: SorobanRpcClientPort,
        verifier: BaseStellarVerifier,
        payment_payload: PaymentPayload,
        payload_fingerprint: str,
        nonce_replay_key: str,
        current_ledger: int | None,
        requested_amount: int | str | None,
        server_requirement: PaymentRequirement | None,
        min_amount: int | str | None,
    ) -> SettleResponse:
        if server_requirement is not None:
            req_failure = verifier._validate_server_requirement(payment_payload, server_requirement)
            if req_failure is not None:
                return verifier._build_failed_settle_response(
                    payment_payload,
                    req_failure.error_code or PayGateErrorCode.INVALID_PAYLOAD,
                    req_failure.error_reason or "Payload mismatched server requirement",
                )

        existing_entry = self._entries_by_fingerprint.get(payload_fingerprint)
        if existing_entry is not None:
            if (
                existing_entry.state == OutboxSettlementState.SETTLED
                and existing_entry.settlement_response is not None
            ):
                settled_str = existing_entry.settlement_response.settled_amount
                if requested_amount is not None and settled_str is not None:
                    parsed_req = parse_positive_atomic_amount(requested_amount)
                    if parsed_req is None or str(parsed_req) != settled_str:
                        return verifier._build_failed_settle_response(
                            payment_payload,
                            PayGateErrorCode.INVALID_PAYLOAD,
                            "Payload already settled with a different metered usage amount",
                        )
                if settled_str is not None:
                    bounds_failure = verifier._validate_settlement_bounds(
                        payment_payload=payment_payload,
                        settled_amount_int=int(settled_str),
                        server_requirement=server_requirement,
                        min_amount=min_amount,
                    )
                    if bounds_failure is not None:
                        return bounds_failure
                return existing_entry.settlement_response

            if (
                existing_entry.state == OutboxSettlementState.DLQ
                and existing_entry.settlement_response is not None
            ):
                if existing_entry.settled_amount_int is not None:
                    if requested_amount is not None:
                        parsed_req = parse_positive_atomic_amount(requested_amount)
                        if parsed_req is None or parsed_req != existing_entry.settled_amount_int:
                            return verifier._build_failed_settle_response(
                                payment_payload,
                                PayGateErrorCode.INVALID_PAYLOAD,
                                "Payload already failed with a different usage amount",
                            )
                    bounds_failure = verifier._validate_settlement_bounds(
                        payment_payload=payment_payload,
                        settled_amount_int=existing_entry.settled_amount_int,
                        server_requirement=server_requirement,
                        min_amount=min_amount,
                    )
                    if bounds_failure is not None:
                        return bounds_failure
                return existing_entry.settlement_response

            if existing_entry.transaction_hash is not None:
                pending_amt = existing_entry.settled_amount_int or int(
                    payment_payload.requirement.amount.strip()
                )
                if requested_amount is not None:
                    parsed_req = parse_positive_atomic_amount(requested_amount)
                    if parsed_req is None or parsed_req != pending_amt:
                        return verifier._build_failed_settle_response(
                            payment_payload,
                            PayGateErrorCode.INVALID_PAYLOAD,
                            "Payload has a pending settlement with a different usage amount",
                        )
                bounds_failure = verifier._validate_settlement_bounds(
                    payment_payload=payment_payload,
                    settled_amount_int=pending_amt,
                    server_requirement=server_requirement,
                    min_amount=min_amount,
                )
                if bounds_failure is not None:
                    return bounds_failure
                return await self._poll_outbox_confirmation(
                    rpc_client=rpc_client,
                    verifier=verifier,
                    payment_payload=payment_payload,
                    outbox_entry=existing_entry,
                )

        # Phase 1: Verify, simulate, prepare, and store tx_hash BEFORE send_transaction
        prep_or_failure = await verifier._prepare_soroban_transaction(
            rpc_client=rpc_client,
            payment_payload=payment_payload,
            current_ledger=current_ledger,
            requested_amount=requested_amount,
            server_requirement=server_requirement,
            min_amount=min_amount,
        )
        if isinstance(prep_or_failure, SettleResponse):
            dlq_entry = OutboxEntry(
                payload_fingerprint=payload_fingerprint,
                state=OutboxSettlementState.DLQ,
                attempts=0,
                settlement_response=prep_or_failure,
                last_error=prep_or_failure.error_reason,
                history=[OutboxSettlementState.DLQ],
                nonce_replay_key=nonce_replay_key,
            )
            self._entries_by_fingerprint[payload_fingerprint] = dlq_entry
            return prep_or_failure

        outbox_entry = OutboxEntry(
            payload_fingerprint=payload_fingerprint,
            state=OutboxSettlementState.VERIFIED,
            attempts=0,
            history=[OutboxSettlementState.VERIFIED],
            transaction_hash=prep_or_failure.preserved_tx_hash,
            nonce_replay_key=prep_or_failure.nonce_replay_key,
            settled_amount_int=prep_or_failure.settled_amount_int,
            expiration_ledger=prep_or_failure.expiration_ledger,
        )
        self._entries_by_fingerprint[payload_fingerprint] = outbox_entry
        self._consumed_nonce_fingerprints[prep_or_failure.nonce_replay_key] = payload_fingerprint

        self.submission_count += 1
        self._record_state_transition(outbox_entry, OutboxSettlementState.SUBMITTED)

        try:
            send_res = await rpc_client.send_transaction(prep_or_failure.final_xdr)
        except PaygateProtocolError as exc:
            outbox_entry.last_error = exc.detail or str(exc)
            self._record_state_transition(outbox_entry, OutboxSettlementState.PENDING)
            return await self._poll_outbox_confirmation(
                rpc_client=rpc_client,
                verifier=verifier,
                payment_payload=payment_payload,
                outbox_entry=outbox_entry,
            )

        if send_res.status == SorobanSendStatus.ERROR:
            outbox_entry.transaction_hash = None
            err_resp = verifier._build_failed_settle_response(
                payment_payload,
                PayGateErrorCode.SETTLEMENT_FAILURE,
                send_res.error_result_xdr or "Soroban RPC rejected transaction (ERROR)",
            )
            outbox_entry.settlement_response = err_resp
            outbox_entry.last_error = err_resp.error_reason
            self._record_state_transition(outbox_entry, OutboxSettlementState.DLQ)
            return err_resp

        if (
            send_res.transaction_hash is not None
            and send_res.transaction_hash.strip().lower()
            != prep_or_failure.preserved_tx_hash.lower()
        ):
            # Preserve pending local hash so retry reconciles without resubmission.
            mismatch_reason = (
                f"Soroban RPC sendTransaction returned mismatched hash "
                f"'{send_res.transaction_hash}' (expected "
                f"'{prep_or_failure.preserved_tx_hash}'); retry with same payload to reconcile"
            )
            outbox_entry.last_error = mismatch_reason
            self._record_state_transition(outbox_entry, OutboxSettlementState.PENDING)
            return SettleResponse(
                success=False,
                scheme=payment_payload.requirement.scheme,
                network=payment_payload.requirement.network,
                payer=payment_payload.payload.payer,
                transaction_hash=prep_or_failure.preserved_tx_hash,
                settled_amount=None,
                error_code=PayGateErrorCode.SETTLEMENT_FAILURE,
                error_reason=mismatch_reason,
            )

        self._record_state_transition(outbox_entry, OutboxSettlementState.PENDING)
        return await self._poll_outbox_confirmation(
            rpc_client=rpc_client,
            verifier=verifier,
            payment_payload=payment_payload,
            outbox_entry=outbox_entry,
        )

    async def settle_async(
        self,
        payment_payload: PaymentPayload,
        current_ledger: int | None = None,
        requested_amount: int | str | None = None,
        server_requirement: PaymentRequirement | None = None,
        min_amount: int | str | None = None,
        rpc_client: SorobanRpcClientPort | None = None,
    ) -> SettleResponse:
        """Coalesce concurrent settlement calls and drive the outbox state machine."""
        payload_fingerprint: str = compute_payload_fingerprint(payment_payload)
        nonce_replay_key: str = compute_nonce_replay_key(payment_payload)
        nonce_lock: asyncio.Lock = self._get_or_create_lock(nonce_replay_key)
        active_rpc = rpc_client or self.rpc_client

        async with nonce_lock:
            if active_rpc is not None:
                verifier = self._get_verifier(payment_payload.requirement.scheme)
                return await self._settle_with_soroban_rpc(
                    rpc_client=active_rpc,
                    verifier=verifier,
                    payment_payload=payment_payload,
                    payload_fingerprint=payload_fingerprint,
                    nonce_replay_key=nonce_replay_key,
                    current_ledger=current_ledger,
                    requested_amount=requested_amount,
                    server_requirement=server_requirement,
                    min_amount=min_amount,
                )

            existing_entry: OutboxEntry | None = self._entries_by_fingerprint.get(
                payload_fingerprint
            )
            if (
                existing_entry is not None
                and existing_entry.settlement_response is not None
                and existing_entry.state
                in (OutboxSettlementState.SETTLED, OutboxSettlementState.DLQ)
            ):
                return existing_entry.settlement_response

            legacy_verifier: VerificationPort = get_verifier_for_scheme(
                scheme=payment_payload.requirement.scheme,
                config=self.config,
            )
            verification_result: VerifyResponse = legacy_verifier.verify(
                payment_payload=payment_payload,
                current_ledger=current_ledger,
                requested_amount=requested_amount,
            )
            if not verification_result.success:
                failed_verify_settle = SettleResponse(
                    success=False,
                    scheme=payment_payload.requirement.scheme,
                    network=payment_payload.requirement.network,
                    payer=payment_payload.payload.payer,
                    error_code=verification_result.error_code or PayGateErrorCode.INVALID_PAYLOAD,
                    error_reason=verification_result.error_reason or "Payment verification failed",
                )
                dlq_entry = OutboxEntry(
                    payload_fingerprint=payload_fingerprint,
                    state=OutboxSettlementState.DLQ,
                    attempts=0,
                    settlement_response=failed_verify_settle,
                    last_error=failed_verify_settle.error_reason,
                    history=[OutboxSettlementState.DLQ],
                )
                self._entries_by_fingerprint[payload_fingerprint] = dlq_entry
                return failed_verify_settle

            outbox_entry = OutboxEntry(
                payload_fingerprint=payload_fingerprint,
                state=OutboxSettlementState.VERIFIED,
                attempts=0,
                history=[OutboxSettlementState.VERIFIED],
            )
            self._entries_by_fingerprint[payload_fingerprint] = outbox_entry

            self.submission_count += 1
            self._record_state_transition(outbox_entry, OutboxSettlementState.SUBMITTED)

            if self.rpc_submit_callback is None:
                outbox_entry.attempts = 1
                direct_settlement: SettleResponse = legacy_verifier.settle(
                    payment_payload=payment_payload,
                    current_ledger=current_ledger,
                    requested_amount=requested_amount,
                )
                outbox_entry.settlement_response = direct_settlement
                if direct_settlement.success:
                    self._record_state_transition(outbox_entry, OutboxSettlementState.SETTLED)
                else:
                    outbox_entry.last_error = direct_settlement.error_reason
                    self._record_state_transition(outbox_entry, OutboxSettlementState.DLQ)
                return direct_settlement

            for attempt_number in range(1, self.max_poll_attempts + 1):
                outbox_entry.attempts = attempt_number
                try:
                    outcome = await self._invoke_rpc_callback(payment_payload, attempt_number)
                except Exception as exc:
                    outbox_entry.last_error = str(exc)
                    if (
                        attempt_number < self.max_poll_attempts
                        and self.initial_backoff_seconds > 0.0
                    ):
                        await asyncio.sleep(
                            self.initial_backoff_seconds * (2 ** (attempt_number - 1))
                        )
                    continue

                if isinstance(outcome, SettleResponse):
                    outbox_entry.settlement_response = outcome
                    if outcome.success:
                        self._record_state_transition(outbox_entry, OutboxSettlementState.SETTLED)
                    else:
                        outbox_entry.last_error = outcome.error_reason
                        self._record_state_transition(outbox_entry, OutboxSettlementState.DLQ)
                    return outcome

                normalized_outcome: str = (
                    outcome.value
                    if isinstance(outcome, OutboxSettlementState)
                    else str(outcome).upper()
                )
                if normalized_outcome == OutboxSettlementState.PENDING.value:
                    self._record_state_transition(outbox_entry, OutboxSettlementState.PENDING)
                    if (
                        attempt_number < self.max_poll_attempts
                        and self.initial_backoff_seconds > 0.0
                    ):
                        await asyncio.sleep(
                            self.initial_backoff_seconds * (2 ** (attempt_number - 1))
                        )
                    continue

                if normalized_outcome == OutboxSettlementState.SETTLED.value:
                    confirmed_settlement: SettleResponse = legacy_verifier.settle(
                        payment_payload=payment_payload,
                        current_ledger=current_ledger,
                        requested_amount=requested_amount,
                    )
                    outbox_entry.settlement_response = confirmed_settlement
                    if confirmed_settlement.success:
                        self._record_state_transition(outbox_entry, OutboxSettlementState.SETTLED)
                    else:
                        outbox_entry.last_error = confirmed_settlement.error_reason
                        self._record_state_transition(outbox_entry, OutboxSettlementState.DLQ)
                    return confirmed_settlement

                outbox_entry.last_error = f"Unrecoverable RPC settlement state: {outcome}"
                break

            exhausted_error_reason: str = (
                outbox_entry.last_error
                or f"Settlement remained PENDING after {self.max_poll_attempts} polling attempts"
            )
            dlq_settlement_response = SettleResponse(
                success=False,
                scheme=payment_payload.requirement.scheme,
                network=payment_payload.requirement.network,
                payer=payment_payload.payload.payer,
                error_code=PayGateErrorCode.SETTLEMENT_FAILURE,
                error_reason=exhausted_error_reason,
            )
            outbox_entry.settlement_response = dlq_settlement_response
            outbox_entry.last_error = exhausted_error_reason
            self._record_state_transition(outbox_entry, OutboxSettlementState.DLQ)
            return dlq_settlement_response


__all__ = [
    "VerifierConfig",
    "VerificationPort",
    "SorobanRpcClientPort",
    "ExactVerifier",
    "UptoVerifier",
    "SettlementDriftTracker",
    "OutboxSettlementState",
    "OutboxEntry",
    "SettlementOutboxManager",
    "is_valid_stellar_address",
    "calculate_padded_resource_fee_stroops",
    "compute_payload_fingerprint",
    "get_verifier_for_scheme",
    "verify_payload",
    "settle_payload",
]
