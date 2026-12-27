"""AES-256-GCM credential crypto — Python twin of apps/cna-web/lib/crypto.ts.

The web tier encrypts secrets it stores in Postgres (cloud credentials, and the
bring-your-own AI API keys on the admin AI Engine page) with AES-256-GCM. This
module reads those blobs from the Python services (cna-api). It must stay
byte-compatible with ``lib/crypto.ts``: same env vars, same wire formats, same
algorithm parameters. ``tests/unit/test_credential_crypto.py`` and
``lib/crypto.test.ts`` pin that with shared Node- and Python-generated vectors.

Cloud credentials (CORE #165) use ``CREDENTIAL_ENCRYPTION_KEY`` and
``CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS``. Chat (CORE #346) uses only
``CNA_BYO_KEY_ENCRYPTION_KEY`` and ``CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS``.
The previous-key lists are optional and comma-separated; their keys only
decrypt. Every key is base64 decoding to exactly 32 bytes; a malformed, empty
or duplicate entry fails closed, and no error message ever contains a key.

Wire formats (both always read)::

    <ivB64>:<tagB64>:<ciphertextB64>            "legacy" (no key id, no AAD)
    v2:<kid>:<ivB64>:<tagB64>:<ciphertextB64>   "v2"

``<kid>`` is the first 16 hex characters of HKDF-SHA256(key, salt=empty,
info=KEY_ID_LABEL), a non-secret fingerprint. ``v2:<kid>`` is bound as GCM
additional authenticated data, so the header cannot be swapped or stripped.
Legacy values are tried against the current key, then each previous key in
order.

Two-phase rollout: :data:`CIPHERTEXT_WRITE_FORMAT` mirrors the constant in
``lib/crypto.ts``. Phase 1 writes legacy to preserve cloud credential format
compatibility; Phase 2 (core issue #304, a
later release once the oldest rollback-reachable digest reads v2) flips both
constants to ``"v2"``. :func:`encrypt_as` keeps the v2 writer exercised by tests.

The one wrinkle is tag placement: Node emits the tag separately, while
``cryptography``'s AESGCM expects ``ciphertext || tag`` — the split/concat below
is that translation.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
from dataclasses import dataclass
from typing import Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEY_ENV = "CREDENTIAL_ENCRYPTION_KEY"
PREVIOUS_KEYS_ENV = "CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS"
BYO_KEY_ENV = "CNA_BYO_KEY_ENCRYPTION_KEY"
BYO_PREVIOUS_KEYS_ENV = "CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS"
CiphertextWriteFormat = Literal["legacy", "v2"]
# Format encrypt() writes — keep equal to CIPHERTEXT_WRITE_FORMAT in lib/crypto.ts.
# Phase 2 (switch to "v2") is tracked as core issue #304.
CIPHERTEXT_WRITE_FORMAT: CiphertextWriteFormat = "legacy"
CIPHERTEXT_VERSION = "v2"
# HKDF info label for the key id; changing it orphans every v2 value.
KEY_ID_LABEL = "cna:credential-encryption-key-id:v1"

_KEY_ID_BYTES = 8  # rendered as 16 hex characters
_KEY_ID_PATTERN = re.compile(r"^[0-9a-f]{16}$")
_IV_BYTES = 12
_TAG_BYTES = 16
_KEY_BYTES = 32
_PREVIOUS_KEYS_SEPARATOR = ","
_TAMPERED = "Ciphertext is tampered or the key is wrong"


class CredentialCryptoError(Exception):
    """Raised when the keyring is missing/malformed or a blob cannot be decrypted.

    Routers map this to 503: it is an operator configuration problem, not a
    caller error and not an upstream AI failure.
    """


@dataclass(frozen=True)
class _KeyEntry:
    kid: str
    key: bytes


def key_id(key: bytes) -> str:
    """The non-secret key id stored in every v2 ciphertext header."""
    # salt=None is HKDF's all-zero salt, identical to Node's empty salt.
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_ID_BYTES,
        salt=None,
        info=KEY_ID_LABEL.encode("utf-8"),
    )
    return hkdf.derive(key).hex()


def _strict_b64(value: str, message: str) -> bytes:
    """Canonical base64 only, exactly as lib/crypto.ts decodeBase64() accepts."""
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, TypeError, binascii.Error) as exc:
        raise CredentialCryptoError(message) from exc
    if base64.b64encode(decoded).decode("ascii") != value:
        raise CredentialCryptoError(message)
    return decoded


def _parse_key(raw: str, name: str) -> bytes:
    key = _strict_b64(raw, f"{name} must be valid base64")
    if len(key) != _KEY_BYTES:
        raise CredentialCryptoError(f"{name} must decode to exactly {_KEY_BYTES} bytes")
    return key


def _keyring() -> tuple[_KeyEntry, tuple[_KeyEntry, ...]]:
    return _parse_keyring(
        os.environ.get(KEY_ENV, ""),
        os.environ.get(PREVIOUS_KEYS_ENV, ""),
        KEY_ENV,
        PREVIOUS_KEYS_ENV,
    )


def _parse_keyring(
    current_raw: str, previous_raw: str, current_name: str, previous_name: str
) -> tuple[_KeyEntry, tuple[_KeyEntry, ...]]:
    raw = current_raw.strip()
    if not raw:
        raise CredentialCryptoError(f"{current_name} is not set")
    current_key = _parse_key(raw, current_name)
    current = _KeyEntry(key_id(current_key), current_key)

    retired = previous_raw.strip()
    seen = {current.kid}
    previous: list[_KeyEntry] = []
    if retired:
        for index, entry in enumerate(retired.split(_PREVIOUS_KEYS_SEPARATOR), start=1):
            name = f"{previous_name} entry {index}"
            trimmed = entry.strip()
            if not trimmed:
                raise CredentialCryptoError(f"{name} is empty")
            key = _parse_key(trimmed, name)
            kid = key_id(key)
            if kid in seen:
                raise CredentialCryptoError(f"{name} duplicates another key in the keyring")
            seen.add(kid)
            previous.append(_KeyEntry(kid, key))
    return current, tuple(previous)


def current_key_id() -> str:
    """The key id of CREDENTIAL_ENCRYPTION_KEY; validates the whole keyring."""
    return _keyring()[0].kid


def _parse(blob: str) -> tuple[str | None, bytes, bytes, bytes]:
    parts = (blob or "").split(":")
    kid: str | None = None
    if len(parts) == 5 and parts[0] == CIPHERTEXT_VERSION:
        kid = parts[1]
        if not _KEY_ID_PATTERN.match(kid):
            raise CredentialCryptoError("Invalid ciphertext format")
        segments = parts[2:]
    elif len(parts) == 3:
        segments = parts
    else:
        raise CredentialCryptoError("Invalid ciphertext format")
    iv, tag, data = (_strict_b64(p, "Invalid ciphertext encoding") for p in segments)
    if len(iv) != _IV_BYTES or len(tag) != _TAG_BYTES:
        raise CredentialCryptoError("Invalid ciphertext format")
    return kid, iv, tag, data


def _header(kid: str) -> bytes:
    return f"{CIPHERTEXT_VERSION}:{kid}".encode()


def decrypt(blob: str) -> str:
    """Decrypt a v2 or legacy value produced by lib/crypto.ts or :func:`encrypt`."""
    return _decrypt_with(_parse(blob), _keyring())


def decrypt_byo(blob: str) -> str:
    """Open an AI provider credential using only the BYO keyring (CORE #346)."""
    parsed = _parse(blob)
    return _decrypt_with(
        parsed,
        _parse_keyring(
            os.environ.get(BYO_KEY_ENV, ""),
            os.environ.get(BYO_PREVIOUS_KEYS_ENV, ""),
            BYO_KEY_ENV,
            BYO_PREVIOUS_KEYS_ENV,
        ),
    )


def _decrypt_with(
    parsed: tuple[str | None, bytes, bytes, bytes],
    keyring: tuple[_KeyEntry, tuple[_KeyEntry, ...]],
) -> str:
    kid, iv, tag, data = parsed
    current, previous = keyring
    entries = (current, *previous)
    if kid is not None:
        entry = next((e for e in entries if e.kid == kid), None)
        if entry is None:
            raise CredentialCryptoError(f"Ciphertext key id {kid} is not in the keyring")
        try:
            plaintext = AESGCM(entry.key).decrypt(iv, data + tag, _header(kid))
        except InvalidTag as exc:
            raise CredentialCryptoError(_TAMPERED) from exc
        return plaintext.decode("utf-8")
    for entry in entries:
        try:
            return AESGCM(entry.key).decrypt(iv, data + tag, None).decode("utf-8")
        except InvalidTag:
            continue
    raise CredentialCryptoError(_TAMPERED)


def _open_legacy(key: bytes, iv: bytes, tag: bytes, data: bytes) -> bool:
    try:
        AESGCM(key).decrypt(iv, data + tag, None)
    except InvalidTag:
        return False
    return True


def needs_reencryption_for(write_format: CiphertextWriteFormat, blob: str) -> bool:
    """Whether the re-encrypt job should rewrite ``blob`` for ``write_format``.

    v2 under another kid -> True; legacy the current key does not open -> True;
    legacy the current key opens -> only when writing v2 (Phase 2).
    """
    kid, iv, tag, data = _parse(blob)
    current, _ = _keyring()
    if kid is not None:
        return kid != current.kid
    if not _open_legacy(current.key, iv, tag, data):
        return True
    return write_format == "v2"


def needs_reencryption(blob: str) -> bool:
    """:func:`needs_reencryption_for` for :data:`CIPHERTEXT_WRITE_FORMAT`."""
    return needs_reencryption_for(CIPHERTEXT_WRITE_FORMAT, blob)


def _seal(key: bytes, iv: bytes, plaintext: str, write_format: CiphertextWriteFormat = "v2") -> str:
    kid = key_id(key)
    aad = _header(kid) if write_format == "v2" else None
    sealed = AESGCM(key).encrypt(iv, plaintext.encode("utf-8"), aad)
    data, tag = sealed[:-_TAG_BYTES], sealed[-_TAG_BYTES:]
    encoded = tuple(base64.b64encode(part).decode("ascii") for part in (iv, tag, data))
    return ":".join((CIPHERTEXT_VERSION, kid, *encoded) if write_format == "v2" else encoded)


def encrypt_as(write_format: CiphertextWriteFormat, plaintext: str) -> str:
    """Encrypt under the current key in an explicit format (tests, Phase 2 parity)."""
    current, _ = _keyring()
    return _seal(current.key, os.urandom(_IV_BYTES), plaintext, write_format)


def encrypt(plaintext: str) -> str:
    """Encrypt exactly as lib/crypto.ts encrypt() does, in CIPHERTEXT_WRITE_FORMAT.

    The Python services only ever *read* stored credentials; this exists for
    tests and parity checks.
    """
    return encrypt_as(CIPHERTEXT_WRITE_FORMAT, plaintext)


__all__ = [
    "CIPHERTEXT_VERSION",
    "CIPHERTEXT_WRITE_FORMAT",
    "KEY_ENV",
    "KEY_ID_LABEL",
    "PREVIOUS_KEYS_ENV",
    "CredentialCryptoError",
    "current_key_id",
    "decrypt",
    "encrypt",
    "encrypt_as",
    "key_id",
    "needs_reencryption",
    "needs_reencryption_for",
]

__all__ += ["BYO_KEY_ENV", "BYO_PREVIOUS_KEYS_ENV", "decrypt_byo"]
