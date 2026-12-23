"""Binary schemas for dataclasses stored in immutable datasets."""

import base64
import inspect
import json
import re
import struct
import types
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Generic, TypeVar, Union, get_args, get_origin, get_type_hints

from .index import MAX_KEY, MAX_VALUE, CapacityExceeded, moment_extras
from .model_errors import CorruptMedia, InvalidModel, SchemaVersionMismatch

Model = TypeVar('Model')
_MAGIC = b'SDBM'
_NAMED_MAGIC = b'SDBN'
_VERSION = struct.Struct('>I')
_HEADER_SIZE = len(_MAGIC) + _VERSION.size
_LENGTH = struct.Struct('>H')
_LONG = struct.Struct('>I')  # follows a length of 0xFFFF, for fields of 65,535 bytes or more
_FLOAT = struct.Struct('>d')
_MICROS = struct.Struct('>q')
_SCALARS = (str, bytes, int, bool)
_INDEXABLE = (str, int, bool, datetime)
MAX_INDEXES = 8  # keeps an index entry with the longest key well under half a page
_NAME = re.compile(r'[A-Za-z0-9_.-]{1,16}\Z')
_EPOCH = datetime(1970, 1, 1)


def _size_limit(max_size: int, profile_limit: int) -> int:
    if type(max_size) is not int or max_size < 0:
        raise ValueError('max_size must be a nonnegative integer')
    return min(max_size, profile_limit)


# A field kind is a tuple: (scalar_type,), (float,), (datetime,), ('optional', kind),
# ('list', kind), or ('record', dataclass, ((name, kind), ...)).

def _record_kind(model_type: type, active: tuple) -> tuple:
    if not isinstance(model_type, type) or not is_dataclass(model_type):
        raise InvalidModel('Model type must be a dataclass class')
    if model_type in active:
        raise InvalidModel(f'Recursive dataclass {model_type.__name__!r} is unsupported')
    try:
        hints = get_type_hints(model_type, include_extras=True)
        constructor = inspect.signature(model_type)
    except (NameError, TypeError, ValueError) as exc:
        raise InvalidModel('Cannot resolve dataclass fields or constructor') from exc
    layout = []
    for model_field in fields(model_type):
        name = model_field.name
        if not model_field.init:
            raise InvalidModel(f'Field {name!r} must be accepted by the constructor')
        layout.append((name, _kind(hints.get(name), name, active + (model_type,))))
    try:
        constructor.bind(**{name: None for name, _ in layout})
    except TypeError as exc:
        raise InvalidModel('Model constructor must accept stored fields as keywords') from exc
    return ('record', model_type, tuple(layout))


def _kind(annotation: Any, name: str, active: tuple) -> tuple:
    if any(annotation is scalar for scalar in _SCALARS + (float, datetime)):
        return (annotation,)
    origin, args = get_origin(annotation), get_args(annotation)
    if origin in (Union, types.UnionType) and len(args) == 2 and type(None) in args:
        inner = args[0] if args[1] is type(None) else args[1]
        return ('optional', _kind(inner, name, active))
    if origin is list and len(args) == 1:
        return ('list', _kind(args[0], name, active))
    if isinstance(annotation, type) and is_dataclass(annotation):
        return _record_kind(annotation, active)
    raise InvalidModel(f'Unsupported type for field {name!r}')


def _type_name(kind: tuple) -> str:
    return kind[0].__name__ if isinstance(kind[0], type) else kind[0]


@dataclass(frozen=True)
class ModelSchema(Generic[Model]):
    """Describe one dataclass, its primary key, and optional key namespace.

    Records start with SDBM and a 32-bit unsigned version, or with SDBN, the version,
    and a length-prefixed name for a named schema, then fields in dataclass order.
    See docs/models.md for each field type's encoding. Change the version when
    changing the layout. The dataclass constructor must accept and preserve each
    stored field. ``moment`` names an int or float field (optionally ``| None``) with the
    second of the video each record belongs to; see docs/moments.md. ``indexes`` names str, int,
    bool or datetime fields (optionally ``| None``) that ``ModelStore.query`` can filter on
    without reading every record.
    """

    model_type: type[Model]
    primary_key: str
    version: int = 1
    name: str | None = None
    moment: str | None = None
    indexes: tuple[str, ...] = ()
    _layout: tuple = field(init=False, repr=False, compare=False)
    _key_type: type = field(init=False, repr=False, compare=False)
    _header: bytes = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.version) is not int or not 1 <= self.version <= 0xFFFFFFFF:
            raise InvalidModel('Schema version must be a positive 32-bit integer')
        if self.name is not None and (type(self.name) is not str or not _NAME.match(self.name)):
            raise InvalidModel('Schema name must be 1..16 characters of A-Z a-z 0-9 _ . -')
        layout = _record_kind(self.model_type, ())[2]
        key_kind = dict(layout).get(self.primary_key) if type(self.primary_key) is str else None
        if key_kind not in ((str,), (int,)):
            raise InvalidModel('Primary key must name a str or int field')
        if self.moment is not None:
            kind = self._field_kind(self.moment, dict(layout))
            if (kind[1] if kind[0] == 'optional' else kind) not in ((int,), (float,)):
                raise InvalidModel('The moment must name an int or float field')
        if isinstance(self.indexes, str):
            raise InvalidModel("indexes takes several field names, such as ('genre',)")
        indexes = tuple(self.indexes)
        if len(indexes) > MAX_INDEXES or len(set(indexes)) != len(indexes):
            raise InvalidModel(f'indexes takes up to {MAX_INDEXES} different fields')
        for name in indexes:
            kind = self._field_kind(name, dict(layout))
            if (kind[1] if kind[0] == 'optional' else kind)[0] not in _INDEXABLE:
                raise InvalidModel(f'Cannot index field {name!r}: '
                                   'only str, int, bool and datetime fields')
        object.__setattr__(self, 'indexes', indexes)
        header = _VERSION.pack(self.version)
        if self.name is None:
            header = _MAGIC + header
        else:
            header = _NAMED_MAGIC + header + bytes([len(self.name)]) + self.name.encode('ascii')
        object.__setattr__(self, '_layout', layout)
        object.__setattr__(self, '_key_type', key_kind[0])
        object.__setattr__(self, '_header', header)

    @property
    def _prefix(self) -> str:
        return '' if self.name is None else self.name + ':'

    def key(self, primary_key: str | int, *, max_size: int = MAX_KEY) -> str:
        """Map a primary key to an index key within the UTF-8 byte budget."""
        limit = _size_limit(max_size, MAX_KEY) - len(self._prefix)
        if type(primary_key) is not self._key_type:
            raise InvalidModel(f'Primary key must be exactly {self._key_type.__name__}')
        if self._key_type is int:
            # Each decimal digit represents fewer than four bits.
            if primary_key.bit_length() > max(limit, 0) * 4:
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
        return self._prefix + primary_key

    def primary_key_of(self, index_key: str) -> str | int | None:
        """Return the primary key an index key holds for this schema, or None if foreign."""
        if not index_key.startswith(self._prefix):
            return None
        value = index_key[len(self._prefix):]
        if self._key_type is int:
            if not re.fullmatch(r'-?[0-9]+', value) or str(int(value)) != value:
                return None
            return int(value)
        return value

    def owns(self, data: bytes) -> bool:
        """Whether a payload carries this schema's namespace, at any schema version."""
        after = len(_MAGIC) + _VERSION.size
        return (data[:len(_MAGIC)] == self._header[:len(_MAGIC)]
                and data[after:len(self._header)] == self._header[after:])

    def moment_of(self, record: Model) -> float | None:
        """The second of the video a record belongs to, or None when it has none."""
        seconds = getattr(record, self.moment)
        try:
            moment_extras(seconds)
        except ValueError as exc:
            raise InvalidModel(f'Field {self.moment!r}: {exc}') from exc
        return seconds

    @property
    def index_signature(self) -> bytes:
        """Identifies this schema, its version and its indexes in field-filter tokens."""
        return self._header + b''.join(b'\0' + name.encode() for name in self.indexes)

    def index_field(self, name: str, value: Any) -> bytes:
        """One value of an indexed field, as field-filter tokens see it."""
        if value is None:
            text = ''
        elif type(value) is datetime:
            text = 't' + value.isoformat()
        elif type(value) is int:
            text = f'i{value:x}'  # hexadecimal, because Python refuses very long decimals
        else:
            text = f'b{value:d}' if type(value) is bool else 's' + value
        return f'{name}\0{text}'.encode()

    def _field_kind(self, name: str, kinds: dict | None = None) -> tuple:
        try:
            return (dict(self._layout) if kinds is None else kinds)[name]
        except (KeyError, TypeError) as exc:
            raise InvalidModel(f'{self.model_type.__name__} has no field {name!r}') from exc

    def check_field(self, name: str, value: Any) -> None:
        """Raise ``InvalidModel`` unless `value` has exactly the field's declared type."""
        _write(self._field_kind(name), value, bytearray(), MAX_VALUE, name)

    def parse_field(self, name: str, text: str) -> Any:
        """Parse command-line text: plain for str, bytes (base64) and datetime, else JSON."""
        kind = self._field_kind(name)
        if kind[0] == 'optional' and text == 'null':
            return None
        inner = kind[1] if kind[0] == 'optional' else kind
        return _from_json(inner, text if inner[0] in (str, bytes, datetime) else json.loads(text),
                          name)

    def encode(self, record: Model, *, max_size: int = MAX_VALUE) -> bytes:
        """Encode an exact instance of the declared model within the payload budget."""
        if type(record) is not self.model_type:
            raise InvalidModel(f'Record must be exactly {self.model_type.__name__}')
        limit = _size_limit(max_size, MAX_VALUE)
        if limit < len(self._header):
            raise CapacityExceeded('Record exceeds the payload byte limit')
        output = bytearray(self._header)
        _write_fields(self._layout, record, output, limit)
        self.key(getattr(record, self.primary_key))
        return bytes(output)

    def decode(self, data: bytes) -> Model:
        """Decode a complete payload for this schema version and name."""
        if type(data) is not bytes or not _HEADER_SIZE <= len(data) <= MAX_VALUE:
            raise CorruptMedia('Invalid model payload size or type')
        if not data.startswith(self._header[:4]):
            raise CorruptMedia('Invalid model payload signature or namespace')
        version, = _VERSION.unpack_from(data, len(_MAGIC))
        if version != self.version:
            raise SchemaVersionMismatch(f'Expected schema version {self.version}, found {version}')
        if not data.startswith(self._header):
            raise CorruptMedia('Model payload belongs to another namespace')
        try:
            values, offset = _read_fields(self._layout, data, len(self._header))
        except (IndexError, struct.error) as exc:
            raise CorruptMedia('Truncated model payload') from exc
        if offset != len(data):
            raise CorruptMedia('Unexpected trailing bytes in model payload')
        try:
            self.key(values[self.primary_key])
        except (InvalidModel, CapacityExceeded) as exc:
            raise CorruptMedia('Stored primary key violates the default index profile') from exc
        record = _construct(self.model_type, values)
        # The constructor must preserve every stored value, so re-encoding is exact.
        try:
            same = self.encode(record) == data
        except (InvalidModel, CapacityExceeded):
            same = False
        if not same:
            raise CorruptMedia('Model constructor changed decoded fields')
        return record

    def to_json(self, record: Model) -> dict:
        """Convert a valid record to JSON-compatible values (bytes as base64, ISO dates)."""
        self.encode(record)
        return _to_json(('record', self.model_type, self._layout), record)

    def from_json(self, value: Any) -> Model:
        """Build a record from ``to_json`` output, rejecting missing or extra fields."""
        record = _from_json(('record', self.model_type, self._layout), value, 'record')
        self.encode(record)
        return record


def _construct(model_type: type, values: dict) -> Any:
    try:
        return model_type(**values)
    except (TypeError, ValueError) as exc:
        raise CorruptMedia('Model constructor rejected the decoded fields') from exc


def _signed_size(value: int) -> int:
    magnitude = value if value >= 0 else ~value
    return (magnitude.bit_length() + 8) // 8


def _too_large() -> CapacityExceeded:
    return CapacityExceeded('Record exceeds the payload byte limit')


def _write_fields(layout: tuple, record: Any, output: bytearray, limit: int) -> None:
    for name, kind in layout:
        try:
            value = getattr(record, name)
        except AttributeError as exc:
            raise InvalidModel(f'Missing field {name!r}') from exc
        _write(kind, value, output, limit, name)


def _write(kind: tuple, value: Any, output: bytearray, limit: int, name: str) -> None:
    head = kind[0]
    if head == 'optional':
        output.append(value is not None)
        if value is not None:
            _write(kind[1], value, output, limit, name)
    elif head == 'list':
        if type(value) is not list:
            raise InvalidModel(f'Field {name!r} must be exactly list')
        if len(value) > 0xFFFF:
            raise _too_large()
        output.extend(_LENGTH.pack(len(value)))
        for item in value:
            _write(kind[1], item, output, limit, name)
    elif head == 'record':
        if type(value) is not kind[1]:
            raise InvalidModel(f'Field {name!r} must be exactly {kind[1].__name__}')
        _write_fields(kind[2], value, output, limit)
    elif type(value) is not head:
        raise InvalidModel(f'Field {name!r} must be exactly {head.__name__}')
    elif head is bool:
        output.append(value)
    elif head is float:
        output.extend(_FLOAT.pack(value))
    elif head is datetime:
        if value.fold or value.tzinfo not in (None, timezone.utc):
            raise InvalidModel(f'Field {name!r} must be naive or UTC with fold 0')
        delta = value.replace(tzinfo=None) - _EPOCH
        micros = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
        output.append(value.tzinfo is not None)
        output.extend(_MICROS.pack(micros))
    else:
        raw = _field_bytes(value, limit - len(output) - _LENGTH.size, name)
        output.extend(_LENGTH.pack(len(raw)) if len(raw) < 0xFFFF
                      else _LENGTH.pack(0xFFFF) + _LONG.pack(len(raw)))
        output.extend(raw)
    if len(output) > limit:
        raise _too_large()


def _field_bytes(value: str | bytes | int, remaining: int, name: str) -> bytes:
    if remaining < 0:
        raise _too_large()
    if type(value) is int:
        if value.bit_length() > remaining * 8 or _signed_size(value) > remaining:
            raise _too_large()
        return value.to_bytes(_signed_size(value), 'big', signed=True)
    if len(value) > remaining:
        raise _too_large()
    if type(value) is str:
        try:
            value = value.encode('utf-8')
        except UnicodeEncodeError as exc:
            raise InvalidModel(f'Field {name!r} must be valid UTF-8') from exc
        if len(value) > remaining:
            raise _too_large()
    return value


def _read_fields(layout: tuple, data: bytes, offset: int) -> tuple[dict, int]:
    values = {}
    for name, kind in layout:
        values[name], offset = _read(kind, data, offset, name)
    return values, offset


def _flag(data: bytes, offset: int, name: str) -> bool:
    if data[offset] not in (0, 1):
        raise CorruptMedia(f'Invalid flag for field {name!r}')
    return bool(data[offset])


def _read(kind: tuple, data: bytes, offset: int, name: str) -> tuple[Any, int]:
    head = kind[0]
    if head == 'optional':
        if not _flag(data, offset, name):
            return None, offset + 1
        return _read(kind[1], data, offset + 1, name)
    if head == 'list':
        count, = _LENGTH.unpack_from(data, offset)
        offset += _LENGTH.size
        items = []
        for _ in range(count):
            item, offset = _read(kind[1], data, offset, name)
            items.append(item)
        return items, offset
    if head == 'record':
        values, offset = _read_fields(kind[2], data, offset)
        return _construct(kind[1], values), offset
    if head is bool:
        return _flag(data, offset, name), offset + 1
    if head is float:
        return _FLOAT.unpack_from(data, offset)[0], offset + _FLOAT.size
    if head is datetime:
        utc = _flag(data, offset, name)
        micros, = _MICROS.unpack_from(data, offset + 1)
        try:
            value = _EPOCH + timedelta(microseconds=micros)
        except OverflowError as exc:
            raise CorruptMedia(f'Invalid datetime for field {name!r}') from exc
        return value.replace(tzinfo=timezone.utc if utc else None), offset + 1 + _MICROS.size
    size, = _LENGTH.unpack_from(data, offset)
    offset += _LENGTH.size
    if size == 0xFFFF:
        size, = _LONG.unpack_from(data, offset)
        offset += _LONG.size
        if size < 0xFFFF:
            raise CorruptMedia(f'Overlong length for field {name!r}')
    end = offset + size
    if end > len(data):
        raise CorruptMedia(f'Truncated field {name!r}')
    raw = data[offset:end]
    if head is str:
        try:
            return raw.decode('utf-8'), end
        except UnicodeDecodeError as exc:
            raise CorruptMedia(f'Invalid UTF-8 for field {name!r}') from exc
    if head is int:
        value = int.from_bytes(raw, 'big', signed=True)
        if len(raw) != _signed_size(value):
            raise CorruptMedia(f'Invalid signed integer for field {name!r}')
        return value, end
    return raw, end


def _to_json(kind: tuple, value: Any) -> Any:
    head = kind[0]
    if value is None:
        return None
    if head == 'optional':
        return _to_json(kind[1], value)
    if head == 'list':
        return [_to_json(kind[1], item) for item in value]
    if head == 'record':
        return {name: _to_json(sub, getattr(value, name)) for name, sub in kind[2]}
    if head is bytes:
        return base64.b64encode(value).decode('ascii')
    if head is datetime:
        return value.isoformat()
    return value


def _from_json(kind: tuple, value: Any, name: str) -> Any:
    head = kind[0]
    if head == 'optional':
        return None if value is None else _from_json(kind[1], value, name)
    if head == 'list':
        if type(value) is not list:
            raise InvalidModel(f'Field {name!r} must be a JSON array')
        return [_from_json(kind[1], item, name) for item in value]
    if head == 'record':
        if type(value) is not dict or set(value) != {sub_name for sub_name, _ in kind[2]}:
            raise InvalidModel(f'Field {name!r} must be an object with exactly its fields')
        return _construct_json(kind[1], {
            sub_name: _from_json(sub, value[sub_name], sub_name) for sub_name, sub in kind[2]})
    try:
        if head is bytes and type(value) is str:
            return base64.b64decode(value, validate=True)
        if head is datetime and type(value) is str:
            return datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidModel(f'Field {name!r} is not valid {head.__name__} JSON') from exc
    if head is float and type(value) is int and float(value) == value:
        return float(value)
    if type(value) is not head:
        raise InvalidModel(f'Field {name!r} must be JSON for {_type_name(kind)}')
    return value


def _construct_json(model_type: type, values: dict) -> Any:
    try:
        return model_type(**values)
    except (TypeError, ValueError) as exc:
        raise InvalidModel(f'{model_type.__name__} rejected the JSON fields') from exc
