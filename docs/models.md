# Typed model API

`streaming_db.model` stores typed dataclass records in an immutable dataset's
primary-key space. A `ModelSchema` declares one dataclass, its primary-key field, a
layout version, and an optional key namespace `name`. A `ModelStore` binds one schema
to one backend and publishes one dataset version per write. A `ModelDatabase` holds
several named schemas over one backend and batches writes from all of them into one
version through a `ModelSession`. `DatasetBackend` adapts a local or URL-opened
`Dataset` to the backend contract. Stores serve direct primary-key lookups and key
listings, and filter records by field with `query`. Joins and full-text search do not
exist.
Every store takes a required `key`: a 32-byte key encrypts each record with
AES-256-GCM before it reaches the video (see [Encryption](#encryption)), and
`key=None` stores records in the clear.

## Public API

Everything below is importable from `streaming_db.model`. Every example in this file
runs as a test (`tests/test_docs_models.py`) from a folder holding `cover.mp4`.

| Name | Purpose |
| --- | --- |
| `ModelSchema(model_type, primary_key, version=1, name=None, moment=None, indexes=())` | Declare a dataclass layout; `key`, `primary_key_of`, `encode`, `decode`, `to_json`, `from_json` |
| `ModelStore(schema, backend, *, key, hide_keys=False)` / `ModelStore.open(location, schema, *, key, hide_keys=False)` | `get(pk, version=None)`, `keys(version=None)`, `query(where=None, *, version=None, **fields)`, `between(start, end, version=None)` ([moments](moments.md)), `fits(record)` ([files](files.md)), `create`, `update`, `delete` |
| `ModelDatabase(backend, schemas, *, key, hide_keys=False)` / `ModelDatabase.open(location, schemas, *, key, hide_keys=False)` | `store(model_type)`, `session()`, `rotate_key(new_key, *, hide_keys=None)`, `schemas` |
| `ModelSession` | `create(record)`, `update(record)`, `put(record)`, `delete(model_type, pk)`, `commit()`, `version` |
| `DatasetBackend(dataset)` | Backend over `streaming_db.dataset.Dataset` |
| `ModelBackend` | Protocol for custom backends |
| `generate_key()` | A new random 32-byte AES-256 key |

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
model = ModelStore(schema, DatasetBackend(dataset), key=None)   # public, unencrypted records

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

## Encryption

Hiding data in pixels is not encryption: anyone who knows the format can decode a
plaintext record. Pass a key and only someone holding that key can read the records.
The key is required on purpose, so a dataset is never left readable by accident:
`key=None` must be written out to store records in the clear.

```python
from dataclasses import dataclass

from streaming_db.dataset import Dataset
from streaming_db.model import (
    EncryptedRecord, ModelDatabase, ModelSchema, ModelStore, WrongKey, generate_key,
)

@dataclass(frozen=True)
class Note:
    id: str
    body: str

notes = ModelSchema(Note, 'id', name='note')
key = generate_key()                     # 32 random bytes; store it like a password
db = ModelDatabase.open(Dataset.create('private', 'cover.mp4'), [notes], key=key)
with db.session() as session:
    session.create(Note('n1', 'Meet at noon'))

assert ModelStore.open('private', notes, key=key).get('n1').body == 'Meet at noon'
for wrong in (None, generate_key()):
    try:
        ModelStore.open('private', notes, key=wrong).get('n1')
    except (EncryptedRecord, WrongKey):
        pass                             # no key, or the wrong one, reads nothing
    else:
        raise AssertionError('an encrypted record was read without its key')
```

How it works: each encoded record is sealed with AES-256-GCM from the
[`cryptography`](https://cryptography.io) package, with a fresh random 96-bit nonce per
write. The stored payload is `SDBE`, a format byte (`1`), the 12-byte nonce, the
ciphertext and the 16-byte tag, so encryption adds 33 bytes per record and the
schema's payload budget shrinks to 4063 bytes. The record's index key (`<name>:<pk>`)
and the header are authenticated as associated data: a record copied under another
key, or changed in any byte, fails to decrypt. Readers raise `WrongKey` for a wrong
key or altered ciphertext, and `EncryptedRecord` when a key is missing or given for a
plaintext record.

What stays visible to anyone with the video: primary keys and schema names (the index
maps them to video positions) unless you [hide them](#hidden-primary-keys), the number of
records, each record's approximate size, [moment](moments.md) and number of
[indexed fields](#indexed-fields), and the dataset's version
history. The raw
key/value layer (`streaming-db encode`/`get`, `VideoStore`) does not encrypt. Losing the
key loses the data.

### Hidden primary keys

Pass `hide_keys=True` to keep primary keys and schema names out of the index. Each index
key becomes `~` plus a 24-character token: the first 144 bits of an HMAC-SHA256 of
`<name>:<pk>` under a key derived from the encryption key. Whoever holds the key can
compute the token, so `get` costs the same as before. The primary key itself is stored only
inside the encrypted record, so `keys()` has to read every record.

Every reader and writer of the dataset must pass the same setting. Writes, `keys`, `query`
and `rotate_key` raise `InvalidModel` on a mismatch; `get` raises `MissingRecord`, because
it looks for one index key only. Equal primary keys give equal tokens across versions, so
someone with several versions can see that a record changed, but not which one it is.

### Key rotation

`ModelDatabase.rotate_key(new_key)` re-encrypts every record in the dataset under a new key
and publishes the result as one version. It also turns hidden primary keys on or off with
`hide_keys=True` or `False`. If any record cannot be read with the current key, or another
writer published in the meantime (`StaleHead`), nothing is published. The database object
then uses the new key.

```python
from dataclasses import dataclass

from streaming_db.dataset import Dataset
from streaming_db.model import ModelDatabase, ModelSchema, ModelStore, generate_key

@dataclass(frozen=True)
class Patient:
    id: str
    ward: str
    age: int

patients = ModelSchema(Patient, 'id', name='patient')
old_key, new_key = generate_key(), generate_key()
dataset = Dataset.create('clinic', 'cover.mp4')
db = ModelDatabase.open(dataset, [patients], key=old_key)
with db.session() as session:
    session.create(Patient('kim', 'east', 71))
    session.create(Patient('lee', 'west', 34))
assert dataset.keys() == ['patient:kim', 'patient:lee']         # anyone can read these

version = db.rotate_key(new_key, hide_keys=True)
assert not any('kim' in key for key in dataset.keys())
store = ModelStore.open('clinic', patients, key=new_key, hide_keys=True)
assert store.get('kim').ward == 'east'
assert store.query(lambda patient: patient.age > 60) == [Patient('kim', 'east', 71)]

past = ModelStore.open('clinic', patients, key=old_key)         # history keeps its old key
assert past.get('kim', version=version - 1).age == 71
```

**After a leak, rotation alone is not enough.** Earlier versions stay in the dataset under
the old key, with their visible primary keys. Delete the older folders under `snapshots/`
wherever the dataset is stored or served; the current version does not need them, but pinned
reads and rollback to those versions stop working. Nothing can take back a copy that someone
has already downloaded.

With visible primary keys, rotation covers every record in the dataset, including records of
schemas that are not registered. With hidden primary keys, every schema must be registered,
at the version its records were written with.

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
| `str` | Byte length, then UTF-8 |
| `bytes` | Byte length, then raw bytes |
| `int` | Byte length, then a minimal signed integer |
| `float` | 8-byte IEEE 754 double |
| `datetime` | One byte, `0` naive or `1` UTC, then a signed 64-bit count of microseconds since 1970-01-01 |
| `Optional[T]` | One byte, `0` for `None`, or `1` followed by `T` |
| `list[T]` | 16-bit item count, then each item as `T` |
| nested dataclass | Its fields in dataclass order, with no header |

A byte length takes 16 bits. From 65,535 bytes up, it is `0xFFFF` followed by the length in 32
bits; a shorter length written that way is `CorruptMedia`.

An integer occupies the fewest whole bytes that hold its two's-complement value, so
the record budget bounds its size. `decode` first requires a payload of at least 8 bytes
that begins with `SDBM`. A payload that fails either check is `CorruptMedia`. A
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

An encoded record, including the header and field lengths, can be as long as the video has
room for: 167 bytes per second, or 1,169 with `dct-v2`. `fits(record)` checks that before you
write ([files](files.md)). A backend may use smaller key and payload limits. Wrong field types
and invalid UTF-8 raise `InvalidModel`. Exceeding the key or payload limit raises
`CapacityExceeded`. These checks run before the model calls the backend, except the room in
the video, which `Dataset` checks before it encodes anything.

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
a valid primary key for it.

`query(where=None, *, version=None, **fields)` returns a list of this model's records, in
index order. Each keyword is a field that must equal the given value, which must have the
field's declared type. `where` is a function that takes a record and returns true to keep it,
for everything equality cannot say. Conditions are combined with "and". An unknown field or a
wrongly typed value raises `InvalidModel` before anything is read. Filter a field called
`version` through `where`.

```python
from dataclasses import dataclass

from streaming_db.dataset import Dataset
from streaming_db.model import ModelDatabase, ModelSchema

@dataclass(frozen=True)
class Film:
    id: int
    genre: str
    rating: float

films = ModelSchema(Film, 'id', name='film')
db = ModelDatabase.open(Dataset.create('films', 'cover.mp4'), [films], key=None)
with db.session() as session:
    for film in (Film(1, 'drama', 4.5), Film(2, 'war', 3.0), Film(3, 'drama', 2.5)):
        session.create(film)

store = db.store(Film)
assert [film.id for film in store.query(genre='drama')] == [1, 3]
assert [film.id for film in store.query(lambda film: film.rating >= 3)] == [1, 2]
assert [film.id for film in store.query(lambda film: film.rating >= 3, genre='drama')] == [1]
```

This query reads and decodes every record of the model, and every record in the dataset when
primary keys are hidden. Use `get` when you know the primary key, or index the field.

### Indexed fields

Name the fields you often filter on in `indexes`, and `query` fetches only the records that match:

```python
from dataclasses import dataclass

from streaming_db.dataset import Dataset
from streaming_db.model import ModelDatabase, ModelSchema, generate_key

@dataclass(frozen=True)
class Song:
    id: int
    genre: str
    year: int

key = generate_key()
songs = ModelSchema(Song, 'id', name='song', indexes=('genre', 'year'))
db = ModelDatabase.open(Dataset.create('songs', 'cover.mp4'), [songs], key=key)
with db.session() as session:
    for song in (Song(1, 'jazz', 1959), Song(2, 'soul', 1971), Song(3, 'jazz', 1964)):
        session.create(song)

store = db.store(Song)
assert [song.id for song in store.query(genre='jazz')] == [1, 3]              # reads two songs
assert store.query(lambda song: song.year > 1960, genre='jazz') == [Song(3, 'jazz', 1964)]
```

In an encrypted dataset of 30 films in a 60-second synthetic 24 fps video, a filter that matches three
read 1.7 MB in 1.0 s with an index and 17.4 MB in 10.6 s without (local disk, 4-core cloud machine,
2026-12-23). The index took 15 seconds of the video instead of 13.

- Up to eight `str`, `int`, `bool` or `datetime` fields, or optional ones of these types.
- Only `field=value` filters use the index. A function alone, such as `song.year > 1960`, still
  reads every record of the model.
- Each record's index entry grows by 4 bytes plus 2 per indexed field, so the index can take a few
  more seconds of the video.
- Results never depend on the index. Records written without it, or with other `indexes`, are read
  and checked as before. That includes everything written before you added `indexes`: calling
  `db.rotate_key(key)` with the current key rewrites the whole dataset and indexes it.
- With hidden primary keys, records of the dataset's other models are read too, because nothing
  visible tells them apart.

**What it reveals.** With encryption, no field values, and not which records share a value: every
token is a keyed hash mixed with the hash of that encrypted record, so equal values look unrelated.
Anyone with the video can see how many indexed fields each record has, which can tell models apart
even when primary keys are hidden. Whoever serves the video sees which seconds a reader fetches,
as with `get`, so they can tell which records a filter matched. With `key=None` the records are
public, and so are their tokens.

`ModelStore.open(location, schema, key=...)` builds a `DatasetBackend` for `location`.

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
| `UnsupportedQuery` | `NotImplementedError` | `get` is given field filters; use `query` |
| `CorruptMedia` | `ValueError` | The catalog, snapshot, or model payload fails integrity or layout checks |
| `InvalidKey` | `ValueError` | An encryption key is not exactly 32 bytes |
| `WrongKey` | `ValueError` | An encrypted record fails authentication: wrong key, or altered data |
| `EncryptedRecord` | `ValueError` | A record is encrypted but no key was given, or a key was given for a plaintext record |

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

Every write re-encodes the index and the seconds that changed, so batch related writes in a session.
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
db = ModelDatabase.open(Dataset.create('library', 'cover.mp4'), [channels, videos], key=None)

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

reader = ModelStore.open('library', videos, key=None)    # or an HTTP(S) dataset URL
assert reader.get(7, version=2) == clip
assert videos.from_json(videos.to_json(clip)) == clip
```

## Snapshot constraints

Each `create`, `update`, or `delete` is one atomic publish that appends a catalog
version and returns its number. When the result holds records, the writer re-encodes the
seconds of video that changed, or the whole video when most of them did, and verifies by
readback every record in the re-encoded seconds before advancing the catalog
([write cost](datasets.md#io-cost)). An empty result publishes a
version with no snapshot directory. `get(version=N)` reads a pinned earlier snapshot
through its catalog reference alone. Reopen the dataset to discover versions
published after it was opened.

The catalog holds at most 1 MiB and 10,000 versions and binds each version to its
snapshot identity and record count. The cover is a hash-verified copy of the source
video. The index allows keys of 1 to 32 UTF-8 bytes and covers of 1 to 600 seconds. Practical dataset size depends on the cover and the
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
streaming-db keygen video.key
streaming-db model put  --schema app.schemas:SCHEMAS --model video --key-file video.key DATASET records.json
streaming-db model get  --schema app.schemas:SCHEMAS --model video --key-file video.key DATASET_OR_URL 7 [--version N]
streaming-db model list --schema app.schemas:SCHEMAS --model video --key-file video.key DATASET_OR_URL [--version N]
streaming-db model query --schema app.schemas:SCHEMAS --model video --key-file video.key --where channel=news --where rating=4.5 DATASET_OR_URL [--version N]
streaming-db model rotate-key --schema app.schemas:SCHEMAS --key-file video.key --new-key-file new.key DATASET
```

`put` takes one record object or an array, upserts all of them in one session, and
prints `{"version": N, "records": COUNT}`. `get` prints the record as JSON. `list`
prints the primary keys as a JSON array. `query` prints matching records as a JSON array;
each `--where FIELD=VALUE` takes plain text for `str`, `datetime` and `bytes` (base64) fields
and JSON for the rest, with `null` for an empty optional field. `rotate-key` prints the new
version; `--new-hide-keys` and `--no-new-hide-keys` turn hidden primary keys on and off.
Pass `--hide-keys` to every command on a dataset that hides them. Errors print one `streaming-db:` line and
exit with status 1.

Every `model` command needs exactly one key source: `--key-file FILE`, the
`STREAMING_DB_KEY` environment variable (the same base64 text), or `--no-encryption`
for plaintext records. `streaming-db keygen FILE` writes a new base64 key to a new
file with mode 0600 and never overwrites one. The key is not accepted as a
command-line value, because other local users can read process arguments.

## Custom backends

`ModelBackend` is the storage contract under `ModelStore`. It exposes
`max_key_size` and `max_value_size`. Its `get(key, version=None)` returns bytes.
Its `create(key, value)`, `update(key, value)`, and `delete(key)` enforce key
existence checks atomically and return the published version number.
`keys(version=None)` returns index keys and is needed by `ModelStore.keys` and by encrypted
writes, which check once that the dataset's primary keys are hidden or visible as expected.
`apply(puts, deletes, absent, present)` publishes one version after checking that
every `absent` key is missing and every `present` key exists, and is needed only by
sessions. `records(version=None, match=None)` returns a dict of every record whose index key
passes `match`, and is needed by `query` and hidden primary keys. `rewrite(change)` replaces
all records with `change(records)` in one version, or raises if another write got in between,
and is needed only by `rotate_key`; `change` returns one record per record, in the same order.
`free_bytes(key)`, the longest value the key could hold in the next version, is needed only by
`fits`, which passes it the same `moments` and `tokens` as `apply`.
Schemas with a `moment` also need `moments(version=None)`, a dict of index key to seconds, and
pass `moments` to `apply`: seconds, or `None` for no moment, by index key. Schemas with `indexes`
pass `tokens`, bytes by index key, to `apply` and `rewrite` (whose `change` fills it), and
`where` to `records`: a function of a `streaming_db.index.Entry` with the record's `digest` and
`tokens` that says whether to read it. Backends raise the model errors above. `DatasetBackend` supplies this
contract for `Dataset`.
