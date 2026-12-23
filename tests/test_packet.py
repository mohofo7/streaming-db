import uuid

import pytest

from streaming_db.packet import MAX_PAYLOAD, IntegrityError, decode_packet, encode_packet


def test_packet_roundtrip_and_byte_error_correction():
    snapshot = uuid.UUID('12345678-1234-5678-1234-567812345678').bytes
    encoded = bytearray(encode_packet(4, snapshot, b'hello\x00world'))
    for i in range(16):
        encoded[i * 7] ^= 0xA5
    packet = decode_packet(bytes(encoded))
    assert (packet.kind, packet.snapshot, packet.payload) == (4, snapshot, b'hello\x00world')


def test_uncorrectable_packet_is_never_returned():
    encoded = bytearray(encode_packet(4, bytes(16), b'hello'))
    encoded[:60] = bytes(x ^ 0xA5 for x in encoded[:60])
    with pytest.raises(IntegrityError):
        decode_packet(encoded)


@pytest.mark.parametrize('kind,snapshot,payload', [
    (0, bytes(16), b'x'), (6, bytes(16), b'x'), (4, bytes(15), b'x'),
    (4, bytes(16), b'x' * (MAX_PAYLOAD + 1)),
])
def test_invalid_packet_inputs(kind, snapshot, payload):
    with pytest.raises(ValueError):
        encode_packet(kind, snapshot, payload)


@pytest.mark.parametrize('data', [b'', bytes(254), bytes(256), bytes(255)])
def test_malformed_packet_is_rejected(data):
    with pytest.raises(IntegrityError):
        decode_packet(data)
