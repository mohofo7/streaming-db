# Typed model API

`streaming_db.model` stores typed dataclass records in an immutable dataset's
primary-key space. A `ModelSchema` declares one dataclass, its primary-key field, and
a layout version. A `ModelStore` binds one schema to one backend and publishes one
dataset version per write. `DatasetBackend` adapts a local or URL-opened `Dataset` to
the backend contract. The store serves direct primary-key lookups and raises
`UnsupportedQuery` for filters, joins, and full-text queries.

The example below exercises the API on a fresh dataset.

```python
from dataclasses import dataclass

from streaming_db.dataset import Dataset
from streaming_db.model import (
    CorruptMedia, DatasetBackend, InvalidModel, MissingRecord, ModelSchema,
    ModelStore, SchemaVersionMismatch,
)

@dataclass(frozen=True)
class VideoRecord:
    id: str
    title: str
    duration: int
    published: bool
    thumbnail: bytes

schema = ModelSchema(VideoRecord, 'id', version=1)
dataset = Dataset.create('catalog-folder', 'cover.mp4')
model = ModelStore(schema, DatasetBackend(dataset))

record = VideoRecord('a', 'Title', 80, False, b'\x00\xff')
assert model.create(record) == 2      # the empty catalog already holds version 1
assert model.get('a') == record

payload = schema.encode(record)
assert schema.decode(payload) == record

try:
    schema.encode(VideoRecord('a', 'Title', 'eighty', False, b''))
except InvalidModel:
    pass                            # every field must match its declared type exactly
else:
    raise AssertionError('a mistyped field was accepted')

newer = ModelSchema(VideoRecord, 'id', version=2)
try:
    newer.decode(payload)           # stored under schema version 1
except SchemaVersionMismatch:
    pass
else:
    raise AssertionError('a mismatched version was decoded')
try:
    schema.decode(b'legacy payload')
except CorruptMedia:
    pass                            # the SDBM magic is missing
else:
    raise AssertionError('an unrecognized payload was decoded')

assert model.update(VideoRecord('a', 'Retitled', 90, True, b'\x00\xff')) == 3
assert model.delete('a') == 4
try:
    model.get('a')
except MissingRecord:
    pass
else:
    raise AssertionError('a deleted record was returned')
assert model.get('a', version=3) == VideoRecord('a', 'Retitled', 90, True, b'\x00\xff')
```

## Schema rules

`model_type` must be a dataclass. Every stored field must be accepted by the
constructor as a keyword argument, and the constructed record must preserve each
stored value verbatim, a property `decode` verifies on every read. Field annotations
must be exactly `str`, `bytes`, `int`, or `bool`, and subclasses, unions, and
`Annotated` forms are rejected. `primary_key` names a `str` or `int` field. Keep the
key type fixed for an existing dataset so lookups continue to use the same mapping.
`version` is a positive 32-bit integer. Change it whenever the layout changes. The
caller owns any migration of existing records. Invalid declarations raise
`InvalidModel` at construction.

The schema `version` describes the payload layout and lives inside every encoded
record. The numbers returned by writes and accepted by `get(version=)` are dataset
catalog versions, a separate counter documented in [datasets.md](datasets.md).

## Record layout

All integers in the format are big-endian. A record starts with the four ASCII bytes
`SDBM` followed by a 32-bit unsigned schema version, then the fields in dataclass
order.

| Field type | Encoding |
| --- | --- |
| `bool` | One byte, `0` or `1` |
| `str` | 16-bit byte length, then UTF-8 |
| `bytes` | 16-bit byte length, then raw bytes |
| `int` | 16-bit byte length, then a minimal signed integer |

An integer occupies the fewest whole bytes that hold its two's-complement value, so
the record budget bounds its size. `decode` first requires a payload of 8 to 4096
bytes that begins with `SDBM`. A payload that fails either check is `CorruptMedia`. A
payload with a recognized model header whose version differs from the schema's
raises `SchemaVersionMismatch`. Field decoding then rejects non-minimal integers,
truncated or trailing bytes, invalid UTF-8, out-of-range booleans, primary keys
outside the default index profile, and constructor round-trip changes as
`CorruptMedia`.

## Keys and capacity

`schema.key` maps a primary key to its index key. A `str` key is used as given and
must be non-empty. An `int` key uses its canonical decimal representation. Both must
fit the active UTF-8 byte budget. Standalone `encode` and `decode` check the primary key
against the default 32-byte index profile, and `ModelStore` rechecks it against the
active backend's `max_key_size` on every call.

The video index allows up to 4096 bytes per encoded record, including the header and
field lengths. A backend may use smaller key and payload limits. Wrong field types
and invalid UTF-8 raise `InvalidModel`. Exceeding the key or payload limit raises
`CapacityExceeded`. These checks run before the model calls the backend.

## Store operations

`get(primary_key, version=None)` returns the record at the opened head or at a pinned
dataset version. Extra keyword arguments raise `UnsupportedQuery`, and a version that
fails the positive-integer check raises `InvalidModel`. `create(record)` publishes a
snapshot that adds the record's primary key and returns the new catalog version, with
`DuplicatePrimaryKey` when the key already exists. `update(record)` republishes the
record at its existing key. `delete(primary_key)` publishes a snapshot with the key
removed. Both return the new catalog version and raise `MissingRecord` for an absent
key. `query(...)` always raises `UnsupportedQuery`.

Every `get` confirms the stored payload is `bytes` within the value budget, decodes
it, and recomputes the index key from the returned record's primary-key field. Any
disagreement is reported as `CorruptMedia`.

## Errors

All model errors are importable from `streaming_db.model`.

| Error | Base | Raised when |
| --- | --- | --- |
| `InvalidModel` | `ValueError` | A schema, primary key, or record fails validation |
| `SchemaVersionMismatch` | `ValueError` | A recognized model header declares a different schema version |
| `MissingRecord` | `KeyError` | The primary key is absent from the selected snapshot |
| `UnknownVersion` | `KeyError` | The dataset version is absent from the opened catalog |
| `DuplicatePrimaryKey` | `ValueError` | `create` names an existing primary key |
| `CapacityExceeded` | `ValueError` | A key, record, or catalog exceeds a bounded profile limit |
| `UnsupportedQuery` | `NotImplementedError` | A call requests more than a direct primary-key lookup |
| `CorruptMedia` | `ValueError` | The catalog, snapshot, or model payload fails integrity or layout checks |

`DatasetBackend` translates dataset-layer failures into these errors.
`UnknownDatasetVersion` surfaces as `UnknownVersion`, `DuplicateRecord` as
`DuplicatePrimaryKey`, `KeyError` as `MissingRecord`, and `IntegrityError` as
`CorruptMedia`. `CapacityExceeded`, `WriterBusy`, and `StaleHead` pass through
unchanged.

## Snapshot constraints

One `ModelStore` manages a single schema across the dataset's whole primary-key
space and applies no key namespacing. A second model type needs a second dataset or
deliberately disjoint keys.

Each `create`, `update`, or `delete` is one atomic publish that appends a catalog
version and returns its number. The writer reads every current record. When the
result holds records, the writer also encodes the entire new snapshot and verifies
every record by readback before advancing the catalog. An empty result publishes a
version with no snapshot directory. `get(version=N)` reads a pinned earlier snapshot
through its catalog reference alone. Reopen the dataset to discover versions
published after it was opened.

The catalog holds at most 1 MiB and 10,000 versions and binds each version to its
snapshot identity and record count. The cover is a hash-verified copy of the source
video. The v2 index allows keys of 1 to 32 UTF-8 bytes, values of up to 4096 bytes,
and covers of 1 to 600 seconds. Practical dataset size depends on the cover and the
slots consumed by the index and data. [V2 capacity measurements](index-v2.md),
[capacity tracking (#5)](https://github.com/mohofo7/streaming-db/issues/5).

Media robustness and quality remain a release-readiness gate for the model API.
[Robustness results](robustness-results.md),
[media robustness tracking (#3)](https://github.com/mohofo7/streaming-db/issues/3).

A dataset opened by URL can only read. Model writes on it raise `PermissionError`,
and a second local writer raises `WriterBusy` from the dataset's `.writer.lock`.

## Custom backends

`ModelBackend` is the storage contract under `ModelStore`. It exposes
`max_key_size` and `max_value_size`. Its `get(key, version=None)` returns bytes.
Its `create(key, value)`, `update(key, value)`, and `delete(key)` enforce key
existence checks atomically and return the published version number. Backends raise
the model errors above. `DatasetBackend` supplies this contract for `Dataset`.
