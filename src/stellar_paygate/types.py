"""Core domain models for stellar-paygate-py.

This module defines the enums, error class, and Pydantic v2 models that represent
the *protocol* objects exchanged via HTTP 402 headers.  No web‑framework or
network imports are used – the module lives purely in the *Core* layer.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# Enums & error taxonomy
# ---------------------------------------------------------------------------


class Scheme(StrEnum):
    """Supported payment schemes.

    * ``exact`` – payer must send exactly the amount advertised.
    * ``upto`` – payer may send any amount up to the advertised ceiling.
    """

    EXACT = "exact"
    UPTO = "upto"


class FeeMode(StrEnum):
    """Transaction fee sponsorship mode.

    * ``sponsored`` – the server pays the transaction fee.
    * ``unsponsored`` – the payer covers the fee.
    """

    SPONSORED = "sponsored"
    UNSPONSORED = "unsponsored"


class PayGateErrorCode(StrEnum):
    """Machine‑readable error identifiers used in protocol messages.

    The list mirrors the taxonomy used throughout the project and is kept
    deliberately short for the core layer – additional codes can be added as
    the protocol evolves.
    """

    # Structural / payload errors
    INVALID_X402_VERSION = "invalid_x402_version"
    UNSUPPORTED_SCHEME = "unsupported_scheme"
    UNSUPPORTED_NETWORK = "unsupported_network"
    INVALID_HEADER = "invalid_header"
    INVALID_PAYLOAD = "invalid_payload"
    INVALID_ADDRESS = "invalid_address"
    EXPIRED_AUTHORIZATION = "expired_authorization"
    CLOCK_SKEW_EXCEEDED = "clock_skew_exceeded"
    AMOUNT_MISMATCH = "amount_mismatch"
    EXCEEDS_MAX_UPTO = "exceeds_max_upto"
    SETTLEMENT_FAILURE = "settlement_failure"


class PaygateProtocolError(Exception):
    """Exception that carries a :class:`PayGateErrorCode` and an optional detail.

    It is raised by the codec helpers when a header cannot be decoded or when a
    model fails validation.
    """

    def __init__(self, code: PayGateErrorCode, detail: str | None = None) -> None:
        message = f"[{code.value}] {detail}" if detail else f"[{code.value}]"
        super().__init__(message)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------
# Core Pydantic models
# ---------------------------------------------------------------------------


class ResourceInfo(BaseModel):
    """Metadata about the protected HTTP resource."""

    model_config = ConfigDict(populate_by_name=True)

    url: str
    description: str | None = None
    mime_type: str | None = Field(default=None, alias="mimeType")


class DiscoveryPricingExtension(BaseModel):
    """Discovery catalog pricing metadata distinguishing typical cost from upto ceiling."""

    model_config = ConfigDict(populate_by_name=True)

    model: Literal["exact", "upto"] = "upto"
    unit: str = "request"
    typical_amount: str = Field(..., alias="typicalAmount")
    note: str | None = None


class StellarExtraConfig(BaseModel):
    """Stellar‑specific configuration that lives inside ``PaymentRequirement``."""

    model_config = ConfigDict(populate_by_name=True)

    are_fees_sponsored: bool = Field(default=True, alias="areFeesSponsored")
    upto_contract: str | None = Field(default=None, alias="uptoContract")
    upto_profile: str | None = Field(default=None, alias="uptoProfile")
    max_transaction_fee_stroops: int | None = Field(default=None, alias="maxTransactionFeeStroops")
    pricing: DiscoveryPricingExtension | None = None


class PaymentRequirement(BaseModel):
    """A single payment option advertised in a ``PAYMENT-REQUIRED`` challenge."""

    model_config = ConfigDict(populate_by_name=True)

    scheme: Literal["exact", "upto"] = "exact"
    network: str
    amount: str = Field(..., description="Atomic integer units (e.g., stroops)")
    asset: str = Field(..., description="SEP‑41 contract C‑address")
    pay_to: str = Field(..., alias="payTo", description="Destination G‑, C‑ or M‑address")
    max_timeout_seconds: int = Field(
        default=60,
        alias="maxTimeoutSeconds",
        ge=5,
        le=600,
    )
    extra: StellarExtraConfig = Field(default_factory=StellarExtraConfig)


class PaymentRequired(BaseModel):
    """Wire representation of the HTTP 402 ``PAYMENT-REQUIRED`` header."""

    model_config = ConfigDict(populate_by_name=True)

    x402_version: int = Field(default=2, alias="x402Version")
    error: str | None = None
    resource: ResourceInfo
    accepts: list[PaymentRequirement]


class StellarPaymentPayloadData(BaseModel):
    """Inner payload carried inside the ``PAYMENT-SIGNATURE`` header."""

    model_config = ConfigDict(populate_by_name=True)

    payer: str  # G‑, C‑ or M‑address
    network: str
    ledger: int = Field(..., alias="ledger")
    expiration_ledger: int = Field(..., alias="expirationLedger")
    fee_mode: FeeMode = Field(..., alias="feeMode")
    valid_after_ledger: int | None = Field(default=None, alias="validAfterLedger")
    signature_expiration_ledger: int | None = Field(default=None, alias="signatureExpirationLedger")
    authorization_entry_xdr: str | None = Field(default=None, alias="authorizationEntryXdr")
    transaction_envelope_xdr: str | None = Field(default=None, alias="transactionEnvelopeXdr")
    nonce: str | None = Field(default=None, alias="nonce")

    @field_validator("authorization_entry_xdr", "transaction_envelope_xdr", "nonce")
    @classmethod
    def _reject_blank_optional_strings(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Optional XDR/nonce string fields cannot be blank when provided")
        return value

    @model_validator(mode="after")
    def _validate_xdr_exclusivity(self) -> StellarPaymentPayloadData:
        if self.authorization_entry_xdr is not None and self.transaction_envelope_xdr is not None:
            raise ValueError(
                "authorization_entry_xdr and transaction_envelope_xdr are mutually exclusive"
            )
        return self


def _validate_64_hex_hash(tx_hash: str) -> str:
    cleaned = tx_hash.strip().lower()
    if len(cleaned) != 64:
        raise ValueError(f"Transaction hash must be 64 hex characters, got length {len(cleaned)}")
    try:
        int(cleaned, 16)
    except ValueError as exc:
        raise ValueError("Transaction hash must contain only hexadecimal characters") from exc
    return cleaned


class SorobanSendStatus(StrEnum):
    """Status values returned by Soroban RPC ``sendTransaction``."""

    PENDING = "PENDING"
    DUPLICATE = "DUPLICATE"
    TRY_AGAIN_LATER = "TRY_AGAIN_LATER"
    ERROR = "ERROR"


class SorobanTransactionStatus(StrEnum):
    """Status values returned by Soroban RPC ``getTransaction``."""

    SUCCESS = "SUCCESS"
    NOT_FOUND = "NOT_FOUND"
    FAILED = "FAILED"


class SimulationResult(BaseModel):
    """Typed result DTO mirroring Soroban RPC ``SimulateTransactionResponse``."""

    model_config = ConfigDict(populate_by_name=True, frozen=True)

    latest_ledger: int = Field(..., ge=0, alias="latestLedger")
    transaction_data: str | None = Field(default=None, alias="transactionData")
    min_resource_fee: int | None = Field(default=None, ge=0, alias="minResourceFee")
    events: list[str] = Field(default_factory=list)
    results_xdr: list[str] = Field(default_factory=list, alias="resultsXdr")
    restore_required: bool = Field(default=False, alias="restoreRequired")
    error: str | None = None

    @field_validator("error", "transaction_data")
    @classmethod
    def _reject_blank_strings(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("String field cannot be blank when provided")
        return value

    @property
    def is_success(self) -> bool:
        """Return ``True`` only when simulation succeeded without errors or restore preamble."""
        return (
            self.error is None
            and not self.restore_required
            and self.transaction_data is not None
            and self.min_resource_fee is not None
        )


class SendTransactionResult(BaseModel):
    """Typed result DTO mirroring Soroban RPC ``SendTransactionResponse``."""

    model_config = ConfigDict(populate_by_name=True, frozen=True)

    status: SorobanSendStatus
    transaction_hash: str | None = Field(default=None, alias="transactionHash")
    latest_ledger: int = Field(..., ge=0, alias="latestLedger")
    latest_ledger_close_time: int | None = Field(default=None, ge=0, alias="latestLedgerCloseTime")
    error_result_xdr: str | None = Field(default=None, alias="errorResultXdr")
    diagnostic_events_xdr: list[str] = Field(default_factory=list, alias="diagnosticEventsXdr")

    @model_validator(mode="after")
    def _validate_submission_invariants(self) -> SendTransactionResult:
        if self.transaction_hash is not None:
            object.__setattr__(
                self, "transaction_hash", _validate_64_hex_hash(self.transaction_hash)
            )
        if (
            self.status in (SorobanSendStatus.PENDING, SorobanSendStatus.DUPLICATE)
            and self.transaction_hash is None
        ):
            raise ValueError(
                f"Submission status '{self.status.value}' requires a non-empty transaction_hash"
            )
        return self

    @property
    def is_accepted(self) -> bool:
        """Return ``True`` when the RPC node accepted or already holds the transaction."""
        return (
            self.status in (SorobanSendStatus.PENDING, SorobanSendStatus.DUPLICATE)
            and self.transaction_hash is not None
        )


class TransactionStatusResult(BaseModel):
    """Typed result DTO mirroring Soroban RPC ``GetTransactionResponse``."""

    model_config = ConfigDict(populate_by_name=True, frozen=True)

    status: SorobanTransactionStatus
    transaction_hash: str = Field(..., alias="transactionHash")
    latest_ledger: int = Field(..., ge=0, alias="latestLedger")
    ledger: int | None = Field(default=None, ge=1)
    application_order: int | None = Field(default=None, ge=0, alias="applicationOrder")
    fee_bump: bool = Field(default=False, alias="feeBump")
    envelope_xdr: str | None = Field(default=None, alias="envelopeXdr")
    result_xdr: str | None = Field(default=None, alias="resultXdr")
    result_meta_xdr: str | None = Field(default=None, alias="resultMetaXdr")
    diagnostic_events_xdr: list[str] = Field(default_factory=list, alias="diagnosticEventsXdr")
    contract_events_xdr: list[list[str]] = Field(default_factory=list, alias="contractEventsXdr")
    transaction_events_xdr: list[str] = Field(default_factory=list, alias="transactionEventsXdr")

    @model_validator(mode="after")
    def _validate_status_invariants(self) -> TransactionStatusResult:
        object.__setattr__(self, "transaction_hash", _validate_64_hex_hash(self.transaction_hash))
        if self.status == SorobanTransactionStatus.SUCCESS and self.ledger is None:
            raise ValueError("Confirmed SUCCESS transaction must include a ledger sequence")
        return self

    @property
    def is_confirmed(self) -> bool:
        """Return ``True`` only when the transaction is confirmed on-chain."""
        return self.status == SorobanTransactionStatus.SUCCESS and self.ledger is not None


class PaymentPayload(BaseModel):
    """Top‑level wrapper that adds protocol version information."""

    model_config = ConfigDict(populate_by_name=True)

    x402_version: int = Field(default=2, alias="x402Version")
    requirement: PaymentRequirement
    payload: StellarPaymentPayloadData


class VerifyResponse(BaseModel):
    """Result of verification (pre‑settlement) returned via ``PAYMENT-RESPONSE``
    when ``success`` is ``false``.
    """

    model_config = ConfigDict(populate_by_name=True)

    success: bool
    scheme: Literal["exact", "upto"]
    network: str
    payer: str
    error_reason: str | None = Field(default=None, alias="errorReason")
    error_code: PayGateErrorCode | None = Field(default=None, alias="errorCode")


class SettleResponse(BaseModel):
    """Result of a successful settlement (``success`` is ``true``)."""

    model_config = ConfigDict(populate_by_name=True)

    success: bool
    scheme: Literal["exact", "upto"]
    network: str
    payer: str
    transaction_hash: str | None = Field(default=None, alias="transactionHash")
    settled_amount: str | None = Field(default=None, alias="settledAmount")
    error_reason: str | None = Field(default=None, alias="errorReason")
    error_code: PayGateErrorCode | None = Field(default=None, alias="errorCode")


SettlementResponse = SettleResponse


@dataclass
class FaultInjectionConfig:
    """Deterministic knobs for offline fault injection in tests.

    The fields are deliberately simple – they are consumed by the simulation
    helpers in ``fault_harness.py``.
    """

    ledger_skew: int = 0
    allow_unsponsored_fees: bool = True
    force_settlement_failure: bool = False
    override_settled_amount: int | None = None
    duplicate_delivery_count: int = 0
