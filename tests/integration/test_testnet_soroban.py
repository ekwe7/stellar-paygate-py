"""Opt-in Stellar Testnet integration foundations and fail-closed safety guards.

Live Testnet tests are excluded from default pytest runs via ``-m "not testnet"``
and require ``STELLAR_PAYGATE_RUN_TESTNET=1`` plus valid Testnet-only configuration.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
import pytest
from stellar_sdk import (
    Asset,
    Keypair,
    Network,
    StrKey,
    TransactionBuilder,
    TransactionEnvelope,
    scval,
)
from stellar_sdk import xdr as sx
from stellar_sdk.soroban_server_async import SorobanServerAsync

from stellar_paygate import (
    ExactVerifier,
    FeeMode,
    KeypairSigner,
    LiveSorobanRpcAdapter,
    OutboxSettlementState,
    PaymentPayload,
    PaymentRequired,
    PaymentRequirement,
    ResourceInfo,
    SettlementOutboxManager,
    SpendPolicyGuard,
    StellarExtraConfig,
    StellarPaymentPayloadData,
    UptoVerifier,
    compute_payload_fingerprint,
)
from stellar_paygate.codec import scan_simulation_events_for_transfer
from stellar_paygate.exact import BaseStellarVerifier

FRIENDBOT_TESTNET_URL = "https://friendbot.stellar.org"

DEFAULT_TESTNET_RPC_URL = "https://soroban-testnet.stellar.org:443"
TESTNET_XLM_SAC = Asset.native().contract_id(Network.TESTNET_NETWORK_PASSPHRASE)

_FORBIDDEN_ENDPOINT_MARKERS = ("mainnet", "pubnet", "horizon")


def _validate_testnet_rpc_url(raw_url: str) -> str:
    """Validate that the Soroban Testnet RPC URL is well-formed HTTPS and Testnet-only."""
    rpc_url = raw_url.strip()
    if not rpc_url:
        raise ValueError("Testnet RPC URL cannot be empty")
    if any(ch.isspace() for ch in rpc_url):
        raise ValueError(f"Testnet RPC URL cannot contain whitespace: '{rpc_url}'")
    try:
        parsed = urlparse(rpc_url)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"Malformed Testnet RPC URL '{rpc_url}': {exc}") from exc

    if parsed.scheme.lower() != "https":
        raise ValueError(f"Testnet RPC URL must use https://, got '{rpc_url}'")
    if not hostname:
        raise ValueError(f"Testnet RPC URL must include a valid hostname: '{rpc_url}'")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Testnet RPC URL must not contain embedded credentials")

    lowered_host = hostname.lower()
    lowered_url = rpc_url.lower()
    if any(marker in lowered_host for marker in _FORBIDDEN_ENDPOINT_MARKERS) or any(
        marker in lowered_url for marker in _FORBIDDEN_ENDPOINT_MARKERS
    ):
        raise ValueError(f"Mainnet or Horizon endpoint is forbidden: '{rpc_url}'")
    return rpc_url


@dataclass(frozen=True)
class SorobanTestnetConfig:
    """Validated Testnet-only integration configuration."""

    rpc_url: str
    network_passphrase: str
    xlm_sac_contract_id: str


def validate_testnet_config(env: Mapping[str, str] | None = None) -> SorobanTestnetConfig:
    """Fail closed unless explicit Testnet opt-in and Testnet-only config are present."""
    source_env = os.environ if env is None else env
    if source_env.get("STELLAR_PAYGATE_RUN_TESTNET") != "1":
        raise RuntimeError(
            "Testnet integration disabled: set STELLAR_PAYGATE_RUN_TESTNET=1 to opt in"
        )

    network_passphrase = source_env.get(
        "STELLAR_PAYGATE_TESTNET_PASSPHRASE", Network.TESTNET_NETWORK_PASSPHRASE
    ).strip()
    if not network_passphrase:
        raise ValueError("Testnet network passphrase cannot be empty")
    if network_passphrase == Network.PUBLIC_NETWORK_PASSPHRASE:
        raise ValueError("Mainnet passphrase is strictly forbidden in Testnet tests")
    if network_passphrase != Network.TESTNET_NETWORK_PASSPHRASE:
        raise ValueError(f"Expected Testnet passphrase, got '{network_passphrase}'")

    rpc_url = _validate_testnet_rpc_url(
        source_env.get("STELLAR_PAYGATE_TESTNET_RPC_URL", DEFAULT_TESTNET_RPC_URL)
    )

    sac_contract = source_env.get("STELLAR_PAYGATE_TESTNET_ASSET_CONTRACT", TESTNET_XLM_SAC).strip()
    if not sac_contract or not StrKey.is_valid_contract(sac_contract):
        raise ValueError(f"Invalid Testnet SEP-41 asset contract ID: '{sac_contract}'")

    return SorobanTestnetConfig(
        rpc_url=rpc_url,
        network_passphrase=network_passphrase,
        xlm_sac_contract_id=sac_contract,
    )


@pytest.fixture
def testnet_config() -> SorobanTestnetConfig:
    """Fail-closed Testnet configuration fixture for opt-in live tests."""
    return validate_testnet_config()


async def _fund_ephemeral_testnet_account(public_key: str) -> None:
    """Fund an ephemeral Testnet-only keypair via Stellar Friendbot."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(FRIENDBOT_TESTNET_URL, params={"addr": public_key})
        resp.raise_for_status()


async def _assert_confirmed_testnet_settlement(
    *,
    adapter: LiveSorobanRpcAdapter,
    verifier: BaseStellarVerifier,
    testnet_config: SorobanTestnetConfig,
    tx_hash: str,
    payer: str,
    pay_to: str,
    amount_int: int,
) -> None:
    """Verify on-chain confirmation, hash integrity, and authoritative SAC transfer events."""
    tx_status = await adapter.get_transaction(tx_hash)
    assert tx_status.is_confirmed
    assert tx_status.transaction_hash.lower() == tx_hash.lower()
    assert tx_status.ledger is not None and tx_status.ledger > 0

    if tx_status.envelope_xdr is not None:
        confirmed_env = TransactionBuilder.from_xdr(
            tx_status.envelope_xdr, testnet_config.network_passphrase
        )
        assert confirmed_env.hash().hex().lower() == tx_hash.lower()

    assert any(tx_status.contract_events_xdr) or tx_status.result_meta_xdr is not None
    confirmed_events = verifier._extract_confirmed_contract_events(tx_status)
    scan_res = scan_simulation_events_for_transfer(
        simulation_events=confirmed_events,
        expected_asset_contract=testnet_config.xlm_sac_contract_id,
        expected_payer=payer,
        expected_pay_to=pay_to,
        expected_amount=amount_int,
        allow_upto_ceiling=False,
    )
    assert scan_res.transferred_amount == amount_int


@dataclass(frozen=True)
class _EphemeralTestnetActors:
    payer: Keypair
    sponsor: Keypair
    merchant: Keypair


@pytest.fixture
async def testnet_actors(
    testnet_config: SorobanTestnetConfig,
) -> _EphemeralTestnetActors:
    """Create and Friendbot-fund ephemeral Testnet keypairs (no persistent secrets)."""
    assert testnet_config.network_passphrase == Network.TESTNET_NETWORK_PASSPHRASE
    payer = Keypair.random()
    sponsor = Keypair.random()
    merchant = Keypair.random()
    await _fund_ephemeral_testnet_account(payer.public_key)
    await _fund_ephemeral_testnet_account(sponsor.public_key)
    await _fund_ephemeral_testnet_account(merchant.public_key)
    return _EphemeralTestnetActors(payer=payer, sponsor=sponsor, merchant=merchant)


@pytest.mark.testnet
@pytest.mark.asyncio
async def test_testnet_soroban_opt_in_placeholder(
    testnet_config: SorobanTestnetConfig,
) -> None:
    """Opt-in Testnet scaffold; verifies Testnet-only config invariants."""
    assert testnet_config.network_passphrase == Network.TESTNET_NETWORK_PASSPHRASE
    assert StrKey.is_valid_contract(testnet_config.xlm_sac_contract_id)


@pytest.mark.testnet
@pytest.mark.asyncio
async def test_testnet_xlm_sac_exact_sponsored(
    testnet_config: SorobanTestnetConfig,
    testnet_actors: _EphemeralTestnetActors,
) -> None:
    """Scenario 1: Live Testnet XLM SAC Exact Sponsored settlement & idempotent replay."""
    amount = "1000000"
    req = PaymentRequirement(
        scheme="exact",
        network="stellar:testnet",
        amount=amount,
        asset=testnet_config.xlm_sac_contract_id,
        pay_to=testnet_actors.merchant.public_key,
        max_timeout_seconds=60,
        extra=StellarExtraConfig(are_fees_sponsored=True),
    )
    challenge = PaymentRequired(
        resource=ResourceInfo(url="https://testnet-e2e.example.local/exact-sponsored"),
        accepts=[req],
    )

    async with (
        LiveSorobanRpcAdapter(
            server_url=testnet_config.rpc_url,
            network_passphrase=testnet_config.network_passphrase,
            timeout_seconds=30.0,
        ) as adapter,
        SorobanServerAsync(testnet_config.rpc_url) as soroban_server,
    ):
        rpc_network = await adapter.get_network()
        assert rpc_network == Network.TESTNET_NETWORK_PASSPHRASE
        latest_ledger = await adapter.get_latest_ledger()
        sponsor_acc = await soroban_server.load_account(testnet_actors.sponsor.public_key)

        guard = SpendPolicyGuard(
            signer=KeypairSigner(testnet_actors.payer),
            current_ledger=latest_ledger,
        )
        payload = guard.build_payment_payload_for_challenge(
            challenge, request_fingerprint="testnet-exact-sponsored"
        )
        assert payload.payload.fee_mode == FeeMode.SPONSORED
        assert payload.payload.authorization_entry_xdr is not None

        verifier = ExactVerifier(
            rpc_client=adapter,
            sponsor_keypair=testnet_actors.sponsor,
            sponsor_sequence=sponsor_acc.sequence,
            max_confirmation_polls=15,
            poll_interval_seconds=2.0,
        )
        res = await verifier.settle_async(
            payload, current_ledger=latest_ledger, server_requirement=req
        )
        assert res.success is True, f"Sponsored settlement failed: {res.error_reason}"
        assert res.settled_amount == amount
        assert res.transaction_hash is not None
        assert res.payer == testnet_actors.payer.public_key

        await _assert_confirmed_testnet_settlement(
            adapter=adapter,
            verifier=verifier,
            testnet_config=testnet_config,
            tx_hash=res.transaction_hash,
            payer=testnet_actors.payer.public_key,
            pay_to=testnet_actors.merchant.public_key,
            amount_int=int(amount),
        )

        # Idempotent replay returns cached settlement without resubmission
        replay = await verifier.settle_async(
            payload, current_ledger=latest_ledger, server_requirement=req
        )
        assert replay.success is True
        assert replay.transaction_hash == res.transaction_hash
        assert replay.settled_amount == amount


@pytest.mark.testnet
@pytest.mark.asyncio
async def test_testnet_xlm_sac_exact_unsponsored(
    testnet_config: SorobanTestnetConfig,
    testnet_actors: _EphemeralTestnetActors,
) -> None:
    """Scenario 2: Live Testnet XLM SAC Exact Unsponsored settlement."""
    amount_int = 500_000
    amount = str(amount_int)
    req = PaymentRequirement(
        scheme="exact",
        network="stellar:testnet",
        amount=amount,
        asset=testnet_config.xlm_sac_contract_id,
        pay_to=testnet_actors.merchant.public_key,
        max_timeout_seconds=60,
        extra=StellarExtraConfig(are_fees_sponsored=False),
    )

    async with (
        LiveSorobanRpcAdapter(
            server_url=testnet_config.rpc_url,
            network_passphrase=testnet_config.network_passphrase,
            timeout_seconds=30.0,
        ) as adapter,
        SorobanServerAsync(testnet_config.rpc_url) as soroban_server,
    ):
        rpc_network = await adapter.get_network()
        assert rpc_network == Network.TESTNET_NETWORK_PASSPHRASE
        latest_ledger = await adapter.get_latest_ledger()
        payer_acc = await soroban_server.load_account(testnet_actors.payer.public_key)

        unsigned_env = (
            TransactionBuilder(
                source_account=payer_acc,
                network_passphrase=testnet_config.network_passphrase,
                base_fee=100,
            )
            .append_invoke_contract_function_op(
                contract_id=testnet_config.xlm_sac_contract_id,
                function_name="transfer",
                parameters=[
                    scval.to_address(testnet_actors.payer.public_key),
                    scval.to_address(testnet_actors.merchant.public_key),
                    scval.to_int128(amount_int),
                ],
            )
            .set_timeout(req.max_timeout_seconds)
            .build()
        )
        prepared_xdr = await adapter.prepare_transaction(unsigned_env.to_xdr())
        prepared_env = TransactionBuilder.from_xdr(prepared_xdr, testnet_config.network_passphrase)
        assert isinstance(prepared_env, TransactionEnvelope)
        signed_env = KeypairSigner(testnet_actors.payer).sign_transaction_envelope(prepared_env)
        expected_tx_hash = signed_env.hash().hex()

        payload = PaymentPayload(
            requirement=req,
            payload=StellarPaymentPayloadData(
                payer=testnet_actors.payer.public_key,
                network=req.network,
                ledger=latest_ledger,
                fee_mode=FeeMode.UNSPONSORED,
                expiration_ledger=latest_ledger + 20,
                transaction_envelope_xdr=signed_env.to_xdr(),
            ),
        )

        verifier = ExactVerifier(
            rpc_client=adapter,
            max_confirmation_polls=15,
            poll_interval_seconds=2.0,
        )
        res = await verifier.settle_async(
            payload, current_ledger=latest_ledger, server_requirement=req
        )
        assert res.success is True, f"Unsponsored settlement failed: {res.error_reason}"
        assert res.settled_amount == amount
        assert res.transaction_hash is not None
        assert res.transaction_hash.lower() == expected_tx_hash.lower()

        await _assert_confirmed_testnet_settlement(
            adapter=adapter,
            verifier=verifier,
            testnet_config=testnet_config,
            tx_hash=res.transaction_hash,
            payer=testnet_actors.payer.public_key,
            pay_to=testnet_actors.merchant.public_key,
            amount_int=amount_int,
        )

        # Idempotent replay returns cached settlement without resubmission
        replay = await verifier.settle_async(
            payload, current_ledger=latest_ledger, server_requirement=req
        )
        assert replay.success is True
        assert replay.transaction_hash == res.transaction_hash
        assert replay.settled_amount == amount


@pytest.mark.testnet
@pytest.mark.asyncio
async def test_testnet_xlm_sac_upto_exact_authorized(
    testnet_config: SorobanTestnetConfig,
    testnet_actors: _EphemeralTestnetActors,
) -> None:
    """Scenario 3: Live Testnet XLM SAC Upto settlement (actual == authorized_amount)."""
    amount_int = 750_000
    amount = str(amount_int)
    req = PaymentRequirement(
        scheme="upto",
        network="stellar:testnet",
        amount=amount,
        asset=testnet_config.xlm_sac_contract_id,
        pay_to=testnet_actors.merchant.public_key,
        max_timeout_seconds=60,
        extra=StellarExtraConfig(are_fees_sponsored=True),
    )
    challenge = PaymentRequired(
        resource=ResourceInfo(url="https://testnet-e2e.example.local/upto-exact"),
        accepts=[req],
    )

    async with (
        LiveSorobanRpcAdapter(
            server_url=testnet_config.rpc_url,
            network_passphrase=testnet_config.network_passphrase,
            timeout_seconds=30.0,
        ) as adapter,
        SorobanServerAsync(testnet_config.rpc_url) as soroban_server,
    ):
        rpc_network = await adapter.get_network()
        assert rpc_network == Network.TESTNET_NETWORK_PASSPHRASE
        latest_ledger = await adapter.get_latest_ledger()
        sponsor_acc = await soroban_server.load_account(testnet_actors.sponsor.public_key)

        guard = SpendPolicyGuard(
            signer=KeypairSigner(testnet_actors.payer),
            current_ledger=latest_ledger,
        )
        payload = guard.build_payment_payload_for_challenge(
            challenge, request_fingerprint="testnet-upto-exact"
        )
        assert payload.payload.authorization_entry_xdr is not None
        auth_entry = sx.SorobanAuthorizationEntry.from_xdr(payload.payload.authorization_entry_xdr)
        assert auth_entry.root_invocation.function.contract_fn is not None
        assert scval.from_int128(auth_entry.root_invocation.function.contract_fn.args[2]) == (
            amount_int
        )

        outbox = SettlementOutboxManager(
            rpc_client=adapter,
            sponsor_keypair=testnet_actors.sponsor,
            sponsor_sequence=sponsor_acc.sequence,
            max_poll_attempts=15,
            initial_backoff_seconds=2.0,
        )
        res = await outbox.settle_async(
            payload,
            current_ledger=latest_ledger,
            requested_amount=amount,
            server_requirement=req,
        )
        assert res.success is True, f"Upto exact settlement failed: {res.error_reason}"
        assert res.settled_amount == amount
        assert res.transaction_hash is not None

        assert outbox.submission_count == 1
        entry = outbox.get_entry(compute_payload_fingerprint(payload))
        assert entry is not None
        assert entry.state == OutboxSettlementState.SETTLED
        assert entry.transaction_hash == res.transaction_hash

        await _assert_confirmed_testnet_settlement(
            adapter=adapter,
            verifier=UptoVerifier(),
            testnet_config=testnet_config,
            tx_hash=res.transaction_hash,
            payer=testnet_actors.payer.public_key,
            pay_to=testnet_actors.merchant.public_key,
            amount_int=amount_int,
        )

        # Idempotent outbox replay returns cached settlement without extra submission
        replay = await outbox.settle_async(
            payload,
            current_ledger=latest_ledger,
            requested_amount=amount,
            server_requirement=req,
        )
        assert replay.success is True
        assert replay.transaction_hash == res.transaction_hash
        assert replay.settled_amount == amount
        assert outbox.submission_count == 1


def test_testnet_safety_guards_fail_closed_offline() -> None:
    """Offline unit tests for Testnet opt-in, Mainnet rejection, and config completeness."""
    # 1. Missing opt-in environment variable
    with pytest.raises(RuntimeError, match="STELLAR_PAYGATE_RUN_TESTNET=1"):
        validate_testnet_config({})

    # 2. Mainnet passphrase rejected
    with pytest.raises(ValueError, match="Mainnet passphrase"):
        validate_testnet_config(
            {
                "STELLAR_PAYGATE_RUN_TESTNET": "1",
                "STELLAR_PAYGATE_TESTNET_PASSPHRASE": Network.PUBLIC_NETWORK_PASSPHRASE,
            }
        )

    # 3. Mainnet / Horizon / malformed URLs rejected
    for bad_url in (
        "https://soroban-mainnet.stellar.org:443",
        "https://pubnet-rpc.example.com",
        "https://horizon.stellar.org",
        "https://horizon-testnet.stellar.org",
        "http://soroban-testnet.stellar.org:443",
        "https://",
        "https://user:pass@soroban-testnet.stellar.org:443",
        "https://soroban-testnet.stellar.org:443/path with spaces",
        "https://soroban-testnet.stellar.org:notaport",
        "https://soroban-testnet.stellar.org:99999",
        "https://[::1",
    ):
        with pytest.raises(ValueError):
            validate_testnet_config(
                {
                    "STELLAR_PAYGATE_RUN_TESTNET": "1",
                    "STELLAR_PAYGATE_TESTNET_RPC_URL": bad_url,
                }
            )

    # 4. Missing/empty Testnet configuration rejected
    with pytest.raises(ValueError, match="cannot be empty"):
        validate_testnet_config(
            {
                "STELLAR_PAYGATE_RUN_TESTNET": "1",
                "STELLAR_PAYGATE_TESTNET_RPC_URL": "   ",
            }
        )
    with pytest.raises(ValueError, match="Invalid Testnet SEP-41 asset contract"):
        validate_testnet_config(
            {
                "STELLAR_PAYGATE_RUN_TESTNET": "1",
                "STELLAR_PAYGATE_TESTNET_ASSET_CONTRACT": "NOT_A_CONTRACT",
            }
        )

    # 5. Valid Testnet config succeeds
    cfg = validate_testnet_config({"STELLAR_PAYGATE_RUN_TESTNET": "1"})
    assert cfg.network_passphrase == Network.TESTNET_NETWORK_PASSPHRASE
    assert cfg.xlm_sac_contract_id == TESTNET_XLM_SAC


@pytest.mark.parametrize(
    "good_url",
    [
        "https://soroban-testnet.stellar.org:443",
        "https://soroban-testnet.stellar.org",
        "https://testnet-rpc.example.org:8443/soroban/rpc",
    ],
)
def test_testnet_rpc_url_validation_accepts_valid_urls(good_url: str) -> None:
    """Offline parameterized test for valid Testnet Soroban RPC URLs."""
    cfg = validate_testnet_config(
        {
            "STELLAR_PAYGATE_RUN_TESTNET": "1",
            "STELLAR_PAYGATE_TESTNET_RPC_URL": good_url,
        }
    )
    assert cfg.rpc_url == good_url


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://soroban-testnet.stellar.org:443",
        "ftp://soroban-testnet.stellar.org",
        "https://",
        "https://user:pass@soroban-testnet.stellar.org:443",
        "https://user@soroban-testnet.stellar.org:443",
        "https://soroban-testnet.stellar.org:443 extra",
        "https://soroban-testnet.stellar.org:abc",
        "https://soroban-testnet.stellar.org:99999",
        "https://[::1",
        "https://horizon.stellar.org",
        "https://horizon-testnet.stellar.org",
        "https://soroban-mainnet.stellar.org:443",
        "https://pubnet.example.com",
    ],
)
def test_testnet_rpc_url_validation_rejects_invalid_urls(bad_url: str) -> None:
    """Offline parameterized test rejecting malformed, Horizon, or Mainnet URLs."""
    with pytest.raises(ValueError):
        validate_testnet_config(
            {
                "STELLAR_PAYGATE_RUN_TESTNET": "1",
                "STELLAR_PAYGATE_TESTNET_RPC_URL": bad_url,
            }
        )
