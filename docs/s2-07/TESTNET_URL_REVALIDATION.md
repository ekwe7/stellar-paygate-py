# Testnet URL Validation Revalidation (`main` @ `c0212d5`)

## Scope
Inspected `tests/integration/test_testnet_soroban.py:_validate_testnet_rpc_url` (L23-50) and `validate_testnet_config` (L62-92).

## Verification Results
- **HTTPS enforcement**: `parsed.scheme.lower() != "https"` rejected.
- **Hostname validation**: Missing/empty `parsed.hostname` rejected.
- **Embedded credentials**: `parsed.username is not None or parsed.password is not None` rejected.
- **Whitespace & malformed URLs**: `any(ch.isspace() for ch in rpc_url)` and `urlparse` / `parsed.port` `ValueError` (invalid ports, malformed IPv6) rejected.
- **Horizon & Mainnet endpoints**: `mainnet`, `pubnet`, and `horizon` markers rejected in both `hostname` and full URL.
- **Mandatory Testnet opt-in**: `STELLAR_PAYGATE_RUN_TESTNET == "1"` and `Network.TESTNET_NETWORK_PASSPHRASE` remain enforced; Mainnet passphrase rejected; no private keys loaded.

## Verdict: **PASS — REMEDIATION VERIFIED**
