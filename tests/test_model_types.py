"""Field types, namespaces, sessions, and JSON for the Phase 6 model API."""

import math
import struct
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest

from streaming_db.index import CapacityExceeded
from streaming_db.model import (
    CorruptMedia,
    DuplicatePrimaryKey,
    InvalidModel,
    MissingRecord,
    ModelDatabase,
    ModelSchema,
    SchemaVersionMismatch,
)


@dataclass(frozen=True)
class Point:
    x: float
    label: Optional[str]


@dataclass(frozen=True)
class Rich:
    id: int
    score: float
    seen: datetime
    note: Optional[str]
    names: list[str]
    sizes: list[int]
    blobs: list[bytes]
    points: list[Point]
    origin: Point
    maybe: int | None = None


@dataclass(frozen=True)
class Tag:
    id: str


@dataclass(frozen=True)
class Item:
    id: str
    tags: list[str] = field(default_factory=list)


def _rich(**changes):
    values = dict(
        id=-3, score=-0.0, seen=datetime(1969, 12, 31, 23, 59, 59, 999999),
        note=None, names=['é', ''], sizes=[0, -1, 2**70], blobs=[b'\x00\xff', b''],
        points=[Point(math.inf, None), Point(1.5, 'a')], origin=Point(2.0, ''),
    )
    values.update(changes)
    return Rich(**values)


def test_new_field_types_round_trip_exactly():
    schema = ModelSchema(Rich, 'id')
    for record in (
        _rich(),
        _rich(seen=datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc), note='x', maybe=0),
        _rich(seen=datetime.min, names=[], sizes=[], blobs=[], points=[]),
        _rich(seen=datetime.max.replace(tzinfo=timezone.utc), score=5e-324),
    ):
        decoded = schema.decode(schema.encode(record))
        assert decoded == record
        assert type(decoded.score) is float and type(decoded.origin) is Point
        assert math.copysign(1, decoded.score) == math.copysign(1, record.score)
        assert decoded.seen.tzinfo is record.seen.tzinfo


def test_nan_round_trips_bit_for_bit():
    schema = ModelSchema(Rich, 'id')
    payload = schema.encode(_rich(score=math.nan))
    assert math.isnan(schema.decode(payload).score)
    assert schema.encode(schema.decode(payload)) == payload


def test_layout_bytes_for_new_types():
    @dataclass
    class Small:
        id: str
        when: datetime
        ratio: Optional[float]
        ids: list[int]

    schema = ModelSchema(Small, 'id', version=1, name='s')
    record = Small('k', datetime(1970, 1, 1, 0, 0, 1, tzinfo=timezone.utc), 0.5, [1, -1])
    assert schema.encode(record) == (
        b'SDBN' + bytes.fromhex('00000001 01') + b's' + bytes.fromhex('0001') + b'k'
        + bytes.fromhex('01 00000000000f4240') + b'\x01' + struct.pack('>d', 0.5)
        + bytes.fromhex('0002 0001 01 0001 ff'))


@pytest.mark.parametrize('changes', [
    {'score': 1}, {'score': True}, {'note': b'x'}, {'names': ('a',)}, {'names': ['a', 1]},
    {'sizes': [True]}, {'points': [Item('x')]}, {'origin': None}, {'maybe': 1.0},
    {'seen': datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=1)))},
    {'seen': datetime(2026, 1, 1, fold=1)}, {'seen': '2026-01-01'},
])
def test_wrong_types_are_rejected(changes):
    with pytest.raises(InvalidModel):
        ModelSchema(Rich, 'id').encode(_rich(**changes))


def test_list_and_payload_limits():
    schema = ModelSchema(Item, 'id')
    with pytest.raises(CapacityExceeded):
        schema.encode(Item('a', ['x' * 1000] * 5), max_size=4096)
    assert schema.decode(schema.encode(Item('a', ['x'] * 1000))).tags == ['x'] * 1000


def test_corrupt_new_type_payloads():
    schema = ModelSchema(Rich, 'id')
    payload = schema.encode(_rich(note='n'))
    for end in range(len(payload)):
        with pytest.raises(CorruptMedia):
            schema.decode(payload[:end])
    offset = payload.index(b'\x01\x00\x01n')  # note: present flag, length, value
    with pytest.raises(CorruptMedia):
        schema.decode(payload[:offset] + b'\x02' + payload[offset + 1:])
    with pytest.raises(CorruptMedia):
        schema.decode(payload + b'\x00')


def test_rejects_recursive_and_bad_names():
    @dataclass
    class Node:
        id: int
        child: Optional['Node']

    with pytest.raises(InvalidModel):
        ModelSchema(Node, 'id')
    for name in ('', 'a:b', 'x' * 17, 'é', 1):
        with pytest.raises(InvalidModel):
            ModelSchema(Tag, 'id', name=name)
    with pytest.raises(InvalidModel):
        ModelSchema(Rich, 'score')


def test_namespaced_keys_and_headers_do_not_cross():
    plain = ModelSchema(Tag, 'id')
    tags = ModelSchema(Tag, 'id', name='tag')
    other = ModelSchema(Tag, 'id', name='label')
    assert tags.key('a') == 'tag:a'
    assert tags.primary_key_of('tag:a') == 'a'
    assert tags.primary_key_of('label:a') is None
    assert ModelSchema(Rich, 'id', name='r').primary_key_of('r:007') is None
    assert ModelSchema(Rich, 'id', name='r').primary_key_of('r:-7') == -7
    with pytest.raises(CapacityExceeded):
        tags.key('x' * 29)
    assert tags.key('x' * 28) == 'tag:' + 'x' * 28
    payload = tags.encode(Tag('a'))
    for reader in (plain, other):
        with pytest.raises(CorruptMedia):
            reader.decode(payload)
    with pytest.raises(CorruptMedia):
        tags.decode(plain.encode(Tag('a')))
    with pytest.raises(SchemaVersionMismatch):
        ModelSchema(Tag, 'id', version=2, name='tag').decode(payload)


def test_json_round_trip_and_validation():
    schema = ModelSchema(Rich, 'id')
    record = _rich(seen=datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc), note='n')
    as_json = schema.to_json(record)
    assert as_json['blobs'] == ['AP8=', '']
    assert as_json['seen'] == '2026-12-15T08:00:00+00:00'
    assert schema.from_json(as_json) == record
    assert schema.from_json({**as_json, 'score': 2}).score == 2.0
    for broken in ({**as_json, 'extra': 1}, {**as_json, 'blobs': ['%%']},
                   {**as_json, 'id': True}, {**as_json, 'score': 2**60 + 1},
                   {k: v for k, v in as_json.items() if k != 'note'}, []):
        with pytest.raises(InvalidModel):
            schema.from_json(broken)


class MemoryBackend:
    max_key_size = 32
    max_value_size = 4096

    def __init__(self):
        self.snapshots = [{}]

    def get(self, key, version=None):
        try:
            return self.snapshots[(version or len(self.snapshots)) - 1][key]
        except KeyError:
            raise MissingRecord(key) from None

    def keys(self, version=None):
        return sorted(self.snapshots[(version or len(self.snapshots)) - 1])

    def apply(self, puts, deletes, absent, present):
        current = dict(self.snapshots[-1])
        for key in absent:
            if key in current:
                raise DuplicatePrimaryKey(key)
        for key in present:
            if key not in current:
                raise MissingRecord(key)
        for key in deletes:
            del current[key]
        current.update(puts)
        self.snapshots.append(current)
        return len(self.snapshots)

    def create(self, key, value):
        return self.apply({key: value}, (), (key,), ())

    def update(self, key, value):
        return self.apply({key: value}, (), (), (key,))

    def delete(self, key):
        return self.apply({}, (key,), (), (key,))

    def records(self, version=None, match=None):
        return {key: self.get(key, version) for key in self.keys(version)
                if match is None or match(key)}

    def rewrite(self, change):
        before = self.records()
        after = change(before)
        return self.apply(after, before.keys() - after.keys(), (), ()) if before else None


def test_database_sessions_publish_one_version_and_check_preconditions():
    backend = MemoryBackend()
    tags, items = ModelSchema(Tag, 'id', name='tag'), ModelSchema(Item, 'id', name='item')
    db = ModelDatabase(backend, [tags, items], key=None)
    with db.session() as session:
        session.create(Tag('a'))
        session.create(Item('a', ['x']))
        session.put(Item('b'))
    assert session.version == 2 and len(backend.snapshots) == 2
    assert db.store(Tag).keys() == ['a'] and db.store(Item).keys() == ['a', 'b']
    assert db.store(Item).get('a') == Item('a', ['x'])

    for stage in (lambda s: s.create(Tag('a')), lambda s: s.update(Tag('zz')),
                  lambda s: s.delete(Item, 'zz')):
        with pytest.raises((DuplicatePrimaryKey, MissingRecord)):
            with db.session() as session:
                session.put(Item('c'))
                stage(session)
    assert len(backend.snapshots) == 2

    with pytest.raises(RuntimeError):
        with db.session() as session:
            session.put(Item('c'))
            raise RuntimeError('abort')
    assert len(backend.snapshots) == 2

    session = db.session()
    session.update(Item('a'))
    with pytest.raises(InvalidModel):
        session.delete(Item, 'a')  # one staged change per key
    assert session.commit() == 3
    with pytest.raises(InvalidModel):
        session.put(Item('d'))
    assert db.session().commit() is None
    assert db.store(Item).get('a', version=2) == Item('a', ['x'])
    with pytest.raises(InvalidModel):
        db.store(Rich)
    with pytest.raises(InvalidModel):
        with db.session() as session:
            session.put(Rich(**_rich().__dict__))


def test_database_rejects_colliding_schemas():
    named = ModelSchema(Tag, 'id', name='tag')
    for schemas in ([], [named, ModelSchema(Item, 'id')],
                    [named, ModelSchema(Item, 'id', name='tag')],
                    [named, ModelSchema(Tag, 'id', name='other')], [object()]):
        with pytest.raises(InvalidModel):
            ModelDatabase(MemoryBackend(), schemas, key=None)
    assert ModelDatabase(MemoryBackend(), [ModelSchema(Tag, 'id')], key=None).schemas
