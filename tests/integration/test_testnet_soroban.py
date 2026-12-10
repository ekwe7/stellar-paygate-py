"""Opt-in Stellar Testnet integration foundations and fail-closed safety guards.

Live Testnet tests are excluded from default pytest runs via ``-m "not testnet"``
and require ``STELLAR_PAYGATE_RUN_TESTNET=1`` plus valid Testnet-only configuration.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

import pytest
from stellar_sdk import Asset, Network, StrKey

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


@pytest.mark.testnet
@pytest.mark.asyncio
async def test_testnet_soroban_opt_in_placeholder(
    testnet_config: SorobanTestnetConfig,
) -> None:
    """Opt-in Testnet scaffold; live execution requires separate S2-07 authorization."""
    assert testnet_config.network_passphrase == Network.TESTNET_NETWORK_PASSPHRASE
    assert StrKey.is_valid_contract(testnet_config.xlm_sac_contract_id)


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
