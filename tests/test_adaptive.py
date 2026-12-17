import numpy as np
import pytest

from streaming_db.adaptive import AdaptiveDCTCodec
from streaming_db.codec import DCTCodec
from streaming_db.packet import encode_packet


def cover(seed=0):
    rng = np.random.default_rng(seed)
    base = np.add.outer(np.arange(720), np.arange(1280)) % 256
    return np.clip(base + rng.normal(0, 12, (720, 1280)), 0, 255).astype(np.uint8)


def test_defaults_match_dct_v1_bit_for_bit():
    luma, word = cover(), encode_packet(1, bytes(16), b'hello')
    assert np.array_equal(AdaptiveDCTCodec().embed(luma, word), DCTCodec().embed(luma, word))


@pytest.mark.parametrize('kwargs', [
    dict(key=b'k' * 32, texture=True, strength=16, compensation=0.75),
    dict(key=b'k' * 32, texture=True, strength=8, bits_per_frame=1020),
])
def test_adaptive_round_trip_without_channel(kwargs):
    codec = AdaptiveDCTCodec(**kwargs)
    bits = np.random.default_rng(1).integers(0, 2, codec.bits)
    marked = codec.embed_bits(cover(), bits)
    assert ((codec.scores(marked) > 0) == bits).mean() > 0.97


def test_wrong_key_reads_noise():
    bits = np.random.default_rng(2).integers(0, 2, 2040)
    marked = AdaptiveDCTCodec(key=b'a' * 32).embed_bits(cover(), bits)
    assert abs(((AdaptiveDCTCodec(key=b'b' * 32).scores(marked) > 0) == bits).mean() - 0.5) < 0.05


def test_rejects_bad_knobs():
    with pytest.raises(ValueError):
        AdaptiveDCTCodec(bits_per_frame=1000)
    with pytest.raises(ValueError):
        AdaptiveDCTCodec(compensation=0)
