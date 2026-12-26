import struct
import zlib
from dataclasses import dataclass

from reedsolo import RSCodec, ReedSolomonError

CODEWORD_SIZE = 255
BODY_SIZE = 223
HEADER = struct.Struct('>4sBB16sH')
KINDS = (1, 2, 3, 4, 5, 6)
MAX_PAYLOAD = BODY_SIZE - HEADER.size - 4
_RS = RSCodec(CODEWORD_SIZE - BODY_SIZE)


class IntegrityError(ValueError):
    """Media or index is corrupt, incompatible, or belongs to another snapshot."""


class UnsupportedVersion(IntegrityError):
    """A valid index declares a profile version this reader does not support."""


@dataclass(frozen=True)
class Packet:
    kind: int
    snapshot: bytes
    payload: bytes


def encode_packet(kind: int, snapshot: bytes, payload: bytes) -> bytes:
    if kind not in KINDS or len(snapshot) != 16 or len(payload) > MAX_PAYLOAD:
        raise ValueError('Invalid packet kind, snapshot ID or payload length')
    body = HEADER.pack(b'VDB1', 1, kind, snapshot, len(payload)) + payload
    body = body.ljust(BODY_SIZE - 4, b'\0')
    body += struct.pack('>I', zlib.crc32(body))
    return bytes(_RS.encode(body))


def decode_packet(codeword: bytes) -> Packet:
    if len(codeword) != CODEWORD_SIZE:
        raise IntegrityError('Truncated or oversized codeword')
    try:
        body = bytes(_RS.decode(codeword)[0])
    except ReedSolomonError as exc:
        raise IntegrityError('Uncorrectable Reed–Solomon packet') from exc
    magic, version, kind, snapshot, length = HEADER.unpack_from(body)
    if (magic != b'VDB1' or version != 1 or kind not in KINDS
            or length > MAX_PAYLOAD
            or zlib.crc32(body[:-4]) != struct.unpack('>I', body[-4:])[0]):
        raise IntegrityError('Invalid packet header or checksum')
    return Packet(kind, snapshot, body[HEADER.size:HEADER.size + length])
