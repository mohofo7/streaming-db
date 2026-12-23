from __future__ import annotations

from dataclasses import InitVar, dataclass, field
from typing import Annotated

import pytest

from streaming_db.index import MAX_KEY, MAX_VALUE, CapacityExceeded
from streaming_db.model_errors import CorruptMedia, InvalidModel, SchemaVersionMismatch
from streaming_db.schema import ModelSchema


@dataclass(frozen=True, slots=True)
class FrozenRecord:
    id: str
    number: int
    active: bool
    content: bytes


@dataclass
class MutableRecord:
    id: int


def test_round_trip_is_deterministic_in_declared_field_order():
    schema = ModelSchema(FrozenRecord, 'id', version=2)
    record = FrozenRecord('é', -129, True, b'\x00\xff')
    expected = b'SDBM' + bytes.fromhex('00000002 0002 c3a9 0002 ff7f 01 0002 00ff')

    assert schema.encode(record) == expected
    assert schema.decode(expected) == record
    empty_content = FrozenRecord('a', 0, False, b'')
    assert schema.decode(schema.encode(empty_content)) == empty_content


@pytest.mark.parametrize('value', [0, -1, 127, 128, -128, -129, 2**100, -(2**100)])
def test_signed_integer_round_trip(value):
    schema = ModelSchema(MutableRecord, 'id')
    record = MutableRecord(value)
    assert schema.decode(schema.encode(record)) == record


def test_key_mapping_is_type_specific_and_uses_utf8_byte_limits():
    strings = ModelSchema(FrozenRecord, 'id')
    numbers = ModelSchema(MutableRecord, 'id')
    assert strings.key('é' * (MAX_KEY // 2)) == 'é' * (MAX_KEY // 2)
    assert numbers.key(0) == '0'
    assert numbers.key(-10, max_size=3) == '-10'
    assert numbers.key(10) == '10'

    for invalid in ('', 'é' * (MAX_KEY // 2 + 1), 'x' * (MAX_KEY + 1)):
        with pytest.raises(CapacityExceeded):
            strings.key(invalid, max_size=100)
    with pytest.raises(CapacityExceeded):
        strings.key('é', max_size=1)
    with pytest.raises(CapacityExceeded):
        numbers.key(-10, max_size=2)
    with pytest.raises(CapacityExceeded):
        numbers.key(10**5000)
    with pytest.raises(InvalidModel):
        numbers.key(True)
    with pytest.raises(InvalidModel):
        strings.key(1)
    with pytest.raises(InvalidModel):
        strings.key('\ud800')


def test_payload_limit_includes_header_lengths_and_multibyte_text():
    schema = ModelSchema(FrozenRecord, 'id')
    empty_content = FrozenRecord('é', 0, False, b'')
    overhead = len(schema.encode(empty_content))
    assert overhead == 18
    with pytest.raises(CapacityExceeded):
        schema.encode(empty_content, max_size=overhead - 1)
    with pytest.raises(CapacityExceeded):
        schema.encode(empty_content, max_size=7)

    at_limit = FrozenRecord('é', 0, False, b'x' * (MAX_VALUE - overhead - 4))  # a long length
    payload = schema.encode(at_limit)
    assert len(payload) == MAX_VALUE
    assert schema.decode(payload) == at_limit
    with pytest.raises(CapacityExceeded):
        schema.encode(FrozenRecord('é', 0, False, at_limit.content + b'x'), max_size=MAX_VALUE + 1)
    with pytest.raises(CapacityExceeded):
        schema.encode(FrozenRecord('é', -(1 << (MAX_VALUE * 8)), False, b''))


def test_schema_enforces_default_index_limits_on_encoded_and_decoded_keys():
    schema = ModelSchema(FrozenRecord, 'id')
    header = b'SDBM\x00\x00\x00\x01'
    suffix = bytes.fromhex('0001 00 00 0000')  # integer, boolean, and bytes fields
    for key in ('', 'é' * (MAX_KEY // 2 + 1)):
        with pytest.raises(CapacityExceeded):
            schema.encode(FrozenRecord(key, 0, False, b''))
        raw = key.encode('utf-8')
        payload = header + len(raw).to_bytes(2, 'big') + raw + suffix
        with pytest.raises(CorruptMedia):
            schema.decode(payload)

    numbers = ModelSchema(MutableRecord, 'id')
    with pytest.raises(CapacityExceeded):
        numbers.encode(MutableRecord(10**MAX_KEY))


def test_rejects_unsupported_definitions():
    @dataclass
    class UnsupportedType:
        id: int
        value: int | str

    @dataclass
    class SetField:
        id: int
        value: set[int]

    @dataclass
    class AnnotatedField:
        id: Annotated[int, 'metadata']

    @dataclass
    class NonInitField:
        id: int
        value: int = field(init=False, default=0)

    @dataclass
    class NeedsInitVar:
        id: int
        value: InitVar[int]

    invalid_models = (
        int, MutableRecord(1), UnsupportedType, SetField, AnnotatedField, NonInitField, NeedsInitVar,
    )
    for model in invalid_models:
        with pytest.raises(InvalidModel):
            ModelSchema(model, 'id')
    for field_name in ('missing', 'active', 'content', None):
        with pytest.raises(InvalidModel):
            ModelSchema(FrozenRecord, field_name)
    for version in (0, -1, 2**32, True, '1'):
        with pytest.raises(InvalidModel):
            ModelSchema(MutableRecord, 'id', version=version)


def test_rejects_invalid_records_before_serializing():
    class DerivedInt(int):
        pass

    class DerivedRecord(FrozenRecord):
        pass

    schema = ModelSchema(FrozenRecord, 'id')
    for record in (
        MutableRecord(1),
        DerivedRecord('ok', 1, True, b''),
        FrozenRecord('ok', True, True, b''),
        FrozenRecord('ok', DerivedInt(1), True, b''),
        FrozenRecord('ok', 1, 1, b''),
        FrozenRecord('ok', 1, True, bytearray()),
        FrozenRecord('\ud800', 1, True, b''),
    ):
        with pytest.raises(InvalidModel):
            schema.encode(record)


def test_rejects_truncation_bad_fields_and_trailing_bytes():
    schema = ModelSchema(FrozenRecord, 'id')
    payload = schema.encode(FrozenRecord('a', 0, False, b''))
    for end in range(len(payload)):
        with pytest.raises(CorruptMedia):
            schema.decode(payload[:end])

    for malformed in (
        payload + b'\x00',
        payload[:10] + b'\xff' + payload[11:],  # malformed UTF-8
        payload[:11] + b'\x00\x00' + payload[14:],  # zero-length integer
        payload[:11] + b'\x00\x02\x00' + payload[13:],  # redundant positive sign byte
        payload[:11] + b'\x00\x02\xff\xff' + payload[14:],  # redundant negative sign byte
        payload[:14] + b'\x02' + payload[15:],  # invalid boolean
        payload[:15] + b'\xff\xff',  # declared length exceeds payload
        bytearray(payload),
        b'\x00' * (MAX_VALUE + 1),
    ):
        with pytest.raises(CorruptMedia):
            schema.decode(malformed)


def test_schema_version_is_checked_before_fields():
    writer = ModelSchema(FrozenRecord, 'id', version=2)
    reader = ModelSchema(FrozenRecord, 'id')
    payload = writer.encode(FrozenRecord('a', 0, False, b''))
    for raw in (payload, payload[:8]):
        with pytest.raises(SchemaVersionMismatch):
            reader.decode(raw)
    for raw in (b'legacy payload', b'BAD!' + payload[4:], payload[4:]):
        with pytest.raises(CorruptMedia):
            reader.decode(raw)


def test_decode_validates_fields_after_dataclass_construction():
    @dataclass(frozen=True)
    class NormalizedRecord:
        id: int

        def __post_init__(self):
            if self.id == 0:
                raise ValueError('id must be nonzero')
            object.__setattr__(self, 'id', abs(self.id))

    schema = ModelSchema(NormalizedRecord, 'id')
    raw = ModelSchema(MutableRecord, 'id')
    assert schema.decode(schema.encode(NormalizedRecord(-1))) == NormalizedRecord(1)
    for value in (0, -1):
        with pytest.raises(CorruptMedia):
            schema.decode(raw.encode(MutableRecord(value)))
