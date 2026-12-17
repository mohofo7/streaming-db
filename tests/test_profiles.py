import json
import shutil

import numpy as np
import pytest

from streaming_db.codec import PROFILES, DCTCodec
from streaming_db.index import Directory, build_snapshot
from streaming_db.media import locate
from streaming_db.packet import IntegrityError, UnsupportedVersion, encode_packet
from streaming_db.store import VideoStore, encode

RECORDS = {f'k{i:02d}': bytes([i]) * 900 for i in range(12)}  # 12 x 6 chunks: needs dct-v2


@pytest.mark.parametrize('lanes,windows', [(1, 5), (7, 1), (7, 5)])
def test_locate_is_a_bijection_and_puts_second_bootstrap_in_window_one(lanes, windows):
    places = [locate(slot, lanes, windows) for slot in range(lanes * windows)]
    assert sorted(places) == [(w, lane) for w in range(windows) for lane in range(lanes)]
    if lanes > 1 and windows > 1:
        assert places[1] == (1, 0)


def test_v2_lanes_round_trip_in_one_frame():
    codec = DCTCodec('dct-v2')
    y, x = np.mgrid[:720, :1280]
    cover = (110 + 35 * np.sin(x / 40) + 25 * np.cos(y / 60)).astype('uint8')
    words = [encode_packet(4, bytes(16), bytes([lane]) * 50) for lane in range(codec.lanes)]
    words[3] = bytes(255)  # filler lane: valid RS, invalid header
    lanes = codec.decode_lanes([codec.embed(cover, words)])
    assert isinstance(lanes[3], IntegrityError)
    assert [p.payload for i, p in enumerate(lanes) if i != 3] == \
        [bytes([i]) * 50 for i in range(codec.lanes) if i != 3]
    with pytest.raises(ValueError):
        codec.decode([cover])


def test_dct_v1_layout_is_unchanged():
    expected = np.random.default_rng(2026).permutation(1280 * 720 // 64)[:255 * 8 * 6]
    assert np.array_equal(DCTCodec().indices, expected)
    assert DCTCodec('dct-v1').lanes == 1


@pytest.fixture(scope='module')
def v2_snapshot(tmp_path_factory, cover):
    folder = tmp_path_factory.mktemp('v2') / 'snap'
    with pytest.raises(ValueError):
        encode(cover, RECORDS, folder)  # dct-v1: 18 slots cannot hold 72 chunks
    return encode(cover, RECORDS, folder, profile='dct-v2')


@pytest.mark.parametrize('mode', ['hybrid', 'embedded', 'external'])
def test_v2_snapshot_reads_every_record_in_each_mode(v2_snapshot, mode):
    assert json.loads((v2_snapshot.parent / 'index.json').read_text())['profile'] == 'dct-v2'
    for key, value in RECORDS.items():
        store = VideoStore(v2_snapshot, mode=mode)
        assert store.get(key) == value
        assert store.source.slots == 18 * PROFILES['dct-v2'].lanes


def test_v2_embedded_detects_profile_and_reads_few_windows(v2_snapshot):
    store = VideoStore(v2_snapshot, mode='embedded')
    assert store.get('k11') == RECORDS['k11']
    assert store.source.profile == 'dct-v2'
    assert len(store.stats.segment_slots) <= 4


def test_v2_sidecar_read_survives_lost_first_window(v2_snapshot, tmp_path):
    copy = tmp_path / 'snap'
    shutil.copytree(v2_snapshot.parent, copy)
    first = copy / 'seg-000000.ts'
    first.write_bytes(bytes(len(first.read_bytes())))
    store = VideoStore(copy / 'video.m3u8', mode='external')
    assert store.get('k11') == RECORDS['k11']
    assert 0 not in store.stats.segment_slots


def test_sidecar_names_profile_and_rejects_unknown_ones():
    directory = build_snapshot({'a': b'x'}, 10, 'external').directory
    obj = json.loads(directory.to_bytes())
    assert obj['profile'] == 'dct-v1'
    obj['profile'] = 'dct-v9'
    with pytest.raises(UnsupportedVersion):
        Directory.from_bytes(json.dumps(obj).encode())
    obj['profile'] = 'nonsense'
    with pytest.raises(IntegrityError):
        Directory.from_bytes(json.dumps(obj).encode())


def test_unknown_profile_is_rejected_before_writing(cover, tmp_path):
    with pytest.raises(ValueError):
        encode(cover, {'a': b'x'}, tmp_path / 'out', profile='dct-v9')
    assert not (tmp_path / 'out').exists()


def test_dataset_keeps_its_codec_profile_across_versions(cover, tmp_path):
    from streaming_db.dataset import Dataset
    dataset = Dataset.create(tmp_path / 'ds', cover, {'k00': RECORDS['k00']}, profile='dct-v2')
    dataset.apply(puts={k: v for k, v in RECORDS.items() if k != 'k00'})
    catalog = json.loads((tmp_path / 'ds' / 'catalog.json').read_text())
    assert catalog['codec'] == 'dct-v2'
    reopened = Dataset.open(tmp_path / 'ds')
    assert reopened.get('k11') == RECORDS['k11']
    assert reopened.get('k00', version=1) == RECORDS['k00']
    plain = Dataset.create(tmp_path / 'plain', cover, {'a': b'x'})
    assert 'codec' not in json.loads((tmp_path / 'plain' / 'catalog.json').read_text())
    assert plain.get('a') == b'x'
