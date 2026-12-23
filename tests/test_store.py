import hashlib
import json
import struct
import subprocess

import pytest

from streaming_db.index import BOOTSTRAP2, CapacityExceeded, MODES, build_snapshot
from streaming_db.media import ReadStats, cover_profile
from streaming_db.packet import IntegrityError, Packet, UnsupportedVersion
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
    assert reader.stats.segment_slots == ([17] if mode != 'embedded' else [0, 2, 17])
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
        obj['version'] = 77
        sidecar.write_text(json.dumps(obj))
        with pytest.raises(UnsupportedVersion):
            VideoStore(folder / 'video.m3u8').get('z')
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


def test_encode_rejects_over_capacity_before_creating_output(cover, tmp_path):
    output = tmp_path / 'too-many'
    records = {f'k{index:02}': b'x' for index in range(20)}
    with pytest.raises(CapacityExceeded):
        encode(cover, records, output)
    assert not output.exists()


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


class _PacketSource:
    def __init__(self, packets, slots):
        self.packets = packets
        self.slots = slots
        self.reads = []
        self.stats = ReadStats()

    def packet(self, slot):
        self.reads.append(slot)
        return self.packets[slot]

    def begin_read(self):
        pass

    def allow_windows(self, count):
        pass


def _records(count=10):
    return {f'k{index:02}': bytes([index]) for index in range(count)}


def _embedded_reader(packets, slots=18):
    reader = object.__new__(VideoStore)
    reader.source = _PacketSource(packets, slots)
    reader.mode = 'embedded'
    reader.sidecar = None
    reader.expected = None
    return reader


def _with_root_payload(layout, payload):
    packets = dict(layout.packets)
    root = packets[2]
    packets[2] = Packet(root.kind, root.snapshot, payload)
    digest = hashlib.sha256(payload).digest()
    bootstrap = BOOTSTRAP2.pack(2, MODES.index('embedded'), 18, layout.pages,
                                layout.height, digest)
    for slot in (0, 1):
        packets[slot] = Packet(1, root.snapshot, bootstrap)
    return packets


def _with_child_payload(layout, child_slot, payload):
    packets = dict(layout.packets)
    child = packets[child_slot]
    packets[child_slot] = Packet(child.kind, child.snapshot, payload)
    root_payload = bytearray(packets[2].payload)
    offset = 2
    for _ in range(root_payload[1]):
        key_length = root_payload[offset]
        slot_offset = offset + 1 + key_length
        slot = struct.unpack_from('>H', root_payload, slot_offset)[0]
        digest_offset = slot_offset + 2
        if slot == child_slot:
            root_payload[digest_offset:digest_offset + 16] = \
                hashlib.sha256(payload).digest()[:16]
            break
        offset = digest_offset + 16
    packets = _with_root_payload(layout, bytes(root_payload))
    packets[child_slot] = Packet(child.kind, child.snapshot, payload)
    return packets


def _child_slot_offset(payload, child_index):
    offset = 2
    for _ in range(child_index):
        key_length = payload[offset]
        offset += 1 + key_length + 2 + 16
    return offset + 1 + payload[offset]


def test_v2_embedded_descent_reads_one_page_per_level():
    layout = build_snapshot(_records(), 18, 'embedded')
    reader = _embedded_reader(layout.packets)
    entry, snapshot_id, digest = reader._embedded('k09')
    assert entry.key == 'k09'
    assert snapshot_id == layout.directory.snapshot
    assert digest == layout.directory.root_digest
    assert layout.height == 2
    assert layout.pages == 4
    assert reader.source.reads == [0, 2, 5]


@pytest.mark.parametrize(('key', 'reads'), [
    ('zzzz', [0, 2]),
    ('k08x', [0, 2, 5]),
])
def test_v2_embedded_missing_keys_do_not_read_data(key, reads):
    layout = build_snapshot(_records(), 18, 'embedded')
    reader = _embedded_reader(layout.packets)
    with pytest.raises(KeyError):
        reader._embedded(key)
    assert reader.source.reads == reads
    assert all(slot < 2 + layout.pages for slot in reader.source.reads)


@pytest.mark.parametrize('mutation', ['truncated', 'wrong-kind', 'wrong-level',
                                      'wrong-snapshot', 'digest'])
def test_v2_embedded_rejects_malformed_child_pages(mutation):
    layout = build_snapshot(_records(), 18, 'embedded')
    packets = dict(layout.packets)
    child_slot = 5
    child = packets[child_slot]
    if mutation == 'truncated':
        packets = _with_child_payload(layout, child_slot, b'\x00')
    elif mutation == 'wrong-kind':
        packets[child_slot] = Packet(2, child.snapshot, child.payload)
    elif mutation == 'wrong-level':
        payload = bytes((1,)) + child.payload[1:]
        packets = _with_child_payload(layout, child_slot, payload)
        packets[child_slot] = Packet(2, child.snapshot, payload)
    elif mutation == 'wrong-snapshot':
        packets[child_slot] = Packet(child.kind, bytes(16), child.payload)
    else:
        packets[child_slot] = Packet(
            child.kind, child.snapshot, child.payload[:-1] + bytes((child.payload[-1] ^ 1,)))
    reader = _embedded_reader(packets)
    with pytest.raises(IntegrityError):
        reader._embedded('k09')


@pytest.mark.parametrize('bad_slot', [1, 2, 2 + 4])
def test_v2_embedded_rejects_nonforward_or_out_of_region_child_slots(bad_slot):
    layout = build_snapshot(_records(), 18, 'embedded')
    payload = bytearray(layout.packets[2].payload)
    offset = _child_slot_offset(payload, 2)
    struct.pack_into('>H', payload, offset, bad_slot)
    reader = _embedded_reader(_with_root_payload(layout, bytes(payload)))
    with pytest.raises(IntegrityError):
        reader._embedded('k09')


def test_v2_embedded_rejects_child_separator_mismatch():
    layout = build_snapshot(_records(), 18, 'embedded')
    payload = bytearray(layout.packets[2].payload)
    key_size = payload[2]
    payload[3:3 + key_size] = b'k02'
    reader = _embedded_reader(_with_root_payload(layout, bytes(payload)))
    with pytest.raises(IntegrityError):
        reader._embedded('k00')


def test_v2_embedded_rejects_child_first_key_before_previous_separator():
    layout = build_snapshot(_records(), 18, 'embedded')
    child = layout.packets[5]
    payload = bytearray(child.payload)
    payload[3:6] = b'k06'
    reader = _embedded_reader(_with_child_payload(layout, 5, bytes(payload)))
    with pytest.raises(IntegrityError):
        reader._embedded('k09')


def test_v2_embedded_rejects_unknown_bootstrap_version_immediately():
    layout = build_snapshot(_records(), 18, 'embedded')
    packets = dict(layout.packets)
    bootstrap = BOOTSTRAP2.pack(77, 1, 18, layout.pages, layout.height,
                                layout.directory.root_digest)
    packets[0] = Packet(1, layout.directory.snapshot, bootstrap)
    reader = _embedded_reader(packets)
    with pytest.raises(UnsupportedVersion):
        reader._embedded('k09')
    assert reader.source.reads == [0]


@pytest.mark.parametrize(
    ('count', 'key_width', 'value_size', 'height', 'pages', 'missing_key'),
    [
        (340, 32, 167, 6, 257, '0' * 29 + '1:'),
        (464, 4, 0, 4, 134, '01:'),
    ],
    ids=['32-byte-keys', '4-byte-keys'],
)
def test_v2_large_capacity_trees_traverse_with_fake_source(
        count, key_width, value_size, height, pages, missing_key):
    value = b'x' * value_size

    def records(record_count):
        return {f'{index:0{key_width}d}': value for index in range(record_count)}

    snapshot = records(count)
    layout = build_snapshot(snapshot, 600, 'hybrid')
    assert (layout.height, layout.pages) == (height, pages)
    with pytest.raises(CapacityExceeded):
        build_snapshot(records(count + 1), 600, 'hybrid')

    keys = sorted(snapshot)
    for key in (keys[0], keys[-1], keys[count // 2]):
        reader = _embedded_reader(layout.packets, slots=600)
        entry, snapshot_id, digest = reader._embedded(key)
        assert reader._record(entry, snapshot_id, digest) == value
        reads = reader.source.reads
        assert reads[:2] == [0, 2]
        assert len(reads) == height + 2
        assert reads[-1] == entry.start
        assert reader.source.packets[reads[-1]].kind == 4
        page_reads = reads[2:-1]
        assert len(page_reads) == height - 1
        assert [reader.source.packets[slot].payload[0] for slot in page_reads] == \
            list(range(height - 2, -1, -1))
        assert all(2 < slot < 2 + pages for slot in page_reads)

    assert f'{199:0{key_width}d}' < missing_key < f'{200:0{key_width}d}'
    reader = _embedded_reader(layout.packets, slots=600)
    with pytest.raises(KeyError):
        reader._embedded(missing_key)
    reads = reader.source.reads
    assert reads[:2] == [0, 2]
    assert len(reads) == height + 1
    assert [reader.source.packets[slot].payload[0] for slot in reads[2:]] == \
        list(range(height - 2, -1, -1))
    assert all(slot < 2 + pages for slot in reads)
    assert all(reader.source.packets[slot].kind in (1, 2, 3) for slot in reads)


@pytest.mark.parametrize('version', [1, 2])
def test_video_store_entries_walks_all_embedded_pages(version):
    records = _records(6)
    layout = build_snapshot(records, 18, 'embedded', version=version)
    reader = _embedded_reader(layout.packets)
    reader.expected = (layout.directory.snapshot, layout.directory.root_digest)
    assert reader.entries() == sorted(records)


def test_video_store_expected_identity_rejects_embedded_snapshot(snapshot):
    folder, mode = snapshot
    reader = VideoStore(folder / 'video.m3u8', mode=mode, expected=(bytes(16), bytes(32)))
    with pytest.raises(IntegrityError):
        reader.get('a')


def test_encode_internal_helper_returns_layout_and_public_encode_contract(
        cover, tmp_path, monkeypatch):
    from streaming_db import store

    def fake_encode_media(source, folder, packets, fps, slots, profile, origin=None):
        (folder / 'video.m3u8').write_text('#EXTM3U\\n')

    monkeypatch.setattr(store, 'encode_media', fake_encode_media)
    output = tmp_path / 'snapshot'
    manifest, layout = store._encode(cover, {'a': b'alpha'}, output, mode='embedded')
    assert manifest == output / 'video.m3u8'
    assert layout.directory.entries == build_snapshot(
        {'a': b'alpha'}, 18, 'embedded').directory.entries
    assert (output / 'video.m3u8').read_text() == '#EXTM3U\\n'


def test_encode_removes_partial_output_on_copy_failure(cover, tmp_path, monkeypatch):
    from streaming_db import store

    output = tmp_path / 'snapshot'

    def fake_encode_media(source, folder, packets, fps, slots, profile, origin=None):
        (folder / 'media.ts').write_bytes(b'media')
        (folder / 'video.m3u8').write_bytes(b'#EXTM3U')

    monkeypatch.setattr(store, 'encode_media', fake_encode_media)
    original_replace = store.os.replace

    def fail_manifest(source, target):
        if target == output / 'video.m3u8':
            raise OSError('injected copy failure')
        return original_replace(source, target)

    monkeypatch.setattr(store.os, 'replace', fail_manifest)
    with pytest.raises(OSError, match='copy failure'):
        store._encode(cover, {'a': b'alpha'}, output, mode='embedded')
    assert not output.exists()
