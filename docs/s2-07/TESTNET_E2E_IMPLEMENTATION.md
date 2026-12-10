# S2-07 Stellar Testnet E2E Implementation

## Summary

Implemented the three missing live Stellar Testnet E2E integration scenarios in
[`tests/integration/test_testnet_soroban.py`](../../tests/integration/test_testnet_soroban.py)
using ephemeral Friendbot-funded `Keypair.random()` accounts, `LiveSorobanRpcAdapter`,
and production settlement paths (`ExactVerifier` and `SettlementOutboxManager`).

Live Testnet execution has **not** been run during implementation and requires separate explicit authorization.

## Implemented Fixtures & Helpers

- `testnet_config`: Calls `validate_testnet_config()` to fail closed unless `STELLAR_PAYGATE_RUN_TESTNET=1`, `Network.TESTNET_NETWORK_PASSPHRASE`, a validated HTTPS Testnet-only Soroban RPC URL, and a valid SEP-41 contract ID (`TESTNET_XLM_SAC`) are configured.
- `testnet_actors`: Generates ephemeral `Keypair.random()` keypairs for `payer`, `sponsor`, and `merchant`, and funds each via Stellar Testnet Friendbot (`https://friendbot.stellar.org`). No persistent secrets are stored or logged.
- `_assert_confirmed_testnet_settlement`: Queries `LiveSorobanRpcAdapter.get_transaction(tx_hash)` and verifies:
  - `tx_status.is_confirmed` (`SUCCESS` with `ledger > 0`),
  - `tx_status.transaction_hash` and `tx_status.envelope_xdr` hash integrity,
  - authoritative contract event metadata (`contract_events_xdr` or `result_meta_xdr`),
  - exact SEP-41 `transfer` event match via `scan_simulation_events_for_transfer(...)` (`xlm_sac_contract_id`, `payer`, `pay_to`, `amount_int`).

## Implemented Scenarios (`@pytest.mark.testnet`)

1. **`test_testnet_xlm_sac_exact_sponsored`** — *XLM SAC Exact Sponsored Settlement*:
   - Builds and signs a `SorobanAuthorizationEntry` (`FeeMode.SPONSORED`) via `SpendPolicyGuard` + `KeypairSigner`.
   - Settles via `ExactVerifier.settle_async(...)` with `LiveSorobanRpcAdapter` and `sponsor_keypair` / `sponsor_sequence`.
   - Verifies on-chain confirmation, hash integrity, authoritative SAC transfer events, and idempotent replay (`ExactVerifier.settle_async` returns cached `transaction_hash` and `settled_amount`).
2. **`test_testnet_xlm_sac_exact_unsponsored`** — *XLM SAC Exact Unsponsored Settlement*:
   - Builds an unsponsored `InvokeHostFunction` (`transfer`) transaction with `payer` as the source account (implicit source-account authorization), prepares Soroban footprint/resource fees via `LiveSorobanRpcAdapter.prepare_transaction(...)`, and signs with `KeypairSigner`.
   - Settles via `ExactVerifier.settle_async(...)` (`FeeMode.UNSPONSORED`).
   - Verifies `res.transaction_hash` matches `signed_env.hash().hex()`, on-chain confirmation, authoritative SAC transfer events, and idempotent replay.
3. **`test_testnet_xlm_sac_upto_exact_authorized`** — *XLM SAC Exact Upto Settlement (`actual == authorized_amount`)*:
   - Builds and signs an `upto` `SorobanAuthorizationEntry` (`FeeMode.SPONSORED`) via `SpendPolicyGuard` for `750_000` stroops.
   - Settles `requested_amount == authorized_amount` via `SettlementOutboxManager.settle_async(...)` with `LiveSorobanRpcAdapter`.
   - Verifies `OutboxSettlementState.SETTLED`, `outbox.submission_count == 1`, on-chain confirmation, hash integrity, authoritative SAC transfer events, and idempotent outbox replay (`outbox.submission_count` remains `1`).

True Metered Upto (`actual < authorized_amount`) remains intentionally excluded because standard SEP-41 `transfer` `SorobanAuthorizationEntry` binds exact arguments.

## Security Review (Phase 6)

- **Default Isolation**: `pyproject.toml` configures `addopts = "-q -m 'not testnet' ..."`, deselecting all 4 `@pytest.mark.testnet` tests by default.
- **Fail-Closed Opt-In**: `validate_testnet_config()` raises `RuntimeError` without `STELLAR_PAYGATE_RUN_TESTNET=1` and rejects Mainnet passphrases, HTTP/Horizon/Mainnet URLs, embedded credentials, and invalid contract IDs.
- **No Secret Exposure**: Ephemeral `Keypair.random()` accounts are created per test and secrets are never logged, printed, or included in assertion messages.
- **Production Interfaces & Anti-Resubmission**: Reuses `LiveSorobanRpcAdapter`, `ExactVerifier`, and `SettlementOutboxManager` without modifying production code; preserves transaction hashes and idempotent replay semantics without blind resubmission.

## Separately Authorized Live Execution Command

```bash
STELLAR_PAYGATE_RUN_TESTNET=1 uv run pytest -m testnet -v --no-cov tests/integration/test_testnet_soroban.py
```
