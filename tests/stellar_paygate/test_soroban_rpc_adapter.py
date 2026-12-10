"""Offline unit tests for Stage 2 S2-04 SorobanRpcClientPort and LiveSorobanRpcAdapter."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from stellar_sdk import Account, Keypair, Network, TransactionBuilder, scval
from stellar_sdk.soroban_rpc import (
    GetLatestLedgerResponse,
    GetNetworkResponse,
    GetTransactionResponse,
    SendTransactionResponse,
    SendTransactionStatus,
    SimulateTransactionResponse,
)
from stellar_sdk.soroban_server_async import SorobanServerAsync

from stellar_paygate import (
    LiveSorobanRpcAdapter,
    PayGateErrorCode,
    PaygateProtocolError,
    SimulationResult,
    SorobanRpcClientPort,
    SorobanSendStatus,
    SorobanTransactionStatus,
)

TEST_ASSET_CONTRACT = "CBIELTK6YBZJU5UP2WWQEUCYKLPU6AUNZ2BQ4WWFEIE3USCIHMXQDAMA"
SAMPLE_TX_HASH = "b" * 64


def _make_signed_soroban_envelope_xdr() -> str:
    payer = Keypair.random()
    dest = Keypair.random()
    env = (
        TransactionBuilder(
            source_account=Account(payer.public_key, 1),
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_invoke_contract_function_op(
            contract_id=TEST_ASSET_CONTRACT,
            function_name="transfer",
            parameters=[
                scval.to_address(payer.public_key),
                scval.to_address(dest.public_key),
                scval.to_int128(100_000),
            ],
        )
        .set_timeout(300)
        .build()
    )
    env.sign(payer)
    return env.to_xdr()


def test_adapter_init_validation_and_protocol_conformance() -> None:
    """Validate constructor guards and SorobanRpcClientPort protocol conformance."""
    mock_server = AsyncMock(spec=SorobanServerAsync)
    adapter = LiveSorobanRpcAdapter(
        server_url="https://soroban-testnet.stellar.org:443",
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
        server=mock_server,
    )
    assert isinstance(adapter, SorobanRpcClientPort)

    with pytest.raises(ValueError, match="server_url"):
        LiveSorobanRpcAdapter(server_url="   ", server=mock_server)
    with pytest.raises(ValueError, match="network_passphrase"):
        LiveSorobanRpcAdapter(network_passphrase="", server=mock_server)
    with pytest.raises(ValueError, match="timeout_seconds"):
        LiveSorobanRpcAdapter(timeout_seconds=0, server=mock_server)


@pytest.mark.asyncio
async def test_adapter_default_aiohttp_client_initializes_offline() -> None:
    """Ensure LiveSorobanRpcAdapter initializes its default AiohttpClient without network calls."""
    async with LiveSorobanRpcAdapter(
        server_url="https://soroban-testnet.stellar.org:443",
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
        timeout_seconds=15.0,
    ) as adapter:
        assert isinstance(adapter, SorobanRpcClientPort)
        assert adapter._owns_server is True
        assert isinstance(adapter._server, SorobanServerAsync)


@pytest.mark.asyncio
async def test_get_latest_ledger_and_get_network_validation() -> None:
    """Verify get_latest_ledger and get_network passphrase isolation."""
    mock_server = AsyncMock(spec=SorobanServerAsync)
    adapter = LiveSorobanRpcAdapter(
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
        server=mock_server,
    )

    mock_server.get_latest_ledger.return_value = GetLatestLedgerResponse.model_validate(
        {
            "id": "ledger-1",
            "protocolVersion": 22,
            "sequence": 500_123,
            "closeTime": 1700000000,
            "headerXdr": "AAAA",
            "metadataXdr": "AAAA",
        }
    )
    assert await adapter.get_latest_ledger() == 500_123

    mock_server.get_latest_ledger.return_value = SimpleNamespace(sequence=0)
    with pytest.raises(PaygateProtocolError) as exc_seq:
        await adapter.get_latest_ledger()
    assert exc_seq.value.code == PayGateErrorCode.SETTLEMENT_FAILURE

    mock_server.get_latest_ledger.side_effect = TimeoutError("rpc timeout")
    with pytest.raises(PaygateProtocolError) as exc_timeout:
        await adapter.get_latest_ledger()
    assert exc_timeout.value.code == PayGateErrorCode.SETTLEMENT_FAILURE

    # Network passphrase match vs mismatch
    mock_server.get_network.return_value = GetNetworkResponse.model_validate(
        {"passphrase": Network.TESTNET_NETWORK_PASSPHRASE, "protocolVersion": 22}
    )
    assert await adapter.get_network() == Network.TESTNET_NETWORK_PASSPHRASE

    mock_server.get_network.return_value = GetNetworkResponse.model_validate(
        {"passphrase": Network.PUBLIC_NETWORK_PASSPHRASE, "protocolVersion": 22}
    )
    with pytest.raises(PaygateProtocolError) as exc_net:
        await adapter.get_network()
    assert exc_net.value.code == PayGateErrorCode.UNSUPPORTED_NETWORK

    mock_server.get_network.return_value = SimpleNamespace(passphrase="")
    with pytest.raises(PaygateProtocolError, match="missing network passphrase"):
        await adapter.get_network()


@pytest.mark.asyncio
async def test_simulate_and_prepare_transaction_translation() -> None:
    """Verify simulation response translation, restore preamble, errors, and preparation."""
    mock_server = AsyncMock(spec=SorobanServerAsync)
    adapter = LiveSorobanRpcAdapter(server=mock_server)
    sample_xdr = _make_signed_soroban_envelope_xdr()

    # 1. Successful simulation
    mock_server.simulate_transaction.return_value = SimulateTransactionResponse.model_validate(
        {
            "transactionData": "AAAA_TX_DATA",
            "minResourceFee": "45000",
            "events": ["evt-xdr-1"],
            "results": [{"xdr": "res-xdr-1"}],
            "latestLedger": 500_200,
        }
    )
    sim_res = await adapter.simulate_transaction(sample_xdr)
    assert sim_res.is_success is True
    assert sim_res.min_resource_fee == 45_000
    assert sim_res.results_xdr == ["res-xdr-1"]

    # 2. Restore preamble marks restore_required=True and is_success=False
    mock_server.simulate_transaction.return_value = SimulateTransactionResponse.model_validate(
        {
            "transactionData": "AAAA_TX_DATA",
            "minResourceFee": "45000",
            "restorePreamble": {"transactionData": "RESTORE", "minResourceFee": "10000"},
            "latestLedger": 500_200,
        }
    )
    restore_res = await adapter.simulate_transaction(sample_xdr)
    assert restore_res.restore_required is True
    assert restore_res.is_success is False

    # 3. RPC simulation error
    mock_server.simulate_transaction.return_value = SimulateTransactionResponse.model_validate(
        {"error": "HostError: Error(Contract, #1)", "latestLedger": 500_200}
    )
    err_res = await adapter.simulate_transaction(sample_xdr)
    assert err_res.is_success is False
    assert err_res.error == "HostError: Error(Contract, #1)"

    # 4. Invalid XDR & malformed latest_ledger
    with pytest.raises(PaygateProtocolError) as exc_bad_xdr:
        await adapter.simulate_transaction("NOT_VALID_XDR")
    assert exc_bad_xdr.value.code == PayGateErrorCode.INVALID_PAYLOAD

    mock_server.simulate_transaction.return_value = SimpleNamespace(latest_ledger=-5)
    with pytest.raises(PaygateProtocolError, match="latest_ledger"):
        await adapter.simulate_transaction(sample_xdr)

    # 5. prepare_transaction succeeds and rejects failed SimulationResult
    mock_server.prepare_transaction.return_value = SimpleNamespace(to_xdr=lambda: "PREPARED_XDR")
    prepared_xdr = await adapter.prepare_transaction(sample_xdr, simulation_result=sim_res)
    assert prepared_xdr == "PREPARED_XDR"

    with pytest.raises(PaygateProtocolError, match="failed or incomplete simulation"):
        await adapter.prepare_transaction(
            sample_xdr,
            simulation_result=SimulationResult(latest_ledger=500_200, error="boom"),
        )


@pytest.mark.asyncio
async def test_send_transaction_statuses_and_no_blind_retry_on_timeout() -> None:
    """Verify send_transaction status mapping and single-attempt behavior on timeout."""
    mock_server = AsyncMock(spec=SorobanServerAsync)
    adapter = LiveSorobanRpcAdapter(server=mock_server)
    sample_xdr = _make_signed_soroban_envelope_xdr()

    for sdk_status, expected_status in (
        (SendTransactionStatus.PENDING, SorobanSendStatus.PENDING),
        (SendTransactionStatus.DUPLICATE, SorobanSendStatus.DUPLICATE),
        (SendTransactionStatus.TRY_AGAIN_LATER, SorobanSendStatus.TRY_AGAIN_LATER),
        (SendTransactionStatus.ERROR, SorobanSendStatus.ERROR),
    ):
        mock_server.send_transaction.return_value = SendTransactionResponse.model_validate(
            {
                "status": sdk_status.value,
                "hash": SAMPLE_TX_HASH,
                "latestLedger": 500_300,
                "latestLedgerCloseTime": "1700000100",
            }
        )
        res = await adapter.send_transaction(sample_xdr)
        assert res.status == expected_status
        assert res.is_accepted is (
            expected_status in (SorobanSendStatus.PENDING, SorobanSendStatus.DUPLICATE)
        )

    # PENDING without hash fails closed
    mock_server.send_transaction.return_value = SendTransactionResponse.model_validate(
        {
            "status": "PENDING",
            "hash": "",
            "latestLedger": 500_300,
            "latestLedgerCloseTime": "1700000100",
        }
    )
    with pytest.raises(PaygateProtocolError) as exc_no_hash:
        await adapter.send_transaction(sample_xdr)
    assert exc_no_hash.value.code == PayGateErrorCode.SETTLEMENT_FAILURE

    # Timeout must NOT blindly retry send_transaction
    mock_server.send_transaction.reset_mock()
    mock_server.send_transaction.side_effect = TimeoutError("read timeout")
    with pytest.raises(PaygateProtocolError) as exc_send_timeout:
        await adapter.send_transaction(sample_xdr)
    assert exc_send_timeout.value.code == PayGateErrorCode.SETTLEMENT_FAILURE
    assert mock_server.send_transaction.call_count == 1


@pytest.mark.asyncio
async def test_get_transaction_statuses_validation_and_context_manager() -> None:
    """Verify get_transaction status mapping, hash validation, and async close."""
    mock_server = AsyncMock(spec=SorobanServerAsync)
    async with LiveSorobanRpcAdapter(server=mock_server) as adapter:
        mock_server.get_transaction.return_value = GetTransactionResponse.model_validate(
            {
                "status": "SUCCESS",
                "txHash": SAMPLE_TX_HASH,
                "latestLedger": 500_405,
                "latestLedgerCloseTime": "1700000200",
                "oldestLedger": 490_000,
                "oldestLedgerCloseTime": "1699900000",
                "ledger": 500_401,
                "applicationOrder": 2,
                "feeBump": True,
                "events": {
                    "contractEventsXdr": [["evt1"]],
                    "transactionEventsXdr": ["txevt1"],
                },
            }
        )
        ok_tx = await adapter.get_transaction(SAMPLE_TX_HASH)
        assert ok_tx.is_confirmed is True
        assert ok_tx.status == SorobanTransactionStatus.SUCCESS
        assert ok_tx.ledger == 500_401
        assert ok_tx.contract_events_xdr == [["evt1"]]

        mock_server.get_transaction.return_value = GetTransactionResponse.model_validate(
            {
                "status": "NOT_FOUND",
                "txHash": SAMPLE_TX_HASH,
                "latestLedger": 500_405,
                "latestLedgerCloseTime": "1700000200",
                "oldestLedger": 490_000,
                "oldestLedgerCloseTime": "1699900000",
            }
        )
        pending_tx = await adapter.get_transaction(SAMPLE_TX_HASH)
        assert pending_tx.is_confirmed is False
        assert pending_tx.status == SorobanTransactionStatus.NOT_FOUND

        mock_server.get_transaction.return_value = GetTransactionResponse.model_validate(
            {
                "status": "FAILED",
                "txHash": SAMPLE_TX_HASH,
                "latestLedger": 500_405,
                "latestLedgerCloseTime": "1700000200",
                "oldestLedger": 490_000,
                "oldestLedgerCloseTime": "1699900000",
                "ledger": 500_402,
            }
        )
        failed_tx = await adapter.get_transaction(SAMPLE_TX_HASH)
        assert failed_tx.is_confirmed is False
        assert failed_tx.status == SorobanTransactionStatus.FAILED

        # Invalid hash rejected before RPC call
        with pytest.raises(PaygateProtocolError) as exc_hash:
            await adapter.get_transaction("short_hash")
        assert exc_hash.value.code == PayGateErrorCode.INVALID_PAYLOAD

        # SUCCESS without ledger fails closed
        mock_server.get_transaction.return_value = GetTransactionResponse.model_validate(
            {
                "status": "SUCCESS",
                "txHash": SAMPLE_TX_HASH,
                "latestLedger": 500_405,
                "latestLedgerCloseTime": "1700000200",
                "oldestLedger": 490_000,
                "oldestLedgerCloseTime": "1699900000",
            }
        )
        with pytest.raises(PaygateProtocolError) as exc_no_ledger:
            await adapter.get_transaction(SAMPLE_TX_HASH)
        assert exc_no_ledger.value.code == PayGateErrorCode.SETTLEMENT_FAILURE

    # Injected external server is not closed by adapter
    mock_server.close.assert_not_called()
