# Transaction Hash Integrity Revalidation (`main` @ `c0212d5`)

## Scope
Inspected both submission paths in `src/stellar_paygate/exact.py`:
- `BaseStellarVerifier.settle_async` (L750-787)
- `SettlementOutboxManager._settle_with_soroban_rpc` (L2027-2051)
And `tests/stellar_paygate/test_soroban_async_settlement.py:test_send_transaction_hash_integrity_and_reconciliation`.

## Verification Results
- **Authoritative local hash**: `prep_or_failure.preserved_tx_hash` (computed locally from `final_env.hash().hex()`) is stored before `send_transaction` and never overwritten by `send_res.transaction_hash`.
- **Case-insensitive comparison**: Both paths check `send_res.transaction_hash.strip().lower() != prep_or_failure.preserved_tx_hash.lower()`.
- **Mismatch handling**: Both paths return `SettleResponse(success=False, error_code=SETTLEMENT_FAILURE, transaction_hash=prep_or_failure.preserved_tx_hash)` without transitioning to `SETTLED`.
- **Pending state & reconciliation**: Both paths preserve `_pending_tx_hashes` / `OutboxSettlementState.PENDING` with `preserved_tx_hash`, so retries reconcile via `get_transaction(preserved_tx_hash)` without resubmitting `send_transaction`.

## Verdict: **PASS — REMEDIATION VERIFIED**
