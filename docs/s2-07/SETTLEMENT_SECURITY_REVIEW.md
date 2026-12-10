# Settlement Security Review (`main` @ `c0212d5`)

## Scope
Reviewed end-to-end Soroban settlement security invariants across `src/stellar_paygate/exact.py`, `src/stellar_paygate/codec.py`, `src/stellar_paygate/soroban_rpc.py`, and `src/stellar_paygate/types.py`.

## Findings
- **Both Polling Paths Authoritative**: `BaseStellarVerifier._poll_confirmation` and `SettlementOutboxManager._poll_outbox_confirmation` unconditionally invoke `_verify_confirmed_transaction` before returning `success=True` or transitioning to `SETTLED`.
- **Confirmed Ledger Evidence**: Enforces `tx_status.is_confirmed` (`SUCCESS` + `ledger > 0`), `tx_status.transaction_hash.lower() == expected_tx_hash.lower()`, `tx_status.ledger <= effective_expiration`, `envelope_xdr` network/hash binding (when present), and `scan_simulation_events_for_transfer(..., allow_upto_ceiling=False)` on decoded `ContractEvent` / `TransactionMetaV3` / `TransactionMetaV4` events.
- **Anti-Drain & SEP-41 / CAP-67**: Rejects duplicate or contradictory `transfer` events and validates contract ID, payer, recipient (including CAP-67 muxed ID), and exact `settled_amount_int`.
- **Upto Limitation Preserved**: Standard SEP-41 `transfer` `SorobanAuthorizationEntry` binds exact arguments; `actual == authorized` is supported, while `actual < authorized` remains explicitly documented as unsupported on-chain without `approve`/`transfer_from` or a custom metered contract ABI.

## Verdict: **PASS**
