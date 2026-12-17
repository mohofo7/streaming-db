import dataclasses
import json
import math

import pytest

from streaming_db.index import (
    BOOTSTRAP2, CHUNK_SIZE, MAX_HEIGHT, MAX_RECORDS_V2, MAX_SIDECAR, MAX_SIDECAR_V2, MAX_SLOTS,
    CapacityExceeded, Directory, build_snapshot, decode_leaf, decode_root, encode_leaf,
    encode_root,
)
from streaming_db.packet import MAX_PAYLOAD, IntegrityError, UnsupportedVersion


def test_directory_is_paged_and_values_are_not_in_sidecar():
    records = {'z': b'private-z' * 40, 'a': b'private-a', 'm': b''}
    layout = build_snapshot(records, 20, 'hybrid', version=1)
    directory = Directory.from_bytes(layout.directory.to_bytes())
    assert [e.key for e in directory.entries] == ['a', 'm', 'z']
    assert b'private' not in directory.to_bytes()
    assert directory.entries[-1].start + directory.entries[-1].count == 20
    assert len(layout.packets) < 20
    root = decode_root(encode_root(directory.entries))
    assert len(root) == 2
    assert decode_leaf(encode_leaf(directory.entries[:2])) == directory.entries[:2]


def test_v1_sidecar_size_limit_remains_unchanged():
    raw = build_snapshot({'a': b'x'}, 10, 'external', version=1).directory.to_bytes()
    raw += b' ' * (MAX_SIDECAR + 1 - len(raw))
    with pytest.raises(IntegrityError):
        Directory.from_bytes(raw)


@pytest.mark.parametrize('mode', ['external', 'embedded', 'hybrid'])
def test_layout_contains_only_requested_index(mode):
    layout = build_snapshot({'a': b'x'}, 10, mode, version=1)
    kinds = [p.kind for p in layout.packets.values()]
    assert (1 in kinds) == (mode != 'external')
    assert (2 in kinds) == (mode != 'external')
    assert 4 in kinds


@pytest.mark.parametrize('records,slots', [
    ({}, 20), ({'a' * 33: b'x'}, 20), ({'a': b'x' * 4097}, 40),
    ({str(i): b'x' for i in range(7)}, 20), ({'a': b'x' * 1000}, 5),
])
def test_capacity_failures_are_explicit(records, slots):
    with pytest.raises((ValueError, CapacityExceeded)):
        build_snapshot(records, slots, 'hybrid', version=1)


def test_sidecar_detects_tampering_and_strictly_validates_ranges():
    layout = build_snapshot({'a': b'hello'}, 10, 'hybrid', version=1)
    # A forged start must not be trusted, even with a plausible snapshot UUID.
    entry = dataclasses.replace(layout.directory.entries[0], start=999)
    bad = dataclasses.replace(layout.directory, entries=[entry]).to_bytes()
    with pytest.raises(IntegrityError):
        Directory.from_bytes(bad)
    entry = dataclasses.replace(layout.directory.entries[0], digest=bytes(32))
    bad = dataclasses.replace(layout.directory, entries=[entry]).to_bytes()
    with pytest.raises(IntegrityError):
        Directory.from_bytes(bad)


@pytest.mark.parametrize('raw', [b'{}', b'[]', b'null', b'x' * 40000])
def test_malformed_sidecar_is_rejected(raw):
    with pytest.raises(IntegrityError):
        Directory.from_bytes(raw)


def test_sidecar_rejects_boolean_version():
    obj = json.loads(build_snapshot({'a': b'x'}, 10, 'hybrid', version=1)
                     .directory.to_bytes())
    obj['version'] = True
    with pytest.raises(IntegrityError):
        Directory.from_bytes(json.dumps(obj).encode())


def test_v1_layout_and_sidecar_remain_legacy():
    layout = build_snapshot({'a': b'x', 'm': b'y', 'z': b'z'}, 18, 'hybrid', version=1)
    assert layout.packets[0].payload[:1] == b'\x01'
    assert layout.packets[2].kind == 2
    assert layout.packets[3].kind == 3
    assert json.loads(layout.directory.to_bytes())['version'] == 1
    restored = Directory.from_bytes(layout.directory.to_bytes())
    assert restored == layout.directory
    assert layout.directory.entries[0].start == 5


def test_v2_round_trips_binary_empty_and_32_byte_utf8_key():
    key = 'é' * 16
    records = {key: b'\x00\xffbinary', 'empty': b'', 'one': b'x'}
    layout = build_snapshot(records, 40, 'hybrid')
    raw = layout.directory.to_bytes()
    obj = json.loads(raw)
    assert obj['version'] == 2
    assert obj['profile'] == 'dct-v1'
    assert len(raw) <= MAX_SIDECAR_V2 and MAX_SIDECAR_V2 > MAX_SIDECAR
    restored = Directory.from_bytes(raw)
    assert restored.entries == layout.directory.entries
    assert restored.root_digest == layout.directory.root_digest
    assert layout.pages == 1
    assert layout.height == 1
    assert layout.packets[2].kind == 3
    assert layout.packets[2].payload[:2] == b'\x00\x03'
    assert [entry.length for entry in restored.entries] == [0, 1, 8]
    assert len(key.encode()) == 32


@pytest.mark.parametrize('mode', ['external', 'embedded', 'hybrid'])
def test_v2_uses_canonical_slots_and_digest_in_every_mode(mode):
    layout = build_snapshot({'a': b'x', 'm': b'y', 'z': b'z'}, 18, mode)
    assert layout.height == 1
    assert layout.pages == 1
    assert all(entry.start >= 3 for entry in layout.directory.entries)
    assert layout.directory.entries[0].start == 3
    assert (0 in layout.packets) == (mode != 'external')
    assert (2 in layout.packets) == (mode != 'external')


def test_v2_root_digest_and_record_starts_match_across_modes():
    layouts = [build_snapshot({'a': b'x', 'm': b'y', 'z': b'z'}, 18, mode)
               for mode in ('external', 'embedded', 'hybrid')]
    assert len({layout.directory.root_digest for layout in layouts}) == 1
    assert all(layout.directory.entries == layouts[0].directory.entries
               for layout in layouts[1:])
    assert BOOTSTRAP2.unpack(layouts[1].packets[0].payload) == (
        2, 1, 18, layouts[1].pages, layouts[1].height, layouts[1].directory.root_digest)


@pytest.mark.parametrize(('count', 'pages', 'height'), [
    (1, 1, 1), (2, 1, 1), (3, 3, 2), (4, 3, 2), (5, 4, 2), (6, 4, 2), (7, 7, 3),
])
def test_v2_leaf_split_boundaries(count, pages, height):
    records = {f'{index:032d}': bytes([index]) for index in range(count)}
    layout = build_snapshot(records, 100, 'embedded')
    assert layout.pages == pages
    assert layout.height == height


def test_v2_internal_page_exact_fill_boundary():
    records = {f'{index:05d}': b'x' for index in range(33)}
    layout = build_snapshot(records, 100, 'embedded')
    assert layout.height == 3
    assert layout.pages == 12
    assert len(layout.packets[3].payload) == 194


def test_v2_leaf_exact_fill_splits_before_next_entry():
    records = {'a' * 32: b'x', 'b' * 32: b'x', 'c' * 15: b'x', 'd': b'x'}
    layout = build_snapshot(records, 20, 'embedded')
    assert layout.height == 2
    assert layout.pages == 3
    assert len(layout.packets[3].payload) == MAX_PAYLOAD


def test_v2_large_values_use_at_most_25_chunks_and_preflight_capacity():
    records = {'a': b'x' * 4096}
    layout = build_snapshot(records, 30, 'embedded')
    assert layout.directory.entries[0].count == 25
    assert layout.directory.entries[0].start + 25 <= 30
    with pytest.raises(CapacityExceeded):
        build_snapshot({f'{i:03d}': b'x' for i in range(601)}, MAX_SLOTS, 'external')


def test_v2_max_height_cannot_be_exceeded_within_record_bound():
    leaves = math.ceil(MAX_RECORDS_V2 / 2)
    height = 1
    while leaves > 1:
        leaves = math.ceil(leaves / 3)
        height += 1
    assert height == 7
    assert height <= MAX_HEIGHT == 8


def test_v2_rejects_unknown_sidecar_version():
    obj = json.loads(build_snapshot({'a': b'x'}, 10, 'external').directory.to_bytes())
    obj['version'] = 77
    with pytest.raises(UnsupportedVersion):
        Directory.from_bytes(json.dumps(obj).encode())


def test_v2_sidecar_uses_larger_per_version_limit():
    records = {f'k{index:03}': b'x' for index in range(400)}
    raw = build_snapshot(records, 600, 'external').directory.to_bytes()
    assert MAX_SIDECAR < len(raw) <= MAX_SIDECAR_V2
    assert len(Directory.from_bytes(raw).entries) == 400


def test_v2_sidecar_rejects_bad_root_digest_and_noncanonical_start():
    layout = build_snapshot({'a': b'x'}, 10, 'external')
    bad_digest = dataclasses.replace(layout.directory, root_digest=bytes(32))
    with pytest.raises(IntegrityError):
        Directory.from_bytes(bad_digest.to_bytes())
    entry = dataclasses.replace(layout.directory.entries[0], start=0)
    bad_start = dataclasses.replace(layout.directory, entries=[entry])
    with pytest.raises(IntegrityError):
        Directory.from_bytes(bad_start.to_bytes())


def test_v2_rejects_over_capacity_record_count():
    with pytest.raises(CapacityExceeded):
        build_snapshot({f'{i:03d}': b'x' for i in range(20)}, 20, 'external')
    assert CHUNK_SIZE == 167
