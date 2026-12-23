"""Records tied to a second of the video: index v4 extras, placement, datasets and the ORM."""

import random
import shutil
import subprocess
from dataclasses import dataclass

import pytest

from streaming_db.dataset import Dataset
from streaming_db.index import (
    CHUNK_SIZE,
    CapacityExceeded,
    Directory,
    Entry,
    _build_v2_tree,
    build_snapshot,
    decode_v2_page,
    place_changes,
    seal_layout,
)
from streaming_db.media import locate
from streaming_db.model import (
    InvalidModel,
    ModelDatabase,
    ModelSchema,
    ModelStore,
    generate_key,
)
from streaming_db.packet import IntegrityError, UnsupportedVersion
from streaming_db.store import VideoStore, encode
from tests.test_store import _embedded_reader


def _last_second(entry, lanes=1, windows=600):
    return max(locate(slot, lanes, windows)[0]
               for slot in range(entry.start, entry.start + entry.count))


@pytest.mark.parametrize('lanes', [1, 7])
def test_each_record_ends_in_its_moment_or_as_close_before_it_as_possible(lanes):
    records = {f'k{i}': bytes([i]) * 40 for i in range(6)}
    records['long'] = bytes(CHUNK_SIZE * 3)
    moments = {'k0': 40, 'k1': 40.9, 'k2': 41, 'long': 30, 'k3': 59.5}
    layout = build_snapshot(records, 60 * lanes, 'hybrid', 4, moments, lanes)
    seconds = {e.key: _last_second(e, lanes, 60) for e in layout.directory.entries}
    assert seconds['long'] == 30 and seconds['k3'] == 59 and seconds['k2'] == 41
    assert (seconds['k0'], seconds['k1']) == ((39, 40) if lanes == 1 else (40, 40))
    assert {e.key: e.moment for e in layout.directory.entries if e.moment is not None} == moments
    restored = Directory.from_bytes(layout.directory.to_bytes())
    assert restored == layout.directory
    if lanes == 1:
        reader = _embedded_reader(layout.packets, 60)
        assert reader.directory().entries == restored.entries
        assert reader._record(*reader._embedded('long')) == records['long']


def test_a_moment_without_room_is_refused_with_the_reason():
    with pytest.raises(CapacityExceeded, match='index fills the first 3 s'):
        build_snapshot({'a': b'x'}, 20, 'hybrid', 4, {'a': 2})
    assert build_snapshot({'a': b'x'}, 20, 'hybrid', 4, {'a': 3}).directory.entries[0].start == 3
    with pytest.raises(CapacityExceeded, match='after the end'):
        build_snapshot({'a': b'x'}, 20, 'hybrid', 4, {'a': 20})
    for bad in (-1, float('nan'), float('inf'), True, '3', 601):
        with pytest.raises(ValueError):
            build_snapshot({'a': b'x'}, 20, 'hybrid', 4, {'a': bad})
    with pytest.raises(ValueError, match='needs a record'):
        build_snapshot({'a': b'x'}, 20, 'hybrid', 4, {'b': 5})
    with pytest.raises(ValueError, match='v4'):
        build_snapshot({'a': b'x'}, 20, 'hybrid', 2, {'a': 5})


def test_random_changes_never_deliver_late_and_report_every_difference():
    rng = random.Random(3)
    slots, placed_count = 120, 0
    records = {f'k{i:02}': rng.randbytes(90) for i in range(10)}
    moments = {key: rng.randrange(60, 120) for key in list(records)[:5]}
    layout = build_snapshot(records, slots, 'hybrid', 4, moments)
    for _ in range(200):
        puts = {f'k{rng.randrange(20):02}': rng.randbytes(rng.randrange(400)) for _ in range(2)}
        changes = {key: rng.choice([None, rng.randrange(60, 120)])
                   for key in puts if rng.random() < 0.7}
        deletes = {key for key in rng.sample(sorted(records), 1)
                   if key not in puts and len(records) > 8}
        records = {k: v for k, v in records.items() if k not in deletes} | puts
        moments = {k: v for k, v in (moments | changes).items()
                   if v is not None and k in records}
        before = layout
        placed = place_changes(layout.directory, puts, deletes, changes)
        if placed is None:
            layout = build_snapshot(records, slots, 'hybrid', 4, moments)
        else:
            placed_count += 1
            layout = seal_layout(placed[0], records, slots, 'hybrid', 4)
            for slot in set(range(slots)) - placed[1]:
                assert before.packets.get(slot) == layout.packets.get(slot)
        directory = Directory.from_bytes(layout.directory.to_bytes())
        assert {e.key: e.moment for e in directory.entries if e.moment is not None} == moments
        assert all(_last_second(e) <= e.moment for e in directory.entries if e.key in moments)
    assert placed_count > 100


def test_a_new_moment_moves_a_record_that_has_none():
    layout = build_snapshot({'a': b'x', 'b': b'y'}, 20, 'hybrid', 4)
    assert {e.key: e.start for e in layout.directory.entries} == {'a': 18, 'b': 19}
    entries, changed = place_changes(layout.directory, {'c': b'z'}, (), {'c': 19})
    assert {e.key: e.start for e in entries} == {'a': 18, 'b': 17, 'c': 19}
    assert {17, 19} <= changed and 18 not in changed


def test_unknown_extras_are_kept_and_critical_ones_refused():
    def page(extras):
        entry = Entry('a', 5, 1, 3, bytes(32), extras)
        root = _build_v2_tree([entry], 4).root
        return decode_v2_page(3, root.payload, 0, 20, 3, 4).entries, entry

    found, entry = page(bytes([1, 4, 0, 0, 0x27, 0x10, 9, 2, 7, 7]))
    assert found == [entry] and entry.moment == 10
    with pytest.raises(UnsupportedVersion):
        page(bytes([128, 0]))
    for broken in ([1, 3, 0, 0, 0], [9, 5, 1], [9], [9, 0, 9, 0], [9, 0, 1, 4, 0, 0, 0, 0]):
        with pytest.raises(IntegrityError):
            page(bytes(broken))


def test_dataset_keeps_moments_through_both_kinds_of_write(cover, tmp_path):
    dataset = Dataset.create(tmp_path / 'data', cover, {'a': b'alpha', 'b': b'beta'},
                             moments={'a': 9.5})
    dataset.apply({'c': b'gamma'}, moments={'c': 9})        # beside a: only some seconds change
    dataset.update('a', b'ALPHA')                           # keeps its moment
    assert dataset.moments() == {'a': 9.5, 'c': 9}
    dataset.apply({f'd{i}': b'd' for i in range(8)})        # most seconds change: full encode
    assert dataset.moments() == {'a': 9.5, 'c': 9}
    dataset.apply({'a': b'free'}, moments={'a': None})
    assert Dataset.open(tmp_path / 'data').moments() == {'c': 9}
    assert dataset.moments(version=1) == {'a': 9.5}
    assert dataset.get('a') == b'free' and dataset.get('c') == b'gamma'
    head = dataset.head
    with pytest.raises(CapacityExceeded, match='after the end'):
        dataset.apply({'z': b'z'}, moments={'z': 18})
    with pytest.raises(ValueError, match='put'):
        dataset.apply({'z': b'z'}, moments={'y': 9})
    assert Dataset.open(tmp_path / 'data').head == head


@pytest.mark.parametrize('profile', ['dct-v1', 'dct-v2'])
def test_the_seconds_up_to_a_moment_are_enough_to_read_it(cover, tmp_path, profile):
    """What a player has seen when playback reaches the moment."""
    manifest = encode(cover, {'a': b'a' * 300, 'b': b'b'}, tmp_path / 'out', profile=profile,
                      moments={'a': 8})
    folder, partial = manifest.parent, tmp_path / 'partial'
    shutil.copytree(folder, partial)
    for path in sorted(partial.glob('seg-*.ts'))[9:]:
        path.unlink()
    assert VideoStore(partial / 'video.m3u8', mode='embedded').get('a') == b'a' * 300


@dataclass(frozen=True)
class Step:
    name: str
    at: float | None
    note: str = ''


@pytest.mark.parametrize('hidden', [False, True])
def test_orm_reads_a_stretch_of_the_video(cover, tmp_path, hidden):
    schema = ModelSchema(Step, 'name', name='step', moment='at')
    key = generate_key() if hidden else None
    dataset = Dataset.create(tmp_path / 'data', cover)
    db = ModelDatabase.open(dataset, [schema], key=key, hide_keys=hidden)
    flour, eggs, free = Step('flour', 9.0), Step('eggs', 12.5), Step('credits', None)
    with db.session() as session:
        for step in (eggs, flour, free):
            session.create(step)
    store = db.store(Step)
    assert store.between(0, 18) == [flour, eggs]
    assert store.between(9, 12.5) == [flour] and store.between(10, 12) == []
    store.update(Step('flour', 13.0))
    assert store.between(9, 18) == [eggs, Step('flour', 13.0)]
    store.update(Step('eggs', None))
    store.create(Step('milk', 11.0))
    new_key = generate_key()
    db.rotate_key(new_key, hide_keys=not hidden)
    reopened = ModelStore.open(tmp_path / 'data', schema, key=new_key, hide_keys=not hidden)
    assert [step.name for step in reopened.between(0, 18)] == ['milk', 'flour']
    assert reopened.get('credits') == free
    head = Dataset.open(tmp_path / 'data').head
    with pytest.raises(InvalidModel, match="'at'"):
        reopened.create(Step('late', -1.0))
    assert Dataset.open(tmp_path / 'data').head == head


def test_schema_moment_must_name_a_number():
    for moment in ('note', 'missing', 3):
        with pytest.raises(InvalidModel):
            ModelSchema(Step, 'name', moment=moment)
    plain = ModelSchema(Step, 'name')
    assert plain.encode(Step('a', 1.0)) == ModelSchema(Step, 'name', moment='at').encode(
        Step('a', 1.0))
    with pytest.raises(InvalidModel, match='moment'):
        ModelStore(plain, object(), key=None).between(0, 1)


def test_moments_survive_a_reencode_read_from_the_video_alone(tmp_path):
    """24 fps, re-encoded with 2-second GOPs, index included: no sidecar."""
    cover = tmp_path / 'cover.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=1280x720:rate=24:duration=12', '-c:v', 'libx264', '-preset',
                    'ultrafast', '-crf', '18', str(cover)], check=True, timeout=60)
    manifest = encode(cover, {'a': b'at six', 'b': b'at ten'}, tmp_path / 'out',
                      moments={'a': 6.5, 'b': 10})
    again = tmp_path / 'again' / 'video.m3u8'
    again.parent.mkdir()
    subprocess.run(['ffmpeg', '-v', 'error', '-i', str(manifest), '-c:v', 'libx264', '-preset',
                    'veryfast', '-crf', '23', '-g', '48', '-hls_time', '4',
                    '-hls_playlist_type', 'vod', str(again)], check=True, timeout=120)
    store = VideoStore(again, mode='embedded')
    assert {e.key: (e.moment, e.start) for e in store.directory().entries} == {
        'a': (6.5, 6), 'b': (10, 10)}
    assert store.scan() == {'a': b'at six', 'b': b'at ten'}
