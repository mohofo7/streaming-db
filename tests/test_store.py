import json

import pytest

from streaming_db.packet import IntegrityError
from streaming_db.store import VideoStore, encode


RECORDS = {'a': b'alpha', 'm': b'middle' * 50, 'z': b'last record'}


@pytest.fixture(scope='module', params=['external', 'embedded', 'hybrid'])
def snapshot(request, tmp_path_factory, cover):
    folder = tmp_path_factory.mktemp(request.param) / 'snapshot'
    encode(cover, RECORDS, folder, mode=request.param)
    return folder, request.param


def test_three_modes_recover_pixels_not_sidecar_values(snapshot):
    folder, mode = snapshot
    reader = VideoStore(folder / 'video.m3u8', mode=mode)
    for key, expected in RECORDS.items():
        assert reader.get(key) == expected
    assert (folder / 'index.json').exists() == (mode != 'embedded')
    with pytest.raises(KeyError):
        reader.get('missing')


def test_late_record_reads_only_index_and_its_window(snapshot):
    folder, mode = snapshot
    reader = VideoStore(folder / 'video.m3u8', mode=mode)
    assert reader.get('z') == b'last record'
    assert reader.stats.segment_slots == ([17] if mode != 'embedded' else [0, 2, 4, 17])
    assert reader.stats.frames_decoded <= 32


def test_hybrid_survives_invalid_or_absent_sidecar(snapshot):
    folder, mode = snapshot
    if mode != 'hybrid':
        return
    sidecar = folder / 'index.json'
    original = sidecar.read_bytes()
    try:
        sidecar.write_text('{}')
        assert VideoStore(folder / 'video.m3u8').get('z') == b'last record'
        sidecar.unlink()
        assert VideoStore(folder / 'video.m3u8').get('z') == b'last record'
        obj = json.loads(original)
        obj['snapshot'] = '00' * 16
        sidecar.write_text(json.dumps(obj))
        assert VideoStore(folder / 'video.m3u8').get('z') == b'last record'
        with pytest.raises(IntegrityError):
            VideoStore(folder / 'video.m3u8', mode='external').get('z')
    finally:
        sidecar.write_bytes(original)


def test_encode_never_overwrites_existing_output(cover, tmp_path):
    folder = tmp_path / 'existing'
    folder.mkdir()
    sentinel = folder / 'keep.txt'
    sentinel.write_text('keep')
    with pytest.raises(FileExistsError):
        encode(cover, RECORDS, folder)
    assert sentinel.read_text() == 'keep'
