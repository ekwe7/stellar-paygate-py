"""Unit tests for Stage 2 S2-02 SEP-41 transfer inspection & Soroban auth verification."""

from __future__ import annotations

import hashlib

import pytest
from stellar_sdk import (
    Account,
    Address,
    Asset,
    Keypair,
    MuxedAccount,
    Network,
    StrKey,
    TransactionBuilder,
    scval,
)
from stellar_sdk import (
    auth as stellar_auth,
)
from stellar_sdk import (
    xdr as stellar_xdr,
)

from stellar_paygate import (
    PayGateErrorCode,
    PaygateProtocolError,
    inspect_sep41_transfer_invocation,
    inspect_soroban_transfer_transaction,
    verify_soroban_authorization_entry,
)

TEST_ASSET_CONTRACT = "CBIELTK6YBZJU5UP2WWQEUCYKLPU6AUNZ2BQ4WWFEIE3USCIHMXQDAMA"
OTHER_CONTRACT = StrKey.encode_contract(hashlib.sha256(b"other-contract").digest())


def _build_transfer_invoke_args(
    contract_id: str = TEST_ASSET_CONTRACT,
    function_name: str = "transfer",
    args: list[stellar_xdr.SCVal] | None = None,
    payer: str = "",
    pay_to: str = "",
    amount: int = 1_000_000,
) -> stellar_xdr.InvokeContractArgs:
    resolved_args = (
        args
        if args is not None
        else [
            scval.to_address(payer),
            scval.to_address(pay_to),
            scval.to_int128(amount),
        ]
    )
    return stellar_xdr.InvokeContractArgs(
        contract_address=Address(contract_id).to_xdr_sc_address(),
        function_name=stellar_xdr.SCSymbol(function_name.encode("utf-8")),
        args=resolved_args,
    )


def _build_unsigned_auth_entry(
    payer_address: str,
    invoke_args: stellar_xdr.InvokeContractArgs,
    nonce: int = 123456789,
    expiration_ledger: int = 500_050,
    cred_type: stellar_xdr.SorobanCredentialsType = (
        stellar_xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_ADDRESS_V2
    ),
    sub_invocations: list[stellar_xdr.SorobanAuthorizedInvocation] | None = None,
) -> stellar_xdr.SorobanAuthorizationEntry:
    addr_creds = stellar_xdr.SorobanAddressCredentials(
        address=Address(payer_address).to_xdr_sc_address(),
        nonce=stellar_xdr.Int64(nonce),
        signature_expiration_ledger=stellar_xdr.Uint32(expiration_ledger),
        signature=stellar_xdr.SCVal(type=stellar_xdr.SCValType.SCV_VOID),
    )
    if cred_type == stellar_xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_ADDRESS:
        creds = stellar_xdr.SorobanCredentials(type=cred_type, address=addr_creds)
    elif cred_type == stellar_xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_ADDRESS_V2:
        creds = stellar_xdr.SorobanCredentials(type=cred_type, address_v2=addr_creds)
    else:
        creds = stellar_xdr.SorobanCredentials(type=cred_type)

    root_invocation = stellar_xdr.SorobanAuthorizedInvocation(
        function=stellar_xdr.SorobanAuthorizedFunction(
            type=stellar_xdr.SorobanAuthorizedFunctionType.SOROBAN_AUTHORIZED_FUNCTION_TYPE_CONTRACT_FN,
            contract_fn=invoke_args,
        ),
        sub_invocations=sub_invocations or [],
    )
    return stellar_xdr.SorobanAuthorizationEntry(credentials=creds, root_invocation=root_invocation)


def test_inspect_sep41_transfer_invocation_valid_and_muxed() -> None:
    """Valid SEP-41 transfer invocation decodes exact and CAP-67 muxed arguments."""
    payer_kp = Keypair.random()
    dest_kp = Keypair.random()
    muxed_dest = MuxedAccount(account_id=dest_kp.public_key, account_muxed_id=777).account_muxed
    assert muxed_dest is not None

    args = _build_transfer_invoke_args(
        payer=payer_kp.public_key,
        pay_to=muxed_dest,
        amount=250_000,
    )
    res = inspect_sep41_transfer_invocation(
        invoke_contract_args=args,
        expected_asset_contract=TEST_ASSET_CONTRACT,
        expected_payer=payer_kp.public_key,
        expected_pay_to=muxed_dest,
        expected_amount=250_000,
    )
    assert res.contract_id == TEST_ASSET_CONTRACT
    assert res.function_name == "transfer"
    assert res.source_address == payer_kp.public_key
    assert res.destination_address == dest_kp.public_key
    assert res.destination_muxed_id == 777
    assert res.amount == 250_000


def test_inspect_sep41_transfer_invocation_rejects_invalid_variants() -> None:
    """Reject wrong function, contract, arg count, arg types, addresses, and amounts."""
    payer_kp = Keypair.random()
    dest_kp = Keypair.random()
    muxed_payer = MuxedAccount(account_id=payer_kp.public_key, account_muxed_id=1).account_muxed
    assert muxed_payer is not None

    # Wrong function name
    with pytest.raises(PaygateProtocolError, match="transfer"):
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(
                function_name="approve",
                payer=payer_kp.public_key,
                pay_to=dest_kp.public_key,
            )
        )

    # Wrong contract address
    with pytest.raises(PaygateProtocolError) as exc_info:
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(
                contract_id=OTHER_CONTRACT,
                payer=payer_kp.public_key,
                pay_to=dest_kp.public_key,
            ),
            expected_asset_contract=TEST_ASSET_CONTRACT,
        )
    assert exc_info.value.code == PayGateErrorCode.INVALID_ADDRESS

    # Wrong argument count
    with pytest.raises(PaygateProtocolError, match="3 arguments"):
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(
                args=[scval.to_address(payer_kp.public_key), scval.to_address(dest_kp.public_key)]
            )
        )

    # Wrong argument types (string instead of address, uint64 instead of int128)
    with pytest.raises(PaygateProtocolError, match="SCV_ADDRESS"):
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(
                args=[
                    scval.to_string(payer_kp.public_key),
                    scval.to_address(dest_kp.public_key),
                    scval.to_int128(100),
                ]
            )
        )
    with pytest.raises(PaygateProtocolError, match="SCV_I128"):
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(
                args=[
                    scval.to_address(payer_kp.public_key),
                    scval.to_address(dest_kp.public_key),
                    scval.to_uint64(100),
                ]
            )
        )

    # Invalid source address (M-address not valid SEP-41 'from')
    with pytest.raises(PaygateProtocolError, match="source address"):
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(payer=muxed_payer, pay_to=dest_kp.public_key)
        )

    # Mismatched destination
    with pytest.raises(PaygateProtocolError) as exc_dest:
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(payer=payer_kp.public_key, pay_to=dest_kp.public_key),
            expected_pay_to=payer_kp.public_key,
        )
    assert exc_dest.value.code == PayGateErrorCode.INVALID_ADDRESS

    # Non-positive amount & amount mismatch / upto ceiling overrun
    with pytest.raises(PaygateProtocolError, match="positive"):
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(
                payer=payer_kp.public_key, pay_to=dest_kp.public_key, amount=0
            )
        )
    with pytest.raises(PaygateProtocolError) as exc_amt:
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(
                payer=payer_kp.public_key, pay_to=dest_kp.public_key, amount=500
            ),
            expected_amount=1000,
        )
    assert exc_amt.value.code == PayGateErrorCode.AMOUNT_MISMATCH
    with pytest.raises(PaygateProtocolError) as exc_upto:
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(
                payer=payer_kp.public_key, pay_to=dest_kp.public_key, amount=1500
            ),
            expected_amount=1000,
            allow_upto_ceiling=True,
        )
    assert exc_upto.value.code == PayGateErrorCode.EXCEEDS_MAX_UPTO


def test_inspect_soroban_transfer_transaction_valid_and_ambiguous_cases() -> None:
    """Validate InvokeHostFunction SEP-41 transaction and reject multi-op/non-Soroban ops."""
    payer_kp = Keypair.random()
    dest_kp = Keypair.random()
    source_account = Account(account=payer_kp.public_key, sequence=1)

    valid_env = (
        TransactionBuilder(
            source_account=source_account,
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_invoke_contract_function_op(
            contract_id=TEST_ASSET_CONTRACT,
            function_name="transfer",
            parameters=[
                scval.to_address(payer_kp.public_key),
                scval.to_address(dest_kp.public_key),
                scval.to_int128(500_000),
            ],
        )
        .set_timeout(300)
        .build()
    )
    valid_env.sign(payer_kp)

    res = inspect_soroban_transfer_transaction(
        xdr_string=valid_env.to_xdr(),
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
        expected_asset_contract=TEST_ASSET_CONTRACT,
        expected_payer=payer_kp.public_key,
        expected_pay_to=dest_kp.public_key,
        expected_amount=500_000,
    )
    assert res.amount == 500_000

    # Multiple operations rejected as ambiguous
    multi_env = (
        TransactionBuilder(
            source_account=source_account,
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_invoke_contract_function_op(
            contract_id=TEST_ASSET_CONTRACT,
            function_name="transfer",
            parameters=[
                scval.to_address(payer_kp.public_key),
                scval.to_address(dest_kp.public_key),
                scval.to_int128(500_000),
            ],
        )
        .append_invoke_contract_function_op(
            contract_id=TEST_ASSET_CONTRACT,
            function_name="transfer",
            parameters=[
                scval.to_address(payer_kp.public_key),
                scval.to_address(payer_kp.public_key),
                scval.to_int128(100),
            ],
        )
        .set_timeout(300)
        .build()
    )
    multi_env.sign(payer_kp)
    with pytest.raises(PaygateProtocolError, match="exactly 1 operation"):
        inspect_soroban_transfer_transaction(multi_env.to_xdr())

    # Classic PaymentOp rejected
    classic_env = (
        TransactionBuilder(
            source_account=source_account,
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_payment_op(destination=dest_kp.public_key, asset=Asset.native(), amount="10")
        .set_timeout(300)
        .build()
    )
    classic_env.sign(payer_kp)
    with pytest.raises(PaygateProtocolError, match="InvokeHostFunction"):
        inspect_soroban_transfer_transaction(classic_env.to_xdr())

    # Unsupported HostFunctionType (UPLOAD_CONTRACT_WASM) rejected
    wasm_env = (
        TransactionBuilder(
            source_account=source_account,
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_upload_contract_wasm_op(contract=b"\x00asm\x01\x00\x00\x00")
        .set_timeout(300)
        .build()
    )
    wasm_env.sign(payer_kp)
    with pytest.raises(PaygateProtocolError, match="Unsupported Soroban HostFunctionType"):
        inspect_soroban_transfer_transaction(wasm_env.to_xdr())


@pytest.mark.parametrize(
    "cred_type",
    [
        stellar_xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_ADDRESS,
        stellar_xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_ADDRESS_V2,
    ],
)
def test_verify_soroban_authorization_entry_protocol_vectors(
    cred_type: stellar_xdr.SorobanCredentialsType,
) -> None:
    """Verify protocol-compliant ADDRESS and ADDRESS_V2 entries signed by stellar_sdk.auth."""
    payer_kp = Keypair.random()
    dest_kp = Keypair.random()
    invoke_args = _build_transfer_invoke_args(
        payer=payer_kp.public_key, pay_to=dest_kp.public_key, amount=750_000
    )
    unsigned_entry = _build_unsigned_auth_entry(
        payer_address=payer_kp.public_key,
        invoke_args=invoke_args,
        nonce=99887766,
        expiration_ledger=500_050,
        cred_type=cred_type,
    )
    signed_entry = stellar_auth.authorize_entry(
        entry=unsigned_entry,
        signer=payer_kp,
        valid_until_ledger_sequence=500_050,
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
    )

    result = verify_soroban_authorization_entry(
        entry_xdr=signed_entry.to_xdr(),
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
        expected_asset_contract=TEST_ASSET_CONTRACT,
        expected_payer=payer_kp.public_key,
        expected_pay_to=dest_kp.public_key,
        expected_amount=750_000,
        current_ledger=500_010,
        expected_nonce=99887766,
    )
    assert result.credential_address == payer_kp.public_key
    assert result.nonce == 99887766
    assert result.signature_expiration_ledger == 500_050
    assert result.signer_public_key == payer_kp.public_key
    assert result.transfer.amount == 750_000

    # Wrong network context (Mainnet passphrase vs Testnet-signed entry) MUST fail
    with pytest.raises(PaygateProtocolError, match="invalid Ed25519 Soroban authorization"):
        verify_soroban_authorization_entry(
            entry_xdr=signed_entry.to_xdr(),
            network_passphrase=Network.PUBLIC_NETWORK_PASSPHRASE,
            current_ledger=500_010,
        )

    # Expired ledger MUST fail
    with pytest.raises(PaygateProtocolError) as exc_exp:
        verify_soroban_authorization_entry(
            entry_xdr=signed_entry.to_xdr(),
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            current_ledger=500_050,
        )
    assert exc_exp.value.code == PayGateErrorCode.EXPIRED_AUTHORIZATION

    # Wrong nonce MUST fail
    with pytest.raises(PaygateProtocolError, match="nonce"):
        verify_soroban_authorization_entry(
            entry_xdr=signed_entry.to_xdr(),
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            expected_nonce=111111,
        )


def test_verify_soroban_authorization_entry_negative_security_cases() -> None:
    """Reject missing/malformed XDR, wrong signer, bad sig length, and unsupported creds."""
    payer_kp = Keypair.random()
    attacker_kp = Keypair.random()
    dest_kp = Keypair.random()
    invoke_args = _build_transfer_invoke_args(
        payer=payer_kp.public_key, pay_to=dest_kp.public_key, amount=100_000
    )

    # Empty & malformed XDR
    with pytest.raises(PaygateProtocolError):
        verify_soroban_authorization_entry("")
    with pytest.raises(PaygateProtocolError, match="Malformed"):
        verify_soroban_authorization_entry("NOT_VALID_XDR!!!")

    # Unsupported credential type (SOURCE_ACCOUNT)
    source_cred_entry = _build_unsigned_auth_entry(
        payer_address=payer_kp.public_key,
        invoke_args=invoke_args,
        cred_type=stellar_xdr.SorobanCredentialsType.SOROBAN_CREDENTIALS_SOURCE_ACCOUNT,
    )
    with pytest.raises(PaygateProtocolError, match="Unsupported SorobanCredentialsType"):
        verify_soroban_authorization_entry(source_cred_entry.to_xdr())

    # Unsigned (SCV_VOID) entry
    unsigned_entry = _build_unsigned_auth_entry(
        payer_address=payer_kp.public_key, invoke_args=invoke_args
    )
    with pytest.raises(PaygateProtocolError, match="SCV_VEC"):
        verify_soroban_authorization_entry(unsigned_entry.to_xdr())

    # Attacker signs for payer's address -> rejected
    forged_entry = stellar_auth.authorize_entry(
        entry=unsigned_entry,
        signer=attacker_kp,
        valid_until_ledger_sequence=500_050,
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
    )
    with pytest.raises(PaygateProtocolError, match="invalid Ed25519 Soroban authorization"):
        verify_soroban_authorization_entry(forged_entry.to_xdr())

    # Incorrect signature length (63 bytes instead of 64)
    bad_len_entry = _build_unsigned_auth_entry(
        payer_address=payer_kp.public_key, invoke_args=invoke_args
    )
    assert bad_len_entry.credentials.address_v2 is not None
    bad_len_entry.credentials.address_v2.signature = scval.to_vec(
        [
            scval.to_map(
                {
                    scval.to_symbol("public_key"): scval.to_bytes(payer_kp.raw_public_key()),
                    scval.to_symbol("signature"): scval.to_bytes(b"\x00" * 63),
                }
            )
        ]
    )
    with pytest.raises(PaygateProtocolError, match="64 bytes"):
        verify_soroban_authorization_entry(bad_len_entry.to_xdr())

    # Sub-invocations present -> rejected
    sub_inv_entry = _build_unsigned_auth_entry(
        payer_address=payer_kp.public_key,
        invoke_args=invoke_args,
        sub_invocations=[
            stellar_xdr.SorobanAuthorizedInvocation(
                function=stellar_xdr.SorobanAuthorizedFunction(
                    type=stellar_xdr.SorobanAuthorizedFunctionType.SOROBAN_AUTHORIZED_FUNCTION_TYPE_CONTRACT_FN,
                    contract_fn=invoke_args,
                ),
                sub_invocations=[],
            )
        ],
    )
    with pytest.raises(PaygateProtocolError, match="sub-invocations"):
        verify_soroban_authorization_entry(sub_inv_entry.to_xdr())


def test_inspect_soroban_transfer_transaction_source_binding_and_op_auth() -> None:
    """Finding 1: bind inner transaction source to transfer source or valid op.auth."""
    relayer_kp = Keypair.random()
    payer_kp = Keypair.random()
    dest_kp = Keypair.random()
    relayer_account = Account(account=relayer_kp.public_key, sequence=10)

    # 1. Relayer signs tx invoking transfer(payer, dest, 500_000) with NO op.auth -> rejected
    unauthed_env = (
        TransactionBuilder(
            source_account=relayer_account,
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_invoke_contract_function_op(
            contract_id=TEST_ASSET_CONTRACT,
            function_name="transfer",
            parameters=[
                scval.to_address(payer_kp.public_key),
                scval.to_address(dest_kp.public_key),
                scval.to_int128(500_000),
            ],
        )
        .set_timeout(300)
        .build()
    )
    unauthed_env.sign(relayer_kp)
    with pytest.raises(PaygateProtocolError, match="carries no operation auth"):
        inspect_soroban_transfer_transaction(unauthed_env.to_xdr())

    # 2. Relayer signs tx with valid SorobanAuthorizationEntry signed by payer -> accepted
    invoke_args = _build_transfer_invoke_args(
        payer=payer_kp.public_key, pay_to=dest_kp.public_key, amount=500_000
    )
    signed_auth = stellar_auth.authorize_entry(
        entry=_build_unsigned_auth_entry(payer_kp.public_key, invoke_args),
        signer=payer_kp,
        valid_until_ledger_sequence=500_050,
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
    )
    authed_env = (
        TransactionBuilder(
            source_account=relayer_account,
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_invoke_contract_function_op(
            contract_id=TEST_ASSET_CONTRACT,
            function_name="transfer",
            parameters=[
                scval.to_address(payer_kp.public_key),
                scval.to_address(dest_kp.public_key),
                scval.to_int128(500_000),
            ],
            auth=[signed_auth],
        )
        .set_timeout(300)
        .build()
    )
    authed_env.sign(relayer_kp)
    verified = inspect_soroban_transfer_transaction(
        authed_env.to_xdr(),
        expected_asset_contract=TEST_ASSET_CONTRACT,
        expected_payer=payer_kp.public_key,
        expected_pay_to=dest_kp.public_key,
        expected_amount=500_000,
    )
    assert verified.source_address == payer_kp.public_key

    # 3. Relayer signs tx with auth signed by wrong keypair -> rejected
    forged_auth = stellar_auth.authorize_entry(
        entry=_build_unsigned_auth_entry(payer_kp.public_key, invoke_args),
        signer=relayer_kp,
        valid_until_ledger_sequence=500_050,
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
    )
    forged_env = (
        TransactionBuilder(
            source_account=relayer_account,
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_invoke_contract_function_op(
            contract_id=TEST_ASSET_CONTRACT,
            function_name="transfer",
            parameters=[
                scval.to_address(payer_kp.public_key),
                scval.to_address(dest_kp.public_key),
                scval.to_int128(500_000),
            ],
            auth=[forged_auth],
        )
        .set_timeout(300)
        .build()
    )
    forged_env.sign(relayer_kp)
    with pytest.raises(PaygateProtocolError, match="lacks valid Soroban operation authorization"):
        inspect_soroban_transfer_transaction(forged_env.to_xdr())


def test_s2_02_remediation_negative_cases() -> None:
    """Finding 2: FeeBump Soroban, negative i128, malformed SCV_MAP, 31B pubkey, 0-op/bad XDR."""
    payer_kp = Keypair.random()
    fee_kp = Keypair.random()
    dest_kp = Keypair.random()
    source_account = Account(account=payer_kp.public_key, sequence=1)

    # 1. FeeBumpTransactionEnvelope wrapping Soroban InvokeHostFunction
    inner_env = (
        TransactionBuilder(
            source_account=source_account,
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_invoke_contract_function_op(
            contract_id=TEST_ASSET_CONTRACT,
            function_name="transfer",
            parameters=[
                scval.to_address(payer_kp.public_key),
                scval.to_address(dest_kp.public_key),
                scval.to_int128(300_000),
            ],
        )
        .set_timeout(300)
        .build()
    )
    inner_env.sign(payer_kp)

    fee_bump_env = TransactionBuilder.build_fee_bump_transaction(
        fee_source=fee_kp.public_key,
        base_fee=200,
        inner_transaction_envelope=inner_env,
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
    )
    fee_bump_env.sign(fee_kp)
    res = inspect_soroban_transfer_transaction(
        fee_bump_env.to_xdr(),
        expected_asset_contract=TEST_ASSET_CONTRACT,
        expected_payer=payer_kp.public_key,
        expected_pay_to=dest_kp.public_key,
        expected_amount=300_000,
    )
    assert res.amount == 300_000

    # Tampered outer FeeBump signature -> rejected
    bad_outer_fb = TransactionBuilder.build_fee_bump_transaction(
        fee_source=fee_kp.public_key,
        base_fee=200,
        inner_transaction_envelope=inner_env,
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
    )
    bad_outer_fb.sign(payer_kp)  # wrong signer for fee_source
    with pytest.raises(PaygateProtocolError, match="Missing or invalid Ed25519 signature"):
        inspect_soroban_transfer_transaction(bad_outer_fb.to_xdr())

    # Tampered inner signature inside FeeBump -> rejected
    unsigned_inner = (
        TransactionBuilder(
            source_account=source_account,
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .append_invoke_contract_function_op(
            contract_id=TEST_ASSET_CONTRACT,
            function_name="transfer",
            parameters=[
                scval.to_address(payer_kp.public_key),
                scval.to_address(dest_kp.public_key),
                scval.to_int128(300_000),
            ],
        )
        .set_timeout(300)
        .build()
    )
    bad_inner_fb = TransactionBuilder.build_fee_bump_transaction(
        fee_source=fee_kp.public_key,
        base_fee=200,
        inner_transaction_envelope=unsigned_inner,
        network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
    )
    bad_inner_fb.sign(fee_kp)
    with pytest.raises(PaygateProtocolError, match="contains no signatures"):
        inspect_soroban_transfer_transaction(bad_inner_fb.to_xdr())

    # 2. Negative i128 transfer amount
    with pytest.raises(PaygateProtocolError, match="positive"):
        inspect_sep41_transfer_invocation(
            _build_transfer_invoke_args(
                payer=payer_kp.public_key, pay_to=dest_kp.public_key, amount=-100
            )
        )

    # 3. Malformed authorization signature SCV_MAP (missing required keys)
    invoke_args = _build_transfer_invoke_args(
        payer=payer_kp.public_key, pay_to=dest_kp.public_key, amount=100_000
    )
    bad_map_entry = _build_unsigned_auth_entry(payer_kp.public_key, invoke_args)
    assert bad_map_entry.credentials.address_v2 is not None
    bad_map_entry.credentials.address_v2.signature = scval.to_vec(
        [scval.to_map({scval.to_symbol("unexpected"): scval.to_bytes(b"\x01" * 32)})]
    )
    with pytest.raises(PaygateProtocolError, match="public_key"):
        verify_soroban_authorization_entry(bad_map_entry.to_xdr())

    # 4. Public key containing 31 bytes instead of 32
    bad_pub_entry = _build_unsigned_auth_entry(payer_kp.public_key, invoke_args)
    assert bad_pub_entry.credentials.address_v2 is not None
    bad_pub_entry.credentials.address_v2.signature = scval.to_vec(
        [
            scval.to_map(
                {
                    scval.to_symbol("public_key"): scval.to_bytes(b"\x01" * 31),
                    scval.to_symbol("signature"): scval.to_bytes(b"\x02" * 64),
                }
            )
        ]
    )
    with pytest.raises(PaygateProtocolError, match="32 bytes"):
        verify_soroban_authorization_entry(bad_pub_entry.to_xdr())

    # 5. Zero-operation transaction envelope
    zero_op_env = (
        TransactionBuilder(
            source_account=source_account,
            network_passphrase=Network.TESTNET_NETWORK_PASSPHRASE,
            base_fee=100,
        )
        .set_timeout(300)
        .build()
    )
    zero_op_env.sign(payer_kp)
    with pytest.raises(PaygateProtocolError, match="exactly 1 operation"):
        inspect_soroban_transfer_transaction(zero_op_env.to_xdr())

    # 6. Empty or malformed XDR input
    with pytest.raises(PaygateProtocolError, match="empty"):
        inspect_soroban_transfer_transaction("")
    with pytest.raises(PaygateProtocolError, match="Failed to parse"):
        inspect_soroban_transfer_transaction("NOT_VALID_XDR!!!")
