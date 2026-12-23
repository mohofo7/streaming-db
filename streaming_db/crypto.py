"""AES-256-GCM envelope for model record payloads.

A sealed payload is ``b'SDBE' | format (1 byte) | nonce (12 bytes) | ciphertext | tag (16 bytes)``.
The record's dataset key (``<name>:<primary key>``) and the 5-byte header are authenticated as
associated data, so a sealed record cannot be moved to another key or have its header changed
without failing to decrypt. Record sizes and the record count stay visible, and so do primary
keys unless the store hides them: a hidden dataset key is ``~`` and a keyed 144-bit HMAC of
``<name>:<primary key>``, and it takes that key's place in the associated data. Indexed fields
add keyed tokens to the index: see ``field_tokens``.
"""

import base64
import binascii
import hashlib
import hmac
import os
import re
from collections.abc import Iterable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .model_errors import CorruptMedia, EncryptedRecord, InvalidKey, WrongKey

MAGIC = b'SDBE'
FORMAT = 1
KEY_SIZE = 32
_NONCE = 12
_TAG = 16
_HEADER = MAGIC + bytes([FORMAT])
SIGNATURE_SIZE = 4
TOKEN_SIZE = 2
OVERHEAD = len(_HEADER) + _NONCE + _TAG
_HIDDEN = re.compile(r'~[A-Za-z0-9_-]{24}\Z')


def generate_key() -> bytes:
    """Return a new random 32-byte AES-256 key."""
    return AESGCM.generate_key(bit_length=256)


def parse_key(text: str | bytes) -> bytes:
    """Decode a base64 key as written by ``streaming-db keygen``."""
    try:
        key = base64.b64decode(text.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidKey('Encryption key must be base64 text') from exc
    check_key(key)
    return key


def check_key(key: object) -> None:
    if type(key) is not bytes or len(key) != KEY_SIZE:
        raise InvalidKey(f'Encryption key must be {KEY_SIZE} bytes (AES-256)')


def hide_key(key: bytes, record_key: str) -> str:
    """Replace a dataset key by a token only holders of `key` can compute."""
    # A derived subkey keeps the AES key out of every other algorithm.
    subkey = hmac.digest(key, b'streaming-db hidden primary keys v1', hashlib.sha256)
    token = hmac.digest(subkey, record_key.encode(), hashlib.sha256)[:18]
    return '~' + base64.urlsafe_b64encode(token).decode()


def is_hidden_key(record_key: str) -> bool:
    return _HIDDEN.match(record_key) is not None


def field_tokens(key: bytes | None, digest: bytes, signature: bytes,
                 fields: Iterable[bytes]) -> bytes:
    """What the index says about one record's indexed fields, for filters to test.

    Four bytes that recognize the schema `signature`, then two per field. All are MACs over
    `digest`, the SHA-256 of the stored record. A sealed record has a fresh nonce, so equal field
    values give unrelated tokens and only holders of `key` can test a value. A filter must
    still check the records it reads: two bytes let one in 65,536 wrong ones through.
    """
    # Without a key anyone can test values, as they can read the plaintext records anyway.
    subkey = hmac.digest(key or bytes(KEY_SIZE), b'streaming-db field index v1', hashlib.sha256)
    return (hmac.digest(subkey, digest + b'\0' + signature, hashlib.sha256)[:SIGNATURE_SIZE]
            + b''.join(hmac.digest(subkey, digest + b'\1' + field, hashlib.sha256)[:TOKEN_SIZE]
                       for field in fields))


def is_sealed(data: bytes) -> bool:
    return data[:len(MAGIC)] == MAGIC


def seal(key: bytes, record_key: str, data: bytes) -> bytes:
    nonce = os.urandom(_NONCE)  # random 96-bit nonce; safe for far more writes than a key will see
    return _HEADER + nonce + AESGCM(key).encrypt(nonce, data, _HEADER + record_key.encode())


def open_sealed(key: bytes, record_key: str, data: bytes) -> bytes:
    if not is_sealed(data):
        raise EncryptedRecord('Record is not encrypted; open the dataset with key=None')
    if len(data) < OVERHEAD or data[len(MAGIC)] != FORMAT:
        raise CorruptMedia('Unsupported or truncated encrypted record')
    nonce = data[len(_HEADER):len(_HEADER) + _NONCE]
    try:
        return AESGCM(key).decrypt(nonce, data[len(_HEADER) + _NONCE:],
                                   _HEADER + record_key.encode())
    except InvalidTag as exc:
        raise WrongKey('Cannot decrypt record: wrong key, or the record was altered') from exc
