import dataclasses
import json

import pytest

from streaming_db.index import (
    CapacityExceeded, Directory, build_snapshot, decode_leaf, decode_root, encode_leaf,
    encode_root,
)
from streaming_db.packet import IntegrityError


def test_directory_is_paged_and_values_are_not_in_sidecar():
    records = {'z': b'private-z' * 40, 'a': b'private-a', 'm': b''}
    layout = build_snapshot(records, 20, 'hybrid')
    directory = Directory.from_bytes(layout.directory.to_bytes())
    assert [e.key for e in directory.entries] == ['a', 'm', 'z']
    assert b'private' not in directory.to_bytes()
    assert directory.entries[-1].start + directory.entries[-1].count == 20
    assert len(layout.packets) < 20
    root = decode_root(encode_root(directory.entries))
    assert len(root) == 2
    assert decode_leaf(encode_leaf(directory.entries[:2])) == directory.entries[:2]


@pytest.mark.parametrize('mode', ['external', 'embedded', 'hybrid'])
def test_layout_contains_only_requested_index(mode):
    layout = build_snapshot({'a': b'x'}, 10, mode)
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
        build_snapshot(records, slots, 'hybrid')


def test_sidecar_detects_tampering_and_strictly_validates_ranges():
    layout = build_snapshot({'a': b'hello'}, 10, 'hybrid')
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
    obj = json.loads(build_snapshot({'a': b'x'}, 10, 'hybrid').directory.to_bytes())
    obj['version'] = True
    with pytest.raises(IntegrityError):
        Directory.from_bytes(json.dumps(obj).encode())
