"""Values past 4 KB: files stored in index v4 snapshots, and whether they fit."""

import random
import subprocess
from dataclasses import dataclass

import pytest

from streaming_db.dataset import Dataset
from streaming_db.index import (
    CHUNK_SIZE,
    MAX_VALUE_V3,
    CapacityExceeded,
    Directory,
    build_snapshot,
)
from streaming_db.model import CorruptMedia, ModelDatabase, ModelSchema, generate_key
from streaming_db.packet import IntegrityError
from streaming_db.store import VideoStore, encode
from tests.test_store import _embedded_reader


@dataclass(frozen=True)
class File:
    name: str
    data: bytes


FILES = ModelSchema(File, 'name', name='file')


def test_long_value_round_trips_and_older_indexes_still_refuse_it():
    value = random.Random(1).randbytes(300_000)
    layout = build_snapshot({'a': b'x', 'big': value}, 600 * 7, 'hybrid', 4, lanes=7)
    assert Directory.from_bytes(layout.directory.to_bytes()) == layout.directory
    reader = _embedded_reader(layout.packets, 600 * 7)
    assert reader._record(*reader._embedded('big')) == value
    for version in (1, 2, 3):
        with pytest.raises(CapacityExceeded, match='4096'):
            build_snapshot({'big': value[:MAX_VALUE_V3 + 1]}, 600, 'hybrid', version)
    old = build_snapshot({'a': b'x'}, 600, 'external', 3).directory
    raw = old.to_bytes().replace(b'"length":1', b'"length":4097').replace(b'"count":1', b'"count":25')
    with pytest.raises(IntegrityError, match='bounds'):
        Directory.from_bytes(raw)


@pytest.mark.parametrize('size', [0xFFFE, 0xFFFF, 0x10000, 200_000])
def test_field_lengths_around_the_16_bit_limit(size):
    file = File('a', b'x' * size)
    raw = FILES.encode(file)
    assert FILES.decode(raw) == file
    assert len(raw) - size == len(FILES.encode(File('a', b''))) + (4 if size >= 0xFFFF else 0)


def test_overlong_field_length_is_refused():
    raw = FILES.encode(File('a', b'xy'))
    with pytest.raises(CorruptMedia, match='Overlong'):
        FILES.decode(raw[:-4] + b'\xff\xff\x00\x00\x00\x02xy')


def test_refusal_says_how_much_video_is_needed():
    with pytest.raises(CapacityExceeded, match=r"need 63 s .* has 20 s.*'big', has 10000 bytes "
                                               r'and takes 60 s.*dct-v2'):
        build_snapshot({'big': bytes(10_000)}, 20, 'hybrid', 4)
    with pytest.raises(CapacityExceeded, match='store less'):
        build_snapshot({'big': bytes(100_000)}, 20 * 7, 'hybrid', 4, lanes=7)


def test_fits_and_free_bytes_agree_with_what_can_be_written(cover, tmp_path):
    """The cover has 18 s, so 14 hold data once the index takes its share."""
    key = generate_key()
    dataset = Dataset.create(tmp_path / 'data', cover)
    room = dataset.free_bytes('a')
    assert room == 15 * CHUNK_SIZE
    store = ModelDatabase.open(dataset, [FILES], key=key).store(File)
    largest = next(n for n in range(room, 0, -1) if store.fits(File('a', bytes(n))))
    assert not store.fits(File('a', bytes(largest + 1)))
    assert not store.fits(File('a', bytes(10**8)))
    with pytest.raises(CapacityExceeded, match='s of video'):
        store.create(File('a', bytes(largest + 1)))
    assert dataset.head == 1 and dataset.orphans() == []
    store.create(File('a', bytes(largest)))
    assert store.get('a').data == bytes(largest)
    assert dataset.free_bytes('b') == 0
    assert dataset.free_bytes(FILES.key('a')) == room  # its own seconds count as free
    with pytest.raises(CapacityExceeded, match='s of video'):
        store.create(File('b', b'x'))
    with pytest.raises(PermissionError):
        Dataset('http://x/', dataset._catalog, remote_base='http://x/').free_bytes('a')


def test_fits_counts_the_moment_and_the_indexed_fields(cover, tmp_path):
    @dataclass(frozen=True)
    class Clip:
        name: str
        at: int
        kind: str
        data: bytes

    schema = ModelSchema(Clip, 'name', name='clip', moment='at', indexes=('kind',))
    dataset = Dataset.create(tmp_path / 'data', cover)
    store = ModelDatabase.open(dataset, [schema], key=None).store(Clip)
    largest = max(n for n in range(3000) if store.fits(Clip('a', 9, 'x', bytes(n))))
    assert 6 * CHUNK_SIZE < largest < 7 * CHUNK_SIZE  # seconds 3 to 9
    with pytest.raises(CapacityExceeded, match='No free second'):
        store.create(Clip('a', 9, 'x', bytes(largest + 1)))
    clip = Clip('a', 9, 'x', bytes(largest))
    store.create(clip)
    assert store.query(kind='x') == [clip]


def test_a_file_longer_than_the_request_budget_reads_from_video(tmp_path):
    """80 seconds of one record: more requests than a lookup of a small record may make."""
    cover = tmp_path / 'cover.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=1280x720:rate=4:duration=85', '-c:v', 'libx264',
                    '-preset', 'ultrafast', str(cover)], check=True, timeout=60)
    value = random.Random(5).randbytes(80 * CHUNK_SIZE)
    manifest = encode(cover, {'file': value}, tmp_path / 'out')
    assert VideoStore(manifest, mode='embedded').get('file') == value
