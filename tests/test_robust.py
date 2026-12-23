"""Detailed covers under a platform's bitrate cap (docs/robust.md)."""
import json
import subprocess

import numpy as np
import pytest

from streaming_db import media
from streaming_db.codec import DCTCodec
from streaming_db.dataset import CatalogError, Dataset, _catalog_with_checksum
from streaming_db.media import MediaError, encode_media, encode_robust, starved_windows
from streaming_db.packet import IntegrityError, Packet, encode_packet
from streaming_db.store import VideoStore, encode


def marked(codec, payload):
    y, x = np.mgrid[:720, :1280]
    cover = (110 + 35 * np.sin(x / 40) + 25 * np.cos(y / 60)).astype('uint8')
    return codec.embed(cover, [encode_packet(4, bytes(16), payload)] * codec.lanes)


@pytest.mark.parametrize('profile', ['dct-v1', 'dct-v2'])
@pytest.mark.parametrize('clean', [range(3, 9), range(18, 24)])
def test_clean_frames_outvote_frames_still_showing_the_previous_window(profile, clean):
    codec = DCTCodec(profile)
    now, before = marked(codec, b'now'), marked(codec, b'before')
    rng = np.random.default_rng(1)
    noisy = np.clip(before + rng.normal(0, 50, before.shape), 0, 255).astype('uint8')
    frames = [now if i in clean else noisy for i in range(24)]
    assert not any(isinstance(p, Packet) for p in codec.decode_lanes(frames, thorough=False))
    assert [p.payload for p in codec.decode_lanes(frames)] == [b'now'] * codec.lanes


def test_unmarked_window_still_fails():
    frames = np.random.default_rng(0).integers(0, 256, (24, 720, 1280), dtype='uint8')
    assert all(isinstance(p, IntegrityError) for p in DCTCodec('dct-v2').decode_lanes(frames))


@pytest.fixture(scope='module')
def detailed(tmp_path_factory):
    """Still bars with noise in seconds 2 and 3, where a capped encoder runs out of bits."""
    path = tmp_path_factory.mktemp('detailed') / 'cover.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                    'smptebars=size=1280x720:rate=12:duration=6', '-vf',
                    "noise=alls=30:allf=t:enable='between(t,2,3.9)'", '-c:v', 'libx264',
                    '-preset', 'ultrafast', '-crf', '10', '-pix_fmt', 'yuv420p', str(path)],
                   check=True, timeout=60)
    return path


def test_robust_softens_only_starved_seconds(detailed, tmp_path):
    packets = {i: Packet(4, bytes(16), bytes([i]) * 150) for i in range(42)}
    plain, robust = tmp_path / 'plain', tmp_path / 'robust'
    plain.mkdir(), robust.mkdir()
    encode_media(detailed, plain, packets, 12, 6, profile='dct-v2')
    lost = starved_windows(plain / 'video.m3u8', packets, 12, 6, 'dct-v2')
    assert lost and set(lost) <= {2, 3, 4}
    encode_robust(detailed, robust, packets, 12, 6, 'dct-v2')
    assert starved_windows(robust / 'video.m3u8', packets, 12, 6, 'dct-v2') == []
    assert (robust / 'seg-000000.ts').read_bytes() == (plain / 'seg-000000.ts').read_bytes()
    assert (robust / f'seg-{lost[0]:06d}.ts').read_bytes() != \
        (plain / f'seg-{lost[0]:06d}.ts').read_bytes()


def test_robust_gives_up_loudly_and_writes_nothing(cover, tmp_path, monkeypatch):
    monkeypatch.setattr(media, 'starved_windows', lambda *a: [0])
    monkeypatch.setattr(media, 'encode_media', lambda *a, **k: None)
    with pytest.raises(MediaError, match='too detailed'):
        encode(cover, {'a': b'x'}, tmp_path / 'out', robust=True)
    assert not (tmp_path / 'out').exists()


def test_oversized_segments_are_re_encoded_under_the_readers_limit(detailed, tmp_path,
                                                                   monkeypatch):
    encode(detailed, {'a': b'x' * 100}, tmp_path / 'free')
    largest = max(p.stat().st_size for p in (tmp_path / 'free').glob('*.ts'))
    monkeypatch.setattr(media, 'MAX_SEGMENT_BYTES', largest // 2)
    # Rate-capped x264 output varies from run to run; much below 12M the noisy record can be lost.
    monkeypatch.setattr(media, 'SEGMENT_CAP', ('-maxrate', '12M', '-bufsize', '12M'))
    manifest = encode(detailed, {'a': b'x' * 100}, tmp_path / 'capped')
    assert max(p.stat().st_size for p in manifest.parent.glob('*.ts')) < largest
    assert VideoStore(manifest).get('a') == b'x' * 100


def test_dataset_keeps_robust_across_versions(cover, tmp_path, monkeypatch):
    calls = []
    real = media.starved_windows
    monkeypatch.setattr(media, 'starved_windows', lambda *a: calls.append(1) or real(*a))
    dataset = Dataset.create(tmp_path / 'ds', cover, {'a': b'1'}, robust=True)
    dataset = Dataset.open(tmp_path / 'ds')
    created = len(calls)
    dataset.apply(puts={'b': b'2'})
    assert 0 < created < len(calls) and dataset.get('b') == b'2'
    dataset.rollback(1)
    catalog = json.loads((tmp_path / 'ds' / 'catalog.json').read_text())
    assert catalog['robust'] is True
    with pytest.raises(CatalogError):
        _catalog_with_checksum({**catalog, 'robust': False})
