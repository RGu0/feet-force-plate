from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import pytest

from client.security.key_envelope import (
    DualEnvelopeBlobCodec,
    KeyringTerminalKeyHandle,
    ServerKeyset,
    decrypt_for_terminal_handle,
    decrypt_for_server,
    decrypt_for_terminal,
    encrypt_for_dual_recovery,
    generate_test_keypair,
    sign_server_keyset_for_test,
    verify_server_keyset,
)


class _MemoryVault:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str) -> None:
        self.values[key] = value

    def delete(self, key: str) -> None:
        self.values.pop(key, None)


def test_dual_envelope_allows_server_and_terminal_to_recover_one_payload() -> None:
    server = generate_test_keypair()
    terminal = generate_test_keypair()
    keyset = ServerKeyset(key_id="tenant-key-2026-07", public_key_pem=server.public_key_pem)

    artifact = encrypt_for_dual_recovery(
        b"replay debug report payload",
        context="report:replay-1:1",
        server_keyset=keyset,
        terminal_key_id="terminal-42",
        terminal_public_key_pem=terminal.public_key_pem,
    )

    assert artifact.server_key_id == "tenant-key-2026-07"
    assert artifact.terminal_key_id == "terminal-42"
    assert not hasattr(artifact, "dek")
    assert decrypt_for_server(artifact, server.private_key_pem) == b"replay debug report payload"
    assert decrypt_for_terminal(artifact, terminal.private_key_pem) == b"replay debug report payload"


def test_terminal_private_key_cannot_recover_server_only_envelope() -> None:
    server = generate_test_keypair()
    terminal = generate_test_keypair()
    other_terminal = generate_test_keypair()
    artifact = encrypt_for_dual_recovery(
        b"sensitive",
        context="subject:1",
        server_keyset=ServerKeyset("server-v1", server.public_key_pem),
        terminal_key_id="terminal-42",
        terminal_public_key_pem=terminal.public_key_pem,
    )

    with pytest.raises(ValueError, match="cannot decrypt"):
        decrypt_for_terminal(artifact, other_terminal.private_key_pem)


def test_keyring_terminal_handle_persists_only_the_terminal_private_key() -> None:
    vault = _MemoryVault()
    handle = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test",
        account_name="terminal-42",
        credential_vault=vault,
    )
    server = generate_test_keypair()
    artifact = encrypt_for_dual_recovery(
        b"persistent local record",
        context="record:42",
        server_keyset=ServerKeyset("server-v1", server.public_key_pem),
        terminal_key_id=handle.key_id,
        terminal_public_key_pem=handle.public_key_pem,
    )

    reopened = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test",
        account_name="terminal-42",
        credential_vault=vault,
    )

    assert reopened.key_id == handle.key_id
    assert decrypt_for_terminal_handle(artifact, reopened) == b"persistent local record"
    assert set(vault.values) == {"FeetForcePlate.test/terminal-42"}


def test_terminal_handle_refuses_decryption_after_vault_access_is_denied() -> None:
    class RevocableVault(_MemoryVault):
        denied = False

        def get(self, key: str) -> str | None:
            if self.denied:
                raise OSError("Keychain access denied")
            return super().get(key)

    vault = RevocableVault()
    handle = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test",
        account_name="terminal-locked",
        credential_vault=vault,
    )
    server = generate_test_keypair()
    artifact = encrypt_for_dual_recovery(
        b"locked local record",
        context="record:locked",
        server_keyset=ServerKeyset("server-v1", server.public_key_pem),
        terminal_key_id=handle.key_id,
        terminal_public_key_pem=handle.public_key_pem,
    )

    vault.denied = True
    with pytest.raises(OSError, match="Keychain access denied"):
        decrypt_for_terminal_handle(artifact, handle)


def test_terminal_decryption_does_not_replace_a_missing_vault_key() -> None:
    vault = _MemoryVault()
    handle = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test",
        account_name="terminal-missing",
        credential_vault=vault,
    )
    server = generate_test_keypair()
    artifact = encrypt_for_dual_recovery(
        b"sealed local record",
        context="record:missing",
        server_keyset=ServerKeyset("server-v1", server.public_key_pem),
        terminal_key_id=handle.key_id,
        terminal_public_key_pem=handle.public_key_pem,
    )
    vault.delete("FeetForcePlate.test/terminal-missing")

    with pytest.raises(RuntimeError, match="terminal credential is missing"):
        decrypt_for_terminal_handle(artifact, handle)
    assert vault.values == {}


def test_dual_envelope_blob_codec_keeps_plaintext_out_of_sqlite_value() -> None:
    vault = _MemoryVault()
    terminal = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test",
        account_name="terminal-42",
        credential_vault=vault,
    )
    server = generate_test_keypair()
    codec = DualEnvelopeBlobCodec(
        server_keyset=ServerKeyset("server-v1", server.public_key_pem),
        terminal_key=terminal,
    )

    stored = codec.encrypt(b"subject external-id: 123456", context="subject:42")

    assert b"123456" not in stored
    reopened = DualEnvelopeBlobCodec(
        server_keyset=ServerKeyset("server-v1", server.public_key_pem),
        terminal_key=KeyringTerminalKeyHandle(
            service_name="FeetForcePlate.test",
            account_name="terminal-42",
            credential_vault=vault,
        ),
    )
    assert reopened.decrypt(stored, context="subject:42") == b"subject external-id: 123456"


def test_server_blob_open_requires_the_expected_recipient_and_capture_context() -> None:
    vault = _MemoryVault()
    terminal = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test", account_name="capture-terminal", credential_vault=vault,
    )
    server = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test", account_name="integration-server", credential_vault=vault,
    )
    codec = DualEnvelopeBlobCodec(
        server_keyset=ServerKeyset(server.key_id, server.public_key_pem),
        terminal_key=terminal,
    )
    context = "ffp-integration-raw/1:tenant-a:session-a:0"
    raw = bytes([0, 255, 254, 255])
    envelope = codec.encrypt(raw, context=context)

    assert DualEnvelopeBlobCodec.decrypt_as_server(
        envelope, context=context, server_key=server,
    ) == raw
    with pytest.raises(ValueError, match="context mismatch"):
        DualEnvelopeBlobCodec.decrypt_as_server(
            envelope, context=context.replace("session-a", "session-b"), server_key=server,
        )
    with pytest.raises(ValueError, match="recipient mismatch"):
        DualEnvelopeBlobCodec.decrypt_as_server(envelope, context=context, server_key=terminal)


def test_signed_server_keyset_requires_matching_license_bound_terminal() -> None:
    authority = generate_test_keypair()
    encryption = generate_test_keypair()
    issued_at = datetime(2026, 7, 23, tzinfo=UTC)
    signed = sign_server_keyset_for_test(
        ServerKeyset("tenant-key-1", encryption.public_key_pem),
        tenant_id="tenant-1",
        terminal_id="terminal-1",
        expires_at=issued_at + timedelta(hours=24),
        authority_private_key_pem=authority.private_key_pem,
    )

    verified = verify_server_keyset(
        signed,
        authority_public_key_pem=authority.public_key_pem,
        expected_tenant_id="tenant-1",
        expected_terminal_id="terminal-1",
        now=issued_at,
    )

    assert verified == ServerKeyset("tenant-key-1", encryption.public_key_pem)
    with pytest.raises(ValueError, match="signature"):
        verify_server_keyset(
            replace(signed, terminal_id="terminal-2"),
            authority_public_key_pem=authority.public_key_pem,
            expected_tenant_id="tenant-1",
            expected_terminal_id="terminal-1",
            now=issued_at,
        )
