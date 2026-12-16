"""AES-256-GCM envelope for model record payloads.

A sealed payload is ``b'SDBE' | format (1 byte) | nonce (12 bytes) | ciphertext | tag (16 bytes)``.
The record's dataset key (``<name>:<primary key>``) and the 5-byte header are authenticated as
associated data, so a sealed record cannot be moved to another key or have its header changed
without failing to decrypt. Primary keys, record sizes and the record count stay visible.
"""

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .model_errors import CorruptMedia, EncryptedRecord, InvalidKey, WrongKey

MAGIC = b'SDBE'
FORMAT = 1
KEY_SIZE = 32
_NONCE = 12
_TAG = 16
_HEADER = MAGIC + bytes([FORMAT])
OVERHEAD = len(_HEADER) + _NONCE + _TAG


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
