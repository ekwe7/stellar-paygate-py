"""Live Soroban JSON-RPC adapter wrapping ``stellar_sdk.SorobanServerAsync``."""

from __future__ import annotations

from typing import Self

from stellar_sdk import (
    Network,
    TransactionBuilder,
    TransactionEnvelope,
)
from stellar_sdk.client.aiohttp_client import AiohttpClient
from stellar_sdk.soroban_rpc import (
    GetTransactionStatus,
    SendTransactionStatus,
    SimulateTransactionResponse,
)
from stellar_sdk.soroban_server_async import SorobanServerAsync

from .types import (
    PayGateErrorCode,
    PaygateProtocolError,
    SendTransactionResult,
    SimulationResult,
    SorobanSendStatus,
    SorobanTransactionStatus,
    TransactionStatusResult,
)

_SEND_STATUS_MAP: dict[SendTransactionStatus, SorobanSendStatus] = {
    SendTransactionStatus.PENDING: SorobanSendStatus.PENDING,
    SendTransactionStatus.DUPLICATE: SorobanSendStatus.DUPLICATE,
    SendTransactionStatus.TRY_AGAIN_LATER: SorobanSendStatus.TRY_AGAIN_LATER,
    SendTransactionStatus.ERROR: SorobanSendStatus.ERROR,
}

_GET_TX_STATUS_MAP: dict[GetTransactionStatus, SorobanTransactionStatus] = {
    GetTransactionStatus.SUCCESS: SorobanTransactionStatus.SUCCESS,
    GetTransactionStatus.NOT_FOUND: SorobanTransactionStatus.NOT_FOUND,
    GetTransactionStatus.FAILED: SorobanTransactionStatus.FAILED,
}


class LiveSorobanRpcAdapter:
    """Async ``SorobanRpcClientPort`` adapter backed by ``stellar_sdk.SorobanServerAsync``.

    Enforces explicit network passphrase matching, validates XDR inputs and RPC
    responses into typed S2-01 DTOs, and never blindly retries ``send_transaction``
    on transport timeouts or errors.
    """

    def __init__(
        self,
        server_url: str = "https://soroban-testnet.stellar.org:443",
        network_passphrase: str = Network.TESTNET_NETWORK_PASSPHRASE,
        server: SorobanServerAsync | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        cleaned_url = server_url.strip()
        if not cleaned_url:
            raise ValueError("server_url cannot be empty")
        cleaned_passphrase = network_passphrase.strip()
        if not cleaned_passphrase:
            raise ValueError("network_passphrase cannot be empty")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")

        self.server_url: str = cleaned_url
        self.network_passphrase: str = cleaned_passphrase
        self.timeout_seconds: float = timeout_seconds
        self._owns_server: bool = server is None
        self._server: SorobanServerAsync = (
            server
            if server is not None
            else SorobanServerAsync(
                server_url=cleaned_url,
                client=AiohttpClient(request_timeout=timeout_seconds),
            )
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the underlying ``SorobanServerAsync`` HTTP client if owned."""
        if self._owns_server:
            await self._server.close()

    def _parse_transaction_envelope(self, envelope_xdr: str) -> TransactionEnvelope:
        cleaned_xdr = envelope_xdr.strip()
        if not cleaned_xdr:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                "TransactionEnvelope XDR cannot be empty",
            )
        try:
            return TransactionEnvelope.from_xdr(
                cleaned_xdr, network_passphrase=self.network_passphrase
            )
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Invalid TransactionEnvelope XDR: {exc}",
            ) from exc

    async def get_latest_ledger(self) -> int:
        """Return the latest ledger sequence observed by the Soroban RPC node."""
        try:
            response = await self._server.get_latest_ledger()
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Soroban RPC getLatestLedger failed: {exc}",
            ) from exc

        sequence = getattr(response, "sequence", None)
        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence <= 0:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Malformed getLatestLedger sequence from Soroban RPC: {sequence!r}",
            )
        return sequence

    async def get_network(self) -> str:
        """Query the RPC node's network passphrase and verify it matches configuration."""
        try:
            response = await self._server.get_network()
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Soroban RPC getNetwork failed: {exc}",
            ) from exc

        passphrase = getattr(response, "passphrase", None)
        if not isinstance(passphrase, str) or not passphrase.strip():
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                "Malformed getNetwork response: missing network passphrase",
            )
        if passphrase != self.network_passphrase:
            raise PaygateProtocolError(
                PayGateErrorCode.UNSUPPORTED_NETWORK,
                f"Soroban RPC network passphrase '{passphrase}' does not match "
                f"configured '{self.network_passphrase}'",
            )
        return passphrase

    async def simulate_transaction(self, envelope_xdr: str) -> SimulationResult:
        """Simulate a TransactionEnvelope XDR and translate the response to SimulationResult."""
        envelope = self._parse_transaction_envelope(envelope_xdr)
        try:
            response = await self._server.simulate_transaction(envelope)
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Soroban RPC simulateTransaction failed: {exc}",
            ) from exc

        latest_ledger = getattr(response, "latest_ledger", None)
        if (
            not isinstance(latest_ledger, int)
            or isinstance(latest_ledger, bool)
            or latest_ledger < 0
        ):
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Malformed simulateTransaction latest_ledger: {latest_ledger!r}",
            )

        raw_error = getattr(response, "error", None)
        cleaned_error = (
            raw_error.strip() if isinstance(raw_error, str) and raw_error.strip() else None
        )
        raw_results = getattr(response, "results", None) or []
        results_xdr = [str(item.xdr) for item in raw_results if hasattr(item, "xdr")]
        raw_events = getattr(response, "events", None) or []
        events = [str(evt) for evt in raw_events]
        restore_required = getattr(response, "restore_preamble", None) is not None

        try:
            return SimulationResult(
                latest_ledger=latest_ledger,
                transaction_data=getattr(response, "transaction_data", None),
                min_resource_fee=getattr(response, "min_resource_fee", None),
                events=events,
                results_xdr=results_xdr,
                restore_required=restore_required,
                error=cleaned_error,
            )
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Malformed simulateTransaction response payload: {exc}",
            ) from exc

    async def prepare_transaction(
        self,
        envelope_xdr: str,
        simulation_result: SimulationResult | None = None,
    ) -> str:
        """Prepare a TransactionEnvelope XDR with Soroban simulation data and resource fees."""
        envelope = self._parse_transaction_envelope(envelope_xdr)
        sim_response: SimulateTransactionResponse | None = None
        if simulation_result is not None:
            if not simulation_result.is_success:
                raise PaygateProtocolError(
                    PayGateErrorCode.INVALID_PAYLOAD,
                    "Cannot prepare transaction from failed or incomplete simulation result",
                )
            sim_response = SimulateTransactionResponse.model_validate(
                {
                    "transactionData": simulation_result.transaction_data,
                    "minResourceFee": simulation_result.min_resource_fee,
                    "events": list(simulation_result.events),
                    "results": [{"xdr": item} for item in simulation_result.results_xdr],
                    "latestLedger": simulation_result.latest_ledger,
                }
            )

        try:
            prepared_envelope = await self._server.prepare_transaction(
                envelope, simulate_transaction_response=sim_response
            )
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Soroban RPC prepare_transaction failed: {exc}",
            ) from exc

        return prepared_envelope.to_xdr()

    async def send_transaction(self, envelope_xdr: str) -> SendTransactionResult:
        """Submit a signed TransactionEnvelope or FeeBumpTransactionEnvelope XDR once.

        Never retries on timeout or transport failure to prevent duplicate submission.
        """
        cleaned_xdr = envelope_xdr.strip()
        if not cleaned_xdr:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                "Signed envelope XDR cannot be empty",
            )
        try:
            TransactionBuilder.from_xdr(xdr=cleaned_xdr, network_passphrase=self.network_passphrase)
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Invalid signed envelope XDR: {exc}",
            ) from exc

        try:
            response = await self._server.send_transaction(cleaned_xdr)
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Soroban RPC sendTransaction failed: {exc}",
            ) from exc

        raw_status = getattr(response, "status", None)
        if not isinstance(raw_status, SendTransactionStatus) or raw_status not in _SEND_STATUS_MAP:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Unknown sendTransaction status from Soroban RPC: {raw_status!r}",
            )

        raw_hash = getattr(response, "hash", None)
        tx_hash: str | None = (
            raw_hash.strip() if isinstance(raw_hash, str) and raw_hash.strip() else None
        )

        try:
            return SendTransactionResult(
                status=_SEND_STATUS_MAP[raw_status],
                transaction_hash=tx_hash,
                latest_ledger=response.latest_ledger,
                latest_ledger_close_time=getattr(response, "latest_ledger_close_time", None),
                error_result_xdr=getattr(response, "error_result_xdr", None),
                diagnostic_events_xdr=list(getattr(response, "diagnostic_events_xdr", None) or []),
            )
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Malformed sendTransaction response payload: {exc}",
            ) from exc

    async def get_transaction(self, tx_hash: str) -> TransactionStatusResult:
        """Query Soroban RPC ``getTransaction`` for a 64-hex transaction hash."""
        cleaned_hash = tx_hash.strip().lower()
        if len(cleaned_hash) != 64:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                f"Transaction hash must be 64 hex characters, got length {len(cleaned_hash)}",
            )
        try:
            int(cleaned_hash, 16)
        except ValueError as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.INVALID_PAYLOAD,
                "Transaction hash must contain only hexadecimal characters",
            ) from exc

        try:
            response = await self._server.get_transaction(cleaned_hash)
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Soroban RPC getTransaction failed: {exc}",
            ) from exc

        raw_status = getattr(response, "status", None)
        if not isinstance(raw_status, GetTransactionStatus) or raw_status not in _GET_TX_STATUS_MAP:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Unknown getTransaction status from Soroban RPC: {raw_status!r}",
            )

        events_obj = getattr(response, "events", None)
        contract_events = list(getattr(events_obj, "contract_events_xdr", None) or [])
        tx_events = list(getattr(events_obj, "transaction_events_xdr", None) or [])

        try:
            return TransactionStatusResult(
                status=_GET_TX_STATUS_MAP[raw_status],
                transaction_hash=getattr(response, "transaction_hash", None) or cleaned_hash,
                latest_ledger=response.latest_ledger,
                ledger=getattr(response, "ledger", None),
                application_order=getattr(response, "application_order", None),
                fee_bump=bool(getattr(response, "fee_bump", False)),
                envelope_xdr=getattr(response, "envelope_xdr", None),
                result_xdr=getattr(response, "result_xdr", None),
                result_meta_xdr=getattr(response, "result_meta_xdr", None),
                diagnostic_events_xdr=list(getattr(response, "diagnostic_events_xdr", None) or []),
                contract_events_xdr=contract_events,
                transaction_events_xdr=tx_events,
            )
        except Exception as exc:
            raise PaygateProtocolError(
                PayGateErrorCode.SETTLEMENT_FAILURE,
                f"Malformed getTransaction response payload: {exc}",
            ) from exc


__all__ = ["LiveSorobanRpcAdapter"]
