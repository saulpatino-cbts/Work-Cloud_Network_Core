"""Unit tests for cna.core.credential_crypto — the Python twin of lib/crypto.ts.

The vectors below are shared with ``apps/cna-web/lib/crypto.test.ts``: the
legacy and v2 ``NODE_*`` blobs were produced by Node ``crypto`` (the
``lib/crypto.ts`` construction) and ``PYTHON_V2_BLOB`` by this module, each with
a fixed, obviously fake key and IV. Any drift between the two sides fails here
or there rather than at runtime in cna-api.

Phase 1 of the two-phase rollout (F-1 of the CORE #165 review): ``encrypt()``
writes the legacy form, and ``_pre_keyring_decrypt`` below is a verbatim copy of
the decrypt logic shipped before the keyring, so a rollback stays readable.
"""

import base64
import os

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from cna.core.credential_crypto import (
    BYO_KEY_ENV,
    BYO_PREVIOUS_KEYS_ENV,
    CIPHERTEXT_WRITE_FORMAT,
    KEY_ENV,
    PREVIOUS_KEYS_ENV,
    CredentialCryptoError,
    _seal,
    current_key_id,
    decrypt,
    decrypt_byo,
    encrypt,
    encrypt_as,
    key_id,
    needs_reencryption,
    needs_reencryption_for,
)

# 32 bytes of 0x0b / 0x0c — test fixtures, not credentials.
FIXTURE_KEY_B64 = "CwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCwsLCws="  # pragma: allowlist secret
FIXTURE_KEY_2_B64 = "DAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAw="  # pragma: allowlist secret
NODE_LEGACY_BLOB = "AAECAwQFBgcICQoL:p06uXPcouNmno+nMmO/COA==:iAHivVSyFlbamd1nGXMW8wfNuGkcoEhsq5j/Q2XQ"  # pragma: allowlist secret
NODE_V2_BLOB = "v2:b85a76ead7bb46c6:AAECAwQFBgcICQoL:KrjsTmgA4QyOo9zZrCStXg==:iAHivVSyFlbamd1nGXMW8wfNuGkcoEhsq5j/Q2XQ"  # pragma: allowlist secret
NODE_PLAINTEXT = "sk-test-fixture-not-a-real-key"  # pragma: allowlist secret
PYTHON_V2_BLOB = "v2:0ba71f7582d88616:EBESExQVFhcYGRob:2KqrfsokAkbWcxa4cU4pYA==:zeu2DCts1yl3pRRTBDNqTJizrszSgKQURmWlJIuUtiQ="  # pragma: allowlist secret
PYTHON_PLAINTEXT = "sk-python-fixture-not-a-real-key"  # pragma: allowlist secret
# Each key id is read out of the vector generated under that key (Node's and
# Python's respectively), so the derivation is pinned in both directions.
FIXTURE_KEY_ID = NODE_V2_BLOB.split(":")[1]
FIXTURE_KEY_2_ID = PYTHON_V2_BLOB.split(":")[1]
TAMPERED = "tampered or the key is wrong"


def test_byo_reads_shared_vectors_only_with_its_own_keyring(monkeypatch, keyring):
    keyring(FIXTURE_KEY_B64)
    monkeypatch.delenv(BYO_KEY_ENV, raising=False)
    monkeypatch.delenv(BYO_PREVIOUS_KEYS_ENV, raising=False)
    with pytest.raises(CredentialCryptoError, match=f"{BYO_KEY_ENV} is not set"):
        decrypt_byo(NODE_LEGACY_BLOB)
    monkeypatch.setenv(BYO_KEY_ENV, FIXTURE_KEY_2_B64)
    with pytest.raises(CredentialCryptoError, match=TAMPERED):
        decrypt_byo(NODE_LEGACY_BLOB)
    with pytest.raises(CredentialCryptoError, match="not in the keyring"):
        decrypt_byo(NODE_V2_BLOB)

    monkeypatch.delenv(KEY_ENV)
    monkeypatch.setenv(BYO_PREVIOUS_KEYS_ENV, FIXTURE_KEY_B64)
    assert decrypt_byo(NODE_LEGACY_BLOB) == NODE_PLAINTEXT
    assert decrypt_byo(NODE_V2_BLOB) == NODE_PLAINTEXT
    assert decrypt_byo(PYTHON_V2_BLOB) == PYTHON_PLAINTEXT


def _pre_keyring_decrypt(blob: str) -> str:
    """The decrypt logic of the pre-keyring release (what a rollback runs)."""
    parts = (blob or "").split(":")
    if len(parts) != 3:
        raise CredentialCryptoError("Invalid ciphertext format")
    iv, tag, data = (base64.b64decode(p, validate=True) for p in parts)
    key = base64.b64decode(os.environ[KEY_ENV].strip(), validate=True)
    return AESGCM(key).decrypt(iv, data + tag, None).decode("utf-8")


@pytest.fixture
def keyring(monkeypatch):
    def set_keys(current: str, previous: str | None = None) -> None:
        monkeypatch.setenv(KEY_ENV, current)
        if previous is None:
            monkeypatch.delenv(PREVIOUS_KEYS_ENV, raising=False)
        else:
            monkeypatch.setenv(PREVIOUS_KEYS_ENV, previous)

    return set_keys


@pytest.fixture
def fixture_key(keyring):
    keyring(FIXTURE_KEY_B64)


def test_decrypts_node_generated_v2_and_legacy_blobs(fixture_key):
    assert decrypt(NODE_V2_BLOB) == NODE_PLAINTEXT
    assert decrypt(NODE_LEGACY_BLOB) == NODE_PLAINTEXT


def test_key_ids_match_node():
    assert key_id(base64.b64decode(FIXTURE_KEY_B64)) == FIXTURE_KEY_ID
    assert key_id(base64.b64decode(FIXTURE_KEY_2_B64)) == FIXTURE_KEY_2_ID


def test_reproduces_the_node_v2_vector_byte_for_byte():
    assert (
        _seal(base64.b64decode(FIXTURE_KEY_B64), bytes(range(12)), NODE_PLAINTEXT) == NODE_V2_BLOB
    )


def test_python_vector_is_what_node_decrypts(keyring):
    # The Node test decrypts this same constant; pin that Python still produces it.
    assert (
        _seal(base64.b64decode(FIXTURE_KEY_2_B64), bytes(range(16, 28)), PYTHON_PLAINTEXT)
        == PYTHON_V2_BLOB
    )
    keyring(FIXTURE_KEY_2_B64)
    assert decrypt(PYTHON_V2_BLOB) == PYTHON_PLAINTEXT


def test_phase_two_writes_v2_and_converts_current_key_legacy(fixture_key):
    assert CIPHERTEXT_WRITE_FORMAT == "v2"
    blob = encrypt("hello, appliance")
    assert blob.split(":")[:2] == ["v2", FIXTURE_KEY_ID]
    assert decrypt(blob) == "hello, appliance"
    assert not needs_reencryption(blob)
    # Legacy stays readable, and the re-encrypt job now converts it.
    assert decrypt(NODE_LEGACY_BLOB) == NODE_PLAINTEXT
    assert needs_reencryption(NODE_LEGACY_BLOB)
    assert _pre_keyring_decrypt(encrypt_as("legacy", "x")) == "x"


def test_v2_writer_for_phase_two(fixture_key):
    blob = encrypt_as("v2", "hello, appliance")
    version, kid, iv, tag, data = blob.split(":")
    assert (version, kid) == ("v2", FIXTURE_KEY_ID)
    assert current_key_id() == FIXTURE_KEY_ID
    assert iv and tag and data
    assert decrypt(blob) == "hello, appliance"
    assert not needs_reencryption_for("v2", blob)
    assert needs_reencryption_for("v2", NODE_LEGACY_BLOB)
    assert not needs_reencryption_for("legacy", NODE_LEGACY_BLOB)


def test_round_trip_uses_fresh_iv(fixture_key):
    assert encrypt("same") != encrypt("same")


def test_previous_keys_decrypt_after_rotation(keyring):
    other = base64.b64encode(bytes([0x0D]) * 32).decode()
    keyring(FIXTURE_KEY_2_B64, f"{other} , {FIXTURE_KEY_B64}")
    assert decrypt(NODE_V2_BLOB) == NODE_PLAINTEXT
    assert decrypt(NODE_LEGACY_BLOB) == NODE_PLAINTEXT
    assert needs_reencryption(NODE_V2_BLOB)
    assert needs_reencryption(NODE_LEGACY_BLOB)  # under a previous key: moved in Phase 1
    assert not needs_reencryption(PYTHON_V2_BLOB)
    assert not needs_reencryption(encrypt("new"))


def test_unknown_kid_is_named_without_listing_the_keyring(keyring):
    keyring(FIXTURE_KEY_2_B64)
    with pytest.raises(CredentialCryptoError) as excinfo:
        decrypt(NODE_V2_BLOB)
    assert str(excinfo.value) == f"Ciphertext key id {FIXTURE_KEY_ID} is not in the keyring"
    assert FIXTURE_KEY_2_ID not in str(excinfo.value)


def test_header_is_bound(keyring):
    keyring(FIXTURE_KEY_B64, FIXTURE_KEY_2_B64)
    _, _, iv, tag, data = NODE_V2_BLOB.split(":")
    with pytest.raises(CredentialCryptoError, match=TAMPERED):  # kid swapped to another known key
        decrypt(":".join(["v2", FIXTURE_KEY_2_ID, iv, tag, data]))
    with pytest.raises(CredentialCryptoError, match=TAMPERED):  # header stripped (downgrade)
        decrypt(":".join([iv, tag, data]))
    with pytest.raises(CredentialCryptoError, match="Invalid ciphertext format"):
        decrypt(":".join(["v3", FIXTURE_KEY_ID, iv, tag, data]))
    with pytest.raises(CredentialCryptoError, match="Invalid ciphertext format"):
        decrypt(":".join(["v2", "NOT-HEX-KEY-ID!!", iv, tag, data]))


def test_tampered_ciphertext_rejected(fixture_key):
    version, kid, iv, tag, data = NODE_V2_BLOB.split(":")
    flipped = ("A" if data[0] != "A" else "B") + data[1:]
    with pytest.raises(CredentialCryptoError, match=TAMPERED):
        decrypt(":".join([version, kid, iv, tag, flipped]))


def test_wrong_key_rejected_for_legacy(keyring):
    keyring("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")  # pragma: allowlist secret
    with pytest.raises(CredentialCryptoError, match=TAMPERED):
        decrypt(NODE_LEGACY_BLOB)


@pytest.mark.parametrize(
    "blob", ["", "not-a-blob", "a:b", "a:b:c:d", "!!!:!!!:!!!", "v2:x:a:b:c", "AB==:AA==:AA=="]
)
def test_malformed_blob_rejected(fixture_key, blob):
    with pytest.raises(CredentialCryptoError):
        decrypt(blob)


def test_missing_key_is_config_error(monkeypatch):
    monkeypatch.delenv(KEY_ENV, raising=False)
    with pytest.raises(CredentialCryptoError, match=KEY_ENV):
        decrypt(NODE_V2_BLOB)


@pytest.mark.parametrize("bad", ["not base64!", "c2hvcnQ=", FIXTURE_KEY_B64 + "!"])
def test_malformed_key_is_config_error(keyring, bad):
    keyring(bad)
    with pytest.raises(CredentialCryptoError, match=KEY_ENV):
        decrypt(NODE_V2_BLOB)


@pytest.mark.parametrize(
    ("previous", "message"),
    [
        (f"{FIXTURE_KEY_2_B64},", "entry 2 is empty"),
        (f"{FIXTURE_KEY_2_B64},,x", "entry 2 is empty"),
        ("c2hvcnQ=", "entry 1 must decode to exactly 32 bytes"),
        (f"{FIXTURE_KEY_2_B64}*", "entry 1 must be valid base64"),
        (FIXTURE_KEY_B64, "entry 1 duplicates another key in the keyring"),
        (
            f"{FIXTURE_KEY_2_B64},{FIXTURE_KEY_2_B64}",
            "entry 2 duplicates another key in the keyring",
        ),
    ],
)
def test_malformed_previous_keys_fail_closed(keyring, previous, message):
    keyring(FIXTURE_KEY_B64, previous)
    for call in (lambda: decrypt(NODE_V2_BLOB), lambda: encrypt("x")):
        with pytest.raises(CredentialCryptoError) as excinfo:
            call()
        assert str(excinfo.value) == f"{PREVIOUS_KEYS_ENV} {message}"
        assert FIXTURE_KEY_B64 not in str(excinfo.value)
        assert FIXTURE_KEY_2_B64 not in str(excinfo.value)


def test_blank_previous_keys_mean_none(keyring):
    keyring(FIXTURE_KEY_B64, "   ")
    assert decrypt(NODE_V2_BLOB) == NODE_PLAINTEXT
