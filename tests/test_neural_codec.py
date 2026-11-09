import numpy as np
import pytest

from scripts import benchmark as bench
from scripts import neural_codec as nc
from scripts.benchmark_metrics import packet_diagnostic, sample_codeword
from streaming_db.packet import Packet, encode_packet


class FakeModel:
    """Writes each bit as a +/-0.2 block in a gray tile; enough to exercise layout and plumbing."""
    def __init__(self):
        self.embeds = 0

    def embed(self, tiles, msgs):
        self.embeds += 1
        out = tiles.copy()
        blocks = (msgs * 0.4 - 0.2).reshape(len(msgs), 8, 32)
        out[:, :, :320, :] += np.repeat(np.repeat(blocks, 40, 1), 10, 2)[:, None]
        return out

    def detect(self, tiles):
        means = tiles[:, 0, :320, :].reshape(len(tiles), 8, 40, 32, 10).mean((2, 4)) - 0.5
        return np.concatenate([np.ones((len(tiles), 1)), means.reshape(len(tiles), 256)], 1)


class FakeTileCodec(nc.VideoSealTileCodec):
    def _call(self, name, tiles, *args):
        return getattr(self.model, name)(tiles, *args)


def gray_frames(count):
    frames = np.full((count, nc.PIXELS * 3 // 2), 128, np.uint8)
    frames[:, :nc.PIXELS] = 126
    return frames


def test_tile_layout_round_trips_and_pads_codeword_to_eight_messages():
    rgb = np.random.default_rng(1).random((720, 1280, 3), dtype=np.float32)
    tiles = nc.to_tiles(rgb)
    assert tiles.shape == (8, 3, 360, 320)
    assert np.array_equal(tiles[5], rgb[360:, 320:640].transpose(2, 0, 1))
    assert np.array_equal(nc.from_tiles(tiles), rgb)
    msgs = nc.messages(bytes(range(255)))
    assert msgs.shape == (8, 256) and not msgs[-1, -8:].any()
    with pytest.raises(ValueError, match='complete codeword'):
        nc.messages(b'\0' * 254)


def test_bounded_window_embed_and_decode_recover_exact_packet_with_step_reuse():
    model = FakeModel()
    codec = FakeTileCodec(None, model=model)
    packet = Packet(2, b'\x07' * 16, b'neural-window' * 10)
    frames = gray_frames(24)
    codec.embed_window(frames, encode_packet(packet.kind, packet.snapshot, packet.payload))
    assert model.embeds == 24 // nc.STEP
    assert not np.array_equal(frames[0], gray_frames(1)[0])
    assert np.array_equal(frames[:, nc.PIXELS:], gray_frames(24)[:, nc.PIXELS:])
    observed, sampled = sample_codeword(frames, codec)
    assert sampled == 8
    assert packet_diagnostic(observed, packet)['exact']


def test_unpinned_or_mismatched_weights_are_rejected_before_loading(tmp_path):
    weights = tmp_path / 'model.jit'
    weights.write_bytes(b'not the pinned checkpoint')
    with pytest.raises(ValueError, match='does not match'):
        nc.VideoSealTileCodec(weights)


class FlatDCT(bench.DCTWindowCodec):
    profile = 'test-non-dct'
    pix_fmt = 'yuv420p'
    frame_shape = nc.VideoSealTileCodec.frame_shape

    def scores(self, frame):
        return self.codec.scores(frame[:nc.PIXELS].reshape(720, 1280))


def test_non_dct_profile_uses_offline_windows_and_never_claims_reader_transport(cover, tmp_path):
    report = bench.run(cover, tmp_path / 'run', cases=['baseline'], timeout=60, codec=FlatDCT())
    case = report['cases']['baseline']
    assert report['profile'] == 'test-non-dct'
    assert case['status'] == 'passed'
    assert case['transport_status'] == 'not_evaluated' and case['reads'] is None
    assert {p['status'] for p in case['packets'].values()} == {'passed'}
    assert report['embedding']['embedded_windows'] == len(case['packets'])


def test_cli_requires_weights_exactly_for_videoseal(tmp_path):
    with pytest.raises(SystemExit):
        bench.main(['--cover', 'x.mp4', '--output', str(tmp_path / 'o'), '--codec', 'videoseal'])
    with pytest.raises(SystemExit):
        bench.main(['--cover', 'x.mp4', '--output', str(tmp_path / 'o'), '--weights', 'w.jit'])


def test_strength_sets_upstream_blender_scale_and_is_part_of_profile():
    model = FakeModel()
    model.blender = type('Blender', (), {'scaling_w': 0.2})()
    codec = FakeTileCodec(None, model=model, strength=0.4)
    assert model.blender.scaling_w == 0.4
    assert codec.profile == 'videoseal-1.0-tile8-experimental-s0.4'
    with pytest.raises(ValueError, match='strength'):
        FakeTileCodec(None, model=FakeModel(), strength=0)
