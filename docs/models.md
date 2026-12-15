# Typed model API

`streaming_db.model` stores typed dataclass records in an immutable dataset's
primary-key space. A `ModelSchema` declares one dataclass, its primary-key field, a
layout version, and an optional key namespace `name`. A `ModelStore` binds one schema
to one backend and publishes one dataset version per write. A `ModelDatabase` holds
several named schemas over one backend and batches writes from all of them into one
version through a `ModelSession`. `DatasetBackend` adapts a local or URL-opened
`Dataset` to the backend contract. Stores serve direct primary-key lookups and key
listings, and raise `UnsupportedQuery` for filters, joins, and full-text queries.

## Public API

Everything below is importable from `streaming_db.model`. Every example in this file
runs as a test (`tests/test_docs_models.py`) from a folder holding `cover.mp4`.

| Name | Purpose |
| --- | --- |
| `ModelSchema(model_type, primary_key, version=1, name=None)` | Declare a dataclass layout; `key`, `primary_key_of`, `encode`, `decode`, `to_json`, `from_json` |
| `ModelStore(schema, backend)` / `ModelStore.open(location, schema)` | `get(pk, version=None)`, `keys(version=None)`, `create`, `update`, `delete`, `query` |
| `ModelDatabase(backend, schemas)` / `ModelDatabase.open(location, schemas)` | `store(model_type)`, `session()`, `schemas` |
| `ModelSession` | `create(record)`, `update(record)`, `put(record)`, `delete(model_type, pk)`, `commit()`, `version` |
| `DatasetBackend(dataset)` | Backend over `streaming_db.dataset.Dataset` |
| `ModelBackend` | Protocol for custom backends |

`location` is a dataset directory, an HTTP(S) URL of a dataset directory or its
`catalog.json`, a resolved provider `Rendition` whose URL points at `catalog.json`, or
an open `Dataset`. URL and rendition datasets are read-only.

## One model

The example below exercises the single-model API on a fresh dataset.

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
stored value verbatim, a property `decode` verifies on every read by re-encoding the
record and comparing bytes. Field annotations must be one of:

- `str`, `bytes`, `int`, `bool`, `float`, or `datetime.datetime`;
- `Optional[T]` or `T | None` for a supported `T`;
- `list[T]` for a supported `T`, such as `list[str]`, `list[int]`, or `list[bytes]`;
- another dataclass that follows these rules (nested records, not recursive ones).

Values must have exactly the declared type: subclasses such as `bool` for `int`,
`int` for `float`, or `tuple` for `list` are rejected, as are other unions, `dict`,
`set`, and `Annotated` forms. A `datetime` must be naive or carry exactly
`datetime.timezone.utc`, with `fold == 0`. `primary_key` names a `str` or `int` field.
Keep the key type fixed for an existing dataset so lookups continue to use the same
mapping. `version` is a positive 32-bit integer. Change it whenever the layout
changes. The caller owns any migration of existing records. `name`, when given, is 1
to 16 characters of `A-Z a-z 0-9 _ . -`. Invalid declarations raise `InvalidModel` at
construction.

The schema `version` describes the payload layout and lives inside every encoded
record. The numbers returned by writes and accepted by `get(version=)` are dataset
catalog versions, a separate counter documented in [datasets.md](datasets.md).

## Record layout

All integers in the format are big-endian. A record of an unnamed schema starts with
the four ASCII bytes `SDBM` followed by a 32-bit unsigned schema version. A named
schema writes `SDBN`, the version, one byte holding the name length, and the ASCII
name. The fields follow in dataclass order.

| Field type | Encoding |
| --- | --- |
| `bool` | One byte, `0` or `1` |
| `str` | 16-bit byte length, then UTF-8 |
| `bytes` | 16-bit byte length, then raw bytes |
| `int` | 16-bit byte length, then a minimal signed integer |
| `float` | 8-byte IEEE 754 double |
| `datetime` | One byte, `0` naive or `1` UTC, then a signed 64-bit count of microseconds since 1970-01-01 |
| `Optional[T]` | One byte, `0` for `None`, or `1` followed by `T` |
| `list[T]` | 16-bit item count, then each item as `T` |
| nested dataclass | Its fields in dataclass order, with no header |

An integer occupies the fewest whole bytes that hold its two's-complement value, so
the record budget bounds its size. `decode` first requires a payload of 8 to 4096
bytes that begins with `SDBM`. A payload that fails either check is `CorruptMedia`. A
payload with a recognized model header whose version differs from the schema's
raises `SchemaVersionMismatch`. A payload written under another schema name, or
with the named header when the schema is unnamed (and the reverse), is
`CorruptMedia`. Field decoding then rejects non-minimal integers,
truncated or trailing bytes, invalid UTF-8, out-of-range flag bytes, primary keys
outside the default index profile, and constructor round-trip changes as
`CorruptMedia`.

## Keys and capacity

`schema.key` maps a primary key to its index key. A `str` key is used as given and
must be non-empty. An `int` key uses its canonical decimal representation. A named
schema prefixes the result with `<name>:`, so `ModelSchema(Video, 'id', name='video')`
stores primary key `'a'` under index key `video:a`. The whole index key must fit the
active UTF-8 byte budget, so the name and colon spend part of the 32-byte key limit.
`schema.primary_key_of(index_key)` reverses the mapping and returns `None` for keys
that belong to another namespace or are not canonical. Standalone `encode` and
`decode` check the primary key against the default 32-byte index profile, and
`ModelStore` rechecks it against the active backend's `max_key_size` on every call.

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
key. `keys(version=None)` lists the schema's primary keys in index order, skipping
keys from other namespaces. An unnamed schema lists every key in the dataset that is
a valid primary key for it. `query(...)` always raises `UnsupportedQuery`.
`ModelStore.open(location, schema)` builds a `DatasetBackend` for `location`.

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

## Several models and batched writes

A `ModelDatabase` registers several schemas on one backend. When it holds more than
one schema, each needs a distinct `name`, and each model type may appear once, so
every model owns its own `<name>:` key prefix and keys cannot collide across models.
The named payload header makes a record that lands under another model's key fail as
`CorruptMedia` instead of decoding as the wrong type.

Every write re-encodes the whole snapshot, so batch related writes in a session.
`ModelSession` stages `create`, `update`, `put` (create or replace, no
precondition), and `delete` calls from any registered model, then publishes one
dataset version on `commit()` or on a clean exit from its `with` block. The
preconditions (`create` needs an absent key, `update` and `delete` a present one) are
checked under the writer lock at commit time, and any failure publishes nothing. A
key may be staged once per session, and an exception inside the `with` block
discards the staged writes. `session.version` holds the published version, or
`None` when nothing was staged.

```python
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from streaming_db.dataset import Dataset
from streaming_db.model import ModelDatabase, ModelSchema, ModelStore

@dataclass(frozen=True)
class Channel:
    id: str
    title: str

@dataclass(frozen=True)
class Chapter:
    start: float
    label: str

@dataclass(frozen=True)
class Video:
    id: int
    channel: str
    published: datetime
    rating: Optional[float]
    tags: list[str] = field(default_factory=list)
    chapters: list[Chapter] = field(default_factory=list)

channels = ModelSchema(Channel, 'id', name='channel')
videos = ModelSchema(Video, 'id', name='video')
db = ModelDatabase.open(Dataset.create('library', 'cover.mp4'), [channels, videos])

clip = Video(7, 'news', datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc), None,
             ['launch', 'demo'], [Chapter(0.0, 'Intro'), Chapter(12.5, 'Demo')])
with db.session() as session:
    session.create(Channel('news', 'Newsroom'))
    session.create(clip)
assert session.version == 2              # both records landed in one version

assert db.store(Video).get(7) == clip
assert db.store(Channel).keys() == ['news']
assert videos.key(7) == 'video:7'

with db.session() as session:
    session.update(Channel('news', 'Newsroom Live'))
    session.delete(Video, 7)
assert db.store(Video).keys() == []
assert db.store(Video).get(7, version=2) == clip      # pinned historical read

reader = ModelStore.open('library', videos)              # or an HTTP(S) dataset URL
assert reader.get(7, version=2) == clip
assert videos.from_json(videos.to_json(clip)) == clip
```

## Snapshot constraints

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

## Command line

`streaming-db model` reads and writes typed records through a schema module. The
`--schema` option names `package.module:ATTRIBUTE`, where the attribute is one
`ModelSchema` or a list of them. Use `--model NAME` to pick one schema from a list.
The current directory is importable. Records use the JSON form of
`schema.to_json`: `bytes` as base64, `datetime` as ISO 8601, nested dataclasses as
objects, `None` as `null`. A float field also accepts a JSON integer it can hold
exactly.

```text
streaming-db model put  --schema app.schemas:SCHEMAS --model video DATASET records.json
streaming-db model get  --schema app.schemas:SCHEMAS --model video DATASET_OR_URL 7 [--version N]
streaming-db model list --schema app.schemas:SCHEMAS --model video DATASET_OR_URL [--version N]
```

`put` takes one record object or an array, upserts all of them in one session, and
prints `{"version": N, "records": COUNT}`. `get` prints the record as JSON. `list`
prints the primary keys as a JSON array. Errors print one `streaming-db:` line and
exit with status 1.

## Custom backends

`ModelBackend` is the storage contract under `ModelStore`. It exposes
`max_key_size` and `max_value_size`. Its `get(key, version=None)` returns bytes.
Its `create(key, value)`, `update(key, value)`, and `delete(key)` enforce key
existence checks atomically and return the published version number.
`keys(version=None)` returns index keys and is needed only by `ModelStore.keys`.
`apply(puts, deletes, absent, present)` publishes one version after checking that
every `absent` key is missing and every `present` key exists, and is needed only by
sessions. Backends raise the model errors above. `DatasetBackend` supplies this
contract for `Dataset`.
