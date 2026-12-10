# TransactionMeta V3/V4 Revalidation (`main` @ `c0212d5`)

## Scope
Inspected `src/stellar_paygate/exact.py:_extract_confirmed_contract_events` (L370-428) and `tests/stellar_paygate/test_soroban_async_settlement.py:test_transaction_meta_v4_and_event_fallback_remediation` on `main`.

## Verification Results
- **TransactionMetaV3**: `meta.v == 3 and meta.v3 is not None and meta.v3.soroban_meta is not None` extracts `list(meta.v3.soroban_meta.events)`.
- **TransactionMetaV4**: `meta.v == 4 and meta.v4 is not None` iterates `meta.v4.operations` and extracts `op_meta.events` (`OperationMetaV2.events`) across multiple operations.
- **Empty `contract_events_xdr` fallback**: `if any(op_events for op_events in tx_status.contract_events_xdr):` ensures `[[]]` falls through to `result_meta_xdr` instead of short-circuiting.
- **Diagnostic events non-authority**: `diagnostic_events_xdr` is decoded only to detect malformed XDR and is never accepted as authoritative settlement proof (raises `PayGateErrorCode.SETTLEMENT_FAILURE`).
- **Fail-closed guarantees**: Missing metadata, unsupported/incomplete `TransactionMeta` versions, malformed XDR, and duplicate/contradictory transfer events across operations all fail closed.

## Verdict: **PASS — REMEDIATION VERIFIED**
