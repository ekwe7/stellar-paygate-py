# Final S2-07 Independent Security Approval (`main` @ `c0212d5`)

## Verdict: **GO** (Offline Foundation Approved)

All three findings from the initial S2-07 independent review have been verified as remediated and merged on `main` (`c0212d57f1bba4a8dfa662b8243bdcd8d3c56cf1`):

1. **`TransactionMetaV3`/`V4` & Confirmed Event Fallback**: `_extract_confirmed_contract_events` supports both `TransactionMetaV3` and `TransactionMetaV4` (`meta.v4.operations[*].events`), falls through `[[]]` in `contract_events_xdr` to `result_meta_xdr`, rejects `diagnostic_events_xdr` alone as non-authoritative, and fails closed on missing/malformed/duplicate/contradictory evidence.
2. **Transaction Hash Integrity**: Both `BaseStellarVerifier.settle_async` and `SettlementOutboxManager._settle_with_soroban_rpc` enforce case-insensitive equality between `send_res.transaction_hash` and `prep_or_failure.preserved_tx_hash`, preserve pending state and the local hash on mismatch, and reconcile on retry without resubmitting.
3. **Testnet URL Validation**: `_validate_testnet_rpc_url` uses `urllib.parse.urlparse` to enforce HTTPS, valid hostname, no embedded credentials, no whitespace, valid port syntax, and rejection of Horizon/Mainnet endpoints, while preserving mandatory `STELLAR_PAYGATE_RUN_TESTNET=1` opt-in.

## Approval Separation
- **Offline Security Foundation**: **GO**
- **Testnet Configuration & Isolation**: **GO**
- **XLM SAC Exact Sponsored Settlement**: **GO for separately authorized Testnet validation**
- **XLM SAC Exact Unsponsored Settlement**: **GO for separately authorized Testnet validation**
- **Upto (`actual == authorized_amount`)**: **GO for separately authorized Testnet validation**
- **True Metered Upto (`actual < authorized_amount`)**: **BLOCKED** (unsupported on standard SEP-41 `transfer`; requires a separately reviewed `approve`/`transfer_from` or custom metered contract ABI)
- **Live Testnet Transaction Execution**: **NOT EXECUTED** — Phase 1 preflight on `24a001f` confirmed `tests/integration/test_testnet_soroban.py` currently contains only `test_testnet_soroban_opt_in_placeholder` and does not yet implement the three live E2E scenarios (see [TESTNET_EXECUTION_RESULTS.md](./TESTNET_EXECUTION_RESULTS.md)); Mainnet operations remain prohibited.

## Closeout Reports (`docs/s2-07/`)
- [TRANSACTION_META_REVALIDATION.md](./TRANSACTION_META_REVALIDATION.md)
- [TRANSACTION_HASH_REVALIDATION.md](./TRANSACTION_HASH_REVALIDATION.md)
- [TESTNET_URL_REVALIDATION.md](./TESTNET_URL_REVALIDATION.md)
- [SETTLEMENT_SECURITY_REVIEW.md](./SETTLEMENT_SECURITY_REVIEW.md)
- [TEST_RESULTS.md](./TEST_RESULTS.md)
- [TESTNET_READINESS.md](./TESTNET_READINESS.md)
- [TESTNET_EXECUTION_RESULTS.md](./TESTNET_EXECUTION_RESULTS.md)
- [FINAL_S2_07_APPROVAL.md](./FINAL_S2_07_APPROVAL.md)
