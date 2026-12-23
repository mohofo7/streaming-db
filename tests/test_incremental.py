"""Index v3 and v4, and writes that re-encode only the seconds that changed."""

import hashlib
import json
import random
import subprocess
from pathlib import Path

import pytest

from streaming_db import dataset as dataset_module
from streaming_db import media
from streaming_db import store as store_module
from streaming_db.dataset import Dataset
from streaming_db.index import (
    CHUNK_SIZE,
    CapacityExceeded,
    Directory,
    build_snapshot,
    place_changes,
    seal_layout,
)
from streaming_db.packet import IntegrityError
from streaming_db.store import VideoStore
from tests.test_store import _embedded_reader


def _slots(entry):
    return set(range(entry.start, entry.start + entry.count))


@pytest.mark.parametrize('version', [3, 4])
def test_placement_keeps_unchanged_records_and_reports_every_difference(version):
    rng = random.Random(7)
    slots = 120
    records = {f'k{i:02}': rng.randbytes(rng.randrange(400)) for i in range(12)}
    layout = build_snapshot(records, slots, 'hybrid', version=version)
    placed_count = 0
    for _ in range(150):
        puts = {f'k{rng.randrange(40):02}': rng.randbytes(rng.randrange(900))
                for _ in range(rng.randrange(3))}
        deletes = {key for key in rng.sample(sorted(records), min(2, len(records)))
                   if key not in puts and len(records) > 3}
        old = {entry.key: entry for entry in layout.directory.entries}
        result = {key: value for key, value in records.items() if key not in deletes} | puts
        placed = place_changes(layout.directory, puts, deletes)
        if placed is None:
            try:
                layout = build_snapshot(result, slots, 'hybrid', version=version)
            except CapacityExceeded:
                continue
        else:
            placed_count += 1
            entries, changed = placed
            before = layout
            layout = seal_layout(entries, result, slots, 'hybrid', version)
            for slot in set(range(slots)) - changed:
                assert before.packets.get(slot) == layout.packets.get(slot)
            for key in deletes:
                assert _slots(old[key]) <= changed
            assert [entry.key for entry in entries] == sorted(result)
        records = result
        directory = Directory.from_bytes(layout.directory.to_bytes())
        assert directory == layout.directory
        reader = _embedded_reader(layout.packets, slots)
        assert reader.directory().entries == directory.entries
        for key in rng.sample(sorted(records), 2):
            assert reader._record(*reader._embedded(key)) == records[key]
    assert placed_count > 75


def test_place_changes_gives_up_when_nothing_fits_in_one_piece():
    layout = build_snapshot({'a': b'x', 'b': b'y'}, 20, 'hybrid', version=4)
    assert place_changes(layout.directory, {'c': bytes(CHUNK_SIZE * 14)}, ()) is not None
    assert place_changes(layout.directory, {'c': bytes(CHUNK_SIZE * 16)}, ()) is None


@pytest.mark.parametrize('version', [3, 4])
def test_rejects_overlapping_records_and_a_foreign_sidecar(version):
    layout = build_snapshot({'a': b'x', 'b': b'y'}, 20, 'hybrid', version=version)
    raw = json.loads(layout.directory.to_bytes())
    raw['entries'][0]['start'] = raw['entries'][1]['start']
    with pytest.raises(IntegrityError):
        Directory.from_bytes(json.dumps(raw).encode())
    other = seal_layout(layout.directory.entries, {'a': b'x', 'b': b'y'}, 20, 'hybrid', version)
    reader = _embedded_reader(layout.packets, 20)
    reader._check_media(layout.directory)
    with pytest.raises(IntegrityError, match='different snapshots'):
        reader._check_media(other.directory)


@pytest.fixture(scope='module')
def talking_cover(tmp_path_factory):
    """24 fps with B-frames, and video that starts 0.3 s after the audio."""
    path = tmp_path_factory.mktemp('talking') / 'cover.mp4'
    subprocess.run([
        'ffmpeg', '-v', 'error', '-itsoffset', '0.3', '-f', 'lavfi', '-i',
        'testsrc2=size=1280x720:rate=24:duration=16', '-f', 'lavfi', '-i',
        'sine=frequency=440:duration=16', '-c:v', 'libx264', '-preset', 'ultrafast', '-bf', '2',
        '-crf', '18', '-pix_fmt', 'yuv420p', '-fps_mode', 'passthrough', '-c:a', 'aac',
        str(path)], check=True, timeout=60, stdin=subprocess.DEVNULL)
    assert float(media.probe(path)['streams'][0]['start_time']) > 0.2
    return path


def _run(*command):
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL)


def _packets(folder, stream, fields):
    return _run('ffprobe', '-v', 'error', '-select_streams', stream, '-show_data_hash', 'md5',
                '-show_entries', f'packet={fields}', '-of', 'csv=p=0',
                str(folder / 'video.m3u8')).stdout.split()


def test_part_encodes_the_same_frames_as_a_full_encode(talking_cover, tmp_path):
    fps, windows = media.cover_profile(talking_cover)
    hashes = {}
    for name, part in (('full', None), ('part', range(6, 8)), ('head', range(0, 1))):
        folder = tmp_path / name
        folder.mkdir()
        media.encode_media(talking_cover, folder, {}, fps, windows, crf=0, part=part)
        for window in part or (0, 6, 7):
            hashes.setdefault(window, set()).add(_run(
                'ffmpeg', '-v', 'error', '-i', str(folder / f'seg-{window:06d}.ts'), '-an',
                '-f', 'md5', '-').stdout)
    assert {window: len(found) for window, found in hashes.items()} == {0: 1, 6: 1, 7: 1}


def _hashes(folder):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.glob('seg-*.ts')}


def test_update_reuses_segments_and_leaves_a_clean_stream(talking_cover, tmp_path):
    dataset = Dataset.create(tmp_path / 'data', talking_cover, {'a': b'alpha', 'b': b'beta'})
    dataset.create_record('c', b'gamma')
    dataset.delete('a')
    first, second, third = (tmp_path / 'data' / row['path'] for row in dataset.versions())
    # Index (4 slots) plus the changed record; everything else is the same file.
    for old, new in ((first, second), (second, third)):
        before, after = _hashes(old), _hashes(new)
        assert before.keys() == after.keys()
        assert sum(before[name] != after[name] for name in before) == 4
    assert dataset.records() == {'b': b'beta', 'c': b'gamma'}
    assert dataset.records(version=1) == {'a': b'alpha', 'b': b'beta'}
    # The deleted value is gone from the video, not only from the index.
    source = VideoStore(third / 'video.m3u8').source
    source.set_profile('dct-v1')
    payloads = []
    for slot in range(source.slots):
        source.begin_read()
        try:
            payloads.append(source.packet(slot).payload)
        except IntegrityError:
            pass
    assert any(b'gamma' in payload for payload in payloads)
    assert not any(b'alpha' in payload for payload in payloads)
    # No counter jumps or timestamp gaps, and the original audio.
    assert _run('ffmpeg', '-v', 'warning', '-i', str(third / 'video.m3u8'), '-c', 'copy',
                str(tmp_path / 'joined.mp4')).stderr == ''
    assert sorted(_packets(first, 'v', 'pts_time')) == sorted(_packets(third, 'v', 'pts_time'))
    audio = [[line.split('MD5:')[1].strip(',') for line in _packets(folder, 'a', 'data_hash')]
             for folder in (first, third)]
    assert audio[0] == audio[1] and len(audio[0]) > 500


@pytest.mark.parametrize('mode', ['external', 'embedded', 'hybrid'])
@pytest.mark.parametrize('profile', ['dct-v1', 'dct-v2'])
def test_incremental_writes_match_the_records(cover, tmp_path, monkeypatch, mode, profile):
    incremental = []

    def update(*args):
        result = store_module._update(*args)
        incremental.append(result is not None)
        return result

    monkeypatch.setattr(dataset_module, '_update', update)
    records = {f'k{i}': bytes([i]) * 200 for i in range(3)}
    dataset = Dataset.create(tmp_path / 'data', cover, records, mode=mode, profile=profile)
    dataset.apply({'new': b'n' * 90, 'k1': b'changed'}, ['k0'])
    dataset.apply({'k2': bytes([9]) * 180})
    expected = {'k1': b'changed', 'k2': bytes([9]) * 180, 'new': b'n' * 90}
    assert Dataset.open(tmp_path / 'data').records() == expected
    assert {key: dataset.get(key) for key in dataset.keys()} == expected
    assert dataset.records(version=1) == records
    with pytest.raises(KeyError):
        dataset.get('k0')
    assert True in incremental


def test_older_snapshots_upgrade_on_the_next_write(cover, tmp_path, monkeypatch):
    encode = store_module._encode
    monkeypatch.setattr(dataset_module, '_encode',
                        lambda *args, version, **options: encode(*args, **options))
    dataset = Dataset.create(tmp_path / 'data', cover, {'a': b'alpha', 'b': b'beta'})
    monkeypatch.undo()

    def version(number):
        path = Path(tmp_path / 'data' / dataset.versions()[number - 1]['path'])
        return json.loads((path / 'index.json').read_text())['version']

    dataset.update('a', b'ALPHA')
    assert [version(1), version(2)] == [2, 4]
    assert dataset.records(version=1) == {'a': b'alpha', 'b': b'beta'}
    assert dataset.records() == {'a': b'ALPHA', 'b': b'beta'}


def test_changed_encoder_settings_fall_back_to_a_full_encode(cover, tmp_path, monkeypatch):
    dataset = Dataset.create(tmp_path / 'data', cover, {'a': b'alpha', 'b': b'beta'})
    seen = iter(range(100))
    monkeypatch.setattr(media, '_parameter_sets', lambda raw: next(seen))
    dataset.update('a', b'ALPHA')
    old, new = (tmp_path / 'data' / row['path'] for row in dataset.versions())
    assert dataset.records() == {'a': b'ALPHA', 'b': b'beta'}
    assert dataset.orphans() == [] and not list((tmp_path / 'data' / 'snapshots').glob('.*'))
    assert _hashes(old)['seg-000000.ts'] != _hashes(new)['seg-000000.ts']


def test_a_v3_dataset_moves_to_v4_without_a_full_encode(cover, tmp_path, monkeypatch):
    encode = store_module._encode
    monkeypatch.setattr(dataset_module, '_encode',
                        lambda *args, version, **options: encode(*args, version=3, **options))
    dataset = Dataset.create(tmp_path / 'data', cover, {'a': b'alpha', 'b': b'beta'})
    monkeypatch.setattr(dataset_module, '_encode', None)  # a full encode would fail here
    dataset.apply({'c': b'gamma'}, moments={'c': 9})
    old, new = (json.loads((tmp_path / 'data' / row['path'] / 'index.json').read_text())
                for row in dataset.versions())
    assert (old['version'], new['version']) == (3, 4)
    assert dataset.records() == {'a': b'alpha', 'b': b'beta', 'c': b'gamma'}
    assert dataset.moments() == {'c': 9}
