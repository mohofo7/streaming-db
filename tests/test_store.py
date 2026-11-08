import json
import subprocess

import pytest

from streaming_db.media import cover_profile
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


def test_frame_statistics_count_source_frames_not_upsampled_duplicates(snapshot):
    folder, mode = snapshot
    if mode == 'embedded':
        return
    reader = VideoStore(folder / 'video.m3u8', mode='external')
    assert reader.get('z') == b'last record'
    assert reader.stats.frames_decoded == 4  # The source fixture is four frames/second.


def test_explicit_sidecar_is_included_in_read_statistics(snapshot, tmp_path):
    folder, mode = snapshot
    if mode == 'embedded':
        return
    sidecar = tmp_path / 'cached-index.json'
    sidecar.write_bytes((folder / 'index.json').read_bytes())
    reader = VideoStore(folder / 'video.m3u8', mode='external', sidecar=sidecar)
    assert reader.get('z') == b'last record'
    assert reader.stats.bytes_received == sum(path.stat().st_size for path in
                                             (folder / 'video.m3u8', sidecar,
                                              folder / 'seg-000017.ts'))
    assert len(reader.stats.requests) == 3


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


@pytest.mark.parametrize('audio_seconds', [18, 20])
def test_audio_remains_playable_after_embedding(cover, tmp_path, audio_seconds):
    audible = tmp_path / 'audible.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-i', str(cover), '-f', 'lavfi', '-i',
                    f'sine=frequency=440:duration={audio_seconds}', '-c:v', 'copy', '-c:a', 'aac',
                    str(audible)], check=True, timeout=30)
    assert cover_profile(audible) == (4, 18)
    manifest = encode(audible, {'a': b'with audio'}, tmp_path / 'snapshot')
    result = subprocess.run(['ffmpeg', '-v', 'error', '-protocol_whitelist', 'file,crypto,data',
                             '-i', str(manifest), '-map', '0:a:0', '-t', '1', '-f', 's16le',
                             'pipe:1'], capture_output=True, check=True, timeout=30)
    assert len(result.stdout) > 8000 and any(result.stdout)
    assert VideoStore(manifest).get('a') == b'with audio'
