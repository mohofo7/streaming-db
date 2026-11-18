"""Binary schemas for dataclasses stored in immutable datasets."""

import inspect
import struct
from dataclasses import dataclass, field, fields, is_dataclass
from typing import Generic, TypeVar, get_type_hints

from .index import MAX_KEY, MAX_VALUE, CapacityExceeded
from .model_errors import CorruptMedia, InvalidModel, SchemaVersionMismatch

Model = TypeVar('Model')
_MAGIC = b'SDBM'
_VERSION = struct.Struct('>I')
_HEADER_SIZE = len(_MAGIC) + _VERSION.size
_LENGTH = struct.Struct('>H')
_FIELD_TYPES = (str, bytes, int, bool)


def _size_limit(max_size: int, profile_limit: int) -> int:
    if type(max_size) is not int or max_size < 0:
        raise ValueError('max_size must be a nonnegative integer')
    return min(max_size, profile_limit)


@dataclass(frozen=True)
class ModelSchema(Generic[Model]):
    """Describe one dataclass and its primary key within a dataset.

    Records start with SDBM and a 32-bit unsigned version, then fields in
    dataclass order. Booleans occupy one byte. Other fields have a 16-bit byte
    length followed by UTF-8, raw bytes, or a minimal signed integer. All
    integers in the format are big-endian. Change the version when changing
    the layout.
    The dataclass constructor must accept and preserve each stored field.
    """

    model_type: type[Model]
    primary_key: str
    version: int = 1
    _fields: tuple[tuple[str, type], ...] = field(init=False, repr=False, compare=False)
    _key_type: type = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.model_type, type) or not is_dataclass(self.model_type):
            raise InvalidModel('Model type must be a dataclass class')
        if type(self.version) is not int or not 1 <= self.version <= 0xFFFFFFFF:
            raise InvalidModel('Schema version must be a positive 32-bit integer')
        try:
            hints = get_type_hints(self.model_type, include_extras=True)
            constructor = inspect.signature(self.model_type)
        except (NameError, TypeError, ValueError) as exc:
            raise InvalidModel('Cannot resolve dataclass fields or constructor') from exc

        layout = {}
        for model_field in fields(self.model_type):
            name = model_field.name
            value_type = hints.get(name)
            if not any(value_type is supported for supported in _FIELD_TYPES):
                raise InvalidModel(f'Unsupported type for field {name!r}')
            if not model_field.init:
                raise InvalidModel(f'Field {name!r} must be accepted by the constructor')
            layout[name] = value_type

        if type(self.primary_key) is not str or layout.get(self.primary_key) not in (str, int):
            raise InvalidModel('Primary key must name a str or int field')
        try:
            constructor.bind(**dict.fromkeys(layout))
        except TypeError as exc:
            raise InvalidModel('Model constructor must accept stored fields as keywords') from exc
        object.__setattr__(self, '_fields', tuple(layout.items()))
        object.__setattr__(self, '_key_type', layout[self.primary_key])

    def key(self, primary_key: str | int, *, max_size: int = MAX_KEY) -> str:
        """Map a primary key to an index key within the UTF-8 byte budget."""
        limit = _size_limit(max_size, MAX_KEY)
        if type(primary_key) is not self._key_type:
            raise InvalidModel(f'Primary key must be exactly {self._key_type.__name__}')
        if self._key_type is int:
            # Each decimal digit represents fewer than four bits.
            if primary_key.bit_length() > limit * 4:
                raise CapacityExceeded('Primary key exceeds the index byte limit')
            primary_key = str(primary_key)
        if not 1 <= len(primary_key) <= limit:
            raise CapacityExceeded('Primary key must be nonempty and fit in the index')
        try:
            raw_key = primary_key.encode('utf-8')
        except UnicodeEncodeError as exc:
            raise InvalidModel('Primary key must be valid UTF-8') from exc
        if len(raw_key) > limit:
            raise CapacityExceeded('Primary key exceeds the index byte limit')
        return primary_key

    def encode(self, record: Model, *, max_size: int = MAX_VALUE) -> bytes:
        """Encode an exact instance of the declared model within the payload budget."""
        if type(record) is not self.model_type:
            raise InvalidModel(f'Record must be exactly {self.model_type.__name__}')
        limit = _size_limit(max_size, MAX_VALUE)
        if limit < _HEADER_SIZE:
            raise CapacityExceeded('Record exceeds the payload byte limit')
        output = bytearray(_MAGIC)
        output.extend(_VERSION.pack(self.version))
        for name, value_type in self._fields:
            try:
                value = getattr(record, name)
            except AttributeError as exc:
                raise InvalidModel(f'Missing field {name!r}') from exc
            if type(value) is not value_type:
                raise InvalidModel(f'Field {name!r} must be exactly {value_type.__name__}')
            if name == self.primary_key:
                self.key(value)
            remaining = limit - len(output)
            if value_type is bool:
                if remaining < 1:
                    raise CapacityExceeded('Record exceeds the payload byte limit')
                output.append(value)
                continue
            remaining -= _LENGTH.size
            raw = _field_bytes(value, remaining, name)
            output.extend(_LENGTH.pack(len(raw)))
            output.extend(raw)
        return bytes(output)

    def decode(self, data: bytes) -> Model:
        """Decode a complete payload for this schema version."""
        if type(data) is not bytes or not _HEADER_SIZE <= len(data) <= MAX_VALUE:
            raise CorruptMedia('Invalid model payload size or type')
        if not data.startswith(_MAGIC):
            raise CorruptMedia('Invalid model payload signature')
        version, = _VERSION.unpack_from(data, len(_MAGIC))
        if version != self.version:
            raise SchemaVersionMismatch(f'Expected schema version {self.version}, found {version}')

        offset = _HEADER_SIZE
        values = {}
        for name, value_type in self._fields:
            if value_type is bool:
                if offset >= len(data) or data[offset] not in (0, 1):
                    raise CorruptMedia(f'Invalid boolean for field {name!r}')
                values[name] = bool(data[offset])
                offset += 1
                continue
            if offset + _LENGTH.size > len(data):
                raise CorruptMedia(f'Missing length for field {name!r}')
            size, = _LENGTH.unpack_from(data, offset)
            offset += _LENGTH.size
            end = offset + size
            if end > len(data):
                raise CorruptMedia(f'Truncated field {name!r}')
            values[name] = _field_value(data[offset:end], value_type, name)
            offset = end

        if offset != len(data):
            raise CorruptMedia('Unexpected trailing bytes in model payload')
        try:
            self.key(values[self.primary_key])
        except (InvalidModel, CapacityExceeded) as exc:
            raise CorruptMedia('Stored primary key violates the default index profile') from exc
        try:
            record = self.model_type(**values)
        except (TypeError, ValueError) as exc:
            raise CorruptMedia('Model constructor rejected the decoded fields') from exc
        for name, value in values.items():
            actual = getattr(record, name, None)
            if type(actual) is not type(value) or actual != value:
                raise CorruptMedia(f'Model constructor changed decoded field {name!r}')
        return record


def _signed_size(value: int) -> int:
    magnitude = value if value >= 0 else ~value
    return (magnitude.bit_length() + 8) // 8


def _field_bytes(value: str | bytes | int, remaining: int, name: str) -> bytes:
    if type(value) is int:
        if value.bit_length() > remaining * 8:
            raise CapacityExceeded('Record exceeds the payload byte limit')
        size = _signed_size(value)
        if size > remaining:
            raise CapacityExceeded('Record exceeds the payload byte limit')
        return value.to_bytes(size, 'big', signed=True)

    if len(value) > remaining:
        raise CapacityExceeded('Record exceeds the payload byte limit')
    if type(value) is str:
        try:
            value = value.encode('utf-8')
        except UnicodeEncodeError as exc:
            raise InvalidModel(f'Field {name!r} must be valid UTF-8') from exc
        if len(value) > remaining:
            raise CapacityExceeded('Record exceeds the payload byte limit')
    return value


def _field_value(raw: bytes, value_type: type, name: str) -> str | bytes | int:
    if value_type is str:
        try:
            return raw.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise CorruptMedia(f'Invalid UTF-8 for field {name!r}') from exc
    if value_type is int:
        value = int.from_bytes(raw, 'big', signed=True)
        if len(raw) != _signed_size(value):
            raise CorruptMedia(f'Invalid signed integer for field {name!r}')
        return value
    return raw
