"""Primary-key access to typed records in immutable video datasets."""

from collections.abc import Callable, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Generic, Protocol, TypeVar

from . import crypto
from .dataset import Dataset, DuplicateRecord, StaleHead, UnknownDatasetVersion, WriterBusy
from .index import MAX_KEY, MAX_VALUE, CapacityExceeded, Entry, value_digest
from .model_errors import (
    CorruptMedia,
    DuplicatePrimaryKey,
    EncryptedRecord,
    InvalidKey,
    InvalidModel,
    MissingRecord,
    SchemaVersionMismatch,
    UnknownVersion,
    UnsupportedQuery,
    WrongKey,
)
from .packet import IntegrityError
from .providers.base import Rendition
from .schema import ModelSchema

__all__ = [
    'CapacityExceeded', 'CorruptMedia', 'DatasetBackend', 'DuplicatePrimaryKey',
    'EncryptedRecord', 'InvalidKey', 'InvalidModel', 'MissingRecord', 'ModelBackend',
    'ModelDatabase', 'ModelSchema', 'ModelSession', 'ModelStore', 'SchemaVersionMismatch',
    'UnknownVersion', 'UnsupportedQuery', 'WrongKey', 'generate_key',
]
generate_key = crypto.generate_key

T = TypeVar('T')


class ModelBackend(Protocol):
    """Byte-record storage with atomic create, update, and delete preconditions.

    Implementations report missing records, duplicate keys, and unknown versions
    using the corresponding model errors. Mutations return the published version.
    ``keys`` is needed for ``ModelStore.keys`` and encrypted writes, ``apply`` for sessions,
    ``records`` for ``query`` and hidden primary keys, and ``rewrite`` for ``rotate_key``,
    whose ``change`` returns one record per record it was given, in the same order.
    ``free_bytes`` is needed for ``fits``: the longest value a key could hold in the next version.
    Schemas with a ``moment`` need ``moments`` and pass ``moments`` to ``apply``. Schemas with
    ``indexes`` pass ``tokens`` to ``apply`` and ``rewrite``, and ``where`` to ``records``.
    """

    @property
    def max_key_size(self) -> int: ...

    @property
    def max_value_size(self) -> int: ...

    def get(self, key: str, version: int | None = None) -> bytes: ...

    def create(self, key: str, value: bytes) -> int: ...

    def update(self, key: str, value: bytes) -> int: ...

    def delete(self, key: str) -> int: ...

    def keys(self, version: int | None = None) -> list[str]: ...

    def apply(self, puts: dict[str, bytes], deletes: Iterable[str],
              absent: Iterable[str], present: Iterable[str]) -> int: ...

    def records(self, version: int | None = None,
                match: Callable[[str], bool] | None = None) -> dict[str, bytes]: ...

    def moments(self, version: int | None = None) -> dict[str, float]: ...

    def rewrite(self, change: Callable[[dict[str, bytes]], dict[str, bytes]]) -> int | None: ...

    def free_bytes(self, key: str, moments: dict[str, float | None] = {},
                   tokens: dict[str, bytes] = {}) -> int: ...


@contextmanager
def _dataset_errors(key, version=None):
    try:
        yield
    except UnknownDatasetVersion as exc:
        raise UnknownVersion(version) from exc
    except DuplicateRecord as exc:
        raise DuplicatePrimaryKey(key if key is not None else exc.args[0]) from exc
    except KeyError as exc:
        raise MissingRecord(key if key is not None else exc.args[0]) from exc
    except (CapacityExceeded, WriterBusy, StaleHead):
        raise
    except IntegrityError as exc:
        raise CorruptMedia(str(exc)) from exc


class DatasetBackend:
    """Adapt the local or HTTP Dataset API to the model backend contract."""

    max_key_size = MAX_KEY
    max_value_size = MAX_VALUE

    def __init__(self, dataset: Dataset):
        self.dataset = dataset

    def get(self, key: str, version: int | None = None) -> bytes:
        with _dataset_errors(key, version):
            return self.dataset.get(key, version=version)

    def create(self, key: str, value: bytes) -> int:
        with _dataset_errors(key):
            return self.dataset.create_record(key, value)

    def update(self, key: str, value: bytes) -> int:
        with _dataset_errors(key):
            return self.dataset.update(key, value)

    def delete(self, key: str) -> int:
        with _dataset_errors(key):
            return self.dataset.delete(key)

    def keys(self, version: int | None = None) -> list[str]:
        with _dataset_errors(None, version):
            return self.dataset.keys(version=version)

    def apply(self, puts: dict[str, bytes], deletes: Iterable[str],
              absent: Iterable[str], present: Iterable[str],
              moments: dict[str, float | None] = {},
              tokens: dict[str, bytes] = {}) -> int:
        with _dataset_errors(None):
            return self.dataset.apply(puts, deletes, absent=absent, present=present,
                                      moments=moments, tokens=tokens)

    def moments(self, version: int | None = None) -> dict[str, float]:
        with _dataset_errors(None, version):
            return self.dataset.moments(version=version)

    def records(self, version: int | None = None,
                match: Callable[[str], bool] | None = None,
                where: Callable[[Entry], bool] | None = None) -> dict[str, bytes]:
        with _dataset_errors(None, version):
            return self.dataset.records(version=version, match=match, where=where)

    def check_writable(self) -> None:
        self.dataset.check_writable()

    def free_bytes(self, key: str, moments: dict[str, float | None] = {},
                   tokens: dict[str, bytes] = {}) -> int:
        with _dataset_errors(key):
            return self.dataset.free_bytes(key, moments, tokens)

    def rewrite(self, change: Callable[[dict[str, bytes]], dict[str, bytes]],
                tokens: dict[str, bytes] = {}) -> int | None:
        """Replace every record in one version; ``StaleHead`` if another writer got in between.

        ``change`` may fill ``tokens`` with the field-filter tokens of the new records.
        """
        self.check_writable()
        head = self.dataset.head
        with _dataset_errors(None):
            before = self.dataset.records()
            moments = self.dataset.moments()
        after = change(before)
        if not before and not after:
            return None
        with _dataset_errors(None):
            return self.dataset.apply(after, before.keys() - after.keys(), expected_head=head,
                                      tokens=tokens, moments={new: moments.get(old)
                                               for old, new in zip(before, after, strict=True)})


def _open_dataset(location: str | Path | Rendition | Dataset) -> Dataset:
    if isinstance(location, Dataset):
        return location
    if isinstance(location, Rendition):
        location = location.url
    return Dataset.open(location)


def _unseal(secret: bytes | None, key: str, data: bytes) -> bytes:
    if secret is not None:
        return crypto.open_sealed(secret, key, data)
    if crypto.is_sealed(data):
        raise EncryptedRecord('Record is encrypted; open the dataset with its key')
    return data


def _check_hiding(keys: Iterable[str], hidden: bool) -> None:
    """Refuse to mix hidden and visible primary keys, which would leak or duplicate records."""
    for key in keys:
        if crypto.is_hidden_key(key) != hidden:
            raise InvalidModel(
                'This dataset has visible primary keys; open it without hide_keys' if hidden else
                'This dataset hides its primary keys; open it with its key and hide_keys=True')


def _check_secret(key: bytes | None, hide_keys: bool) -> None:
    if key is not None:
        crypto.check_key(key)
    elif hide_keys:
        raise InvalidModel('hide_keys needs an encryption key')


def _check_version(version: int | None) -> None:
    if version is not None and (type(version) is not int or version < 1):
        raise InvalidModel('Dataset version must be a positive integer')


def _tokens(schema: ModelSchema[T], secret: bytes | None, record: T, data: bytes) -> bytes:
    """Field-filter tokens for `record`, stored as `data`."""
    return crypto.field_tokens(secret, value_digest(data), schema.index_signature, [
        schema.index_field(name, getattr(record, name)) for name in schema.indexes])


class ModelStore(Generic[T]):
    """Expose one caller-managed schema over a dataset's primary-key space.

    ``key`` is required: a 32-byte AES-256 key (see ``generate_key``) seals every record
    with AES-256-GCM before it is embedded, or ``None`` stores records in the clear,
    readable by anyone who has the video. ``hide_keys=True`` also hides primary keys and
    schema names; every reader and writer of the dataset must then pass it.
    """

    def __init__(self, schema: ModelSchema[T], backend: ModelBackend, *, key: bytes | None,
                 hide_keys: bool = False):
        _check_secret(key, hide_keys)
        self.schema = schema
        self.backend = backend
        self._secret = key
        self._hide = hide_keys
        self._hiding_checked = False

    @classmethod
    def open(cls, location: str | Path | Rendition | Dataset,
             schema: ModelSchema[T], *, key: bytes | None,
             hide_keys: bool = False) -> 'ModelStore[T]':
        """Open a dataset path, HTTP(S) URL, provider rendition, or Dataset.

        URL and rendition datasets are read-only: writes raise ``PermissionError``.
        """
        return cls(schema, DatasetBackend(_open_dataset(location)), key=key, hide_keys=hide_keys)

    def _key(self, primary_key: str | int) -> str:
        key = self.schema.key(primary_key, max_size=self.backend.max_key_size)
        return crypto.hide_key(self._secret, key) if self._hide else key

    @contextmanager
    def _writing(self, primary_key: str | int):
        """Check the dataset's key hiding once, and name the record in key errors."""
        getattr(self.backend, 'check_writable', lambda: None)()  # before any remote read
        if self._secret is not None and not self._hiding_checked:
            _check_hiding(self.backend.keys(), self._hide)
            self._hiding_checked = True
        with self._naming({self._key(primary_key): primary_key}):
            yield

    @contextmanager
    def _naming(self, names: dict[str, str | int]):
        """Report a hidden key's record by its primary key instead of its token."""
        try:
            yield
        except (MissingRecord, DuplicatePrimaryKey) as exc:
            if not self._hide or not exc.args or exc.args[0] not in names:
                raise
            raise type(exc)(names[exc.args[0]]) from exc

    def get(self, primary_key: str | int | None = None, version: int | None = None,
            **filters: object) -> T:
        """Read one primary key at the opened head or an explicit dataset version."""
        if filters:
            raise UnsupportedQuery('get takes only a primary key; use query for field filters')
        if primary_key is None:
            raise InvalidModel('A primary key is required')
        _check_version(version)
        key = self._key(primary_key)
        with self._naming({key: primary_key}):
            data = self.backend.get(key, version=version)
        return self._decode(key, data)

    def _decode(self, key: str, data: bytes, foreign: bool = False) -> T | None:
        """Decrypt, decode and check one record; None for another schema's if `foreign`."""
        if type(data) is not bytes or len(data) > self.backend.max_value_size:
            raise CorruptMedia('Stored payload violates the active profile')
        data = _unseal(self._secret, key, data)
        if foreign and not self.schema.owns(data):
            return None
        record = self.schema.decode(data)
        try:
            stored_key = self._key(getattr(record, self.schema.primary_key))
        except (InvalidModel, CapacityExceeded) as exc:
            raise CorruptMedia('Stored primary key violates the active profile') from exc
        if stored_key != key:
            raise CorruptMedia('Stored primary key does not match the indexed key')
        return record

    def _encode(self, record: T) -> tuple[str, bytes]:
        budget = self.backend.max_value_size - (crypto.OVERHEAD if self._secret else 0)
        data = self.schema.encode(record, max_size=max(budget, 0))
        if self.schema.moment is not None:
            self.schema.moment_of(record)  # refuse a bad moment before anything is staged
        key = self._key(getattr(record, self.schema.primary_key))
        if self._secret is not None:
            data = crypto.seal(self._secret, key, data)
        return key, data

    def fits(self, record: T) -> bool:
        """Whether the video has room for this record, next to what it already holds.

        Reads only the index. A write that does not fit raises ``CapacityExceeded``, which
        says how many seconds of video the records need.
        """
        try:
            key, data = self._encode(record)
        except CapacityExceeded:
            return False
        return len(data) <= self.backend.free_bytes(key, **self._index_data(key, data, record))

    def _index_data(self, key: str, data: bytes, record: T) -> dict[str, dict]:
        """What the index holds besides the key, as arguments for the backend's ``apply``."""
        result = {}
        if self.schema.moment is not None:
            result['moments'] = {key: self.schema.moment_of(record)}
        if self.schema.indexes:
            result['tokens'] = {key: _tokens(self.schema, self._secret, record, data)}
        return result

    def create(self, record: T) -> int:
        """Publish a snapshot adding a new primary key and return its version."""
        key, data = self._encode(record)
        with self._writing(getattr(record, self.schema.primary_key)):
            if index_data := self._index_data(key, data, record):
                return self.backend.apply({key: data}, (), (key,), (), **index_data)
            return self.backend.create(key, data)

    def update(self, record: T) -> int:
        """Publish a snapshot replacing the record at its existing primary key."""
        key, data = self._encode(record)
        with self._writing(getattr(record, self.schema.primary_key)):
            if index_data := self._index_data(key, data, record):
                return self.backend.apply({key: data}, (), (), (key,), **index_data)
            return self.backend.update(key, data)

    def delete(self, primary_key: str | int) -> int:
        """Publish a snapshot removing the primary key and return its version."""
        key = self._key(primary_key)
        with self._writing(primary_key):
            return self.backend.delete(key)

    def keys(self, version: int | None = None) -> list[str | int]:
        """List this model's primary keys at the head or a pinned dataset version.

        Hidden keys exist only inside the encrypted records, so listing them reads them all.
        """
        if self._hide:
            return [getattr(record, self.schema.primary_key) for record in self._scan(version)]
        _check_version(version)
        keys = self.backend.keys(version=version)
        _check_hiding(keys, False)
        found = (self.schema.primary_key_of(key) for key in keys)
        return [primary_key for primary_key in found if primary_key is not None]

    def between(self, start: float, end: float, version: int | None = None) -> list[T]:
        """Return the records whose moment is in ``start <= moment < end``, in moment order.

        Only those records are read, so a player can ask for each stretch as it plays.
        """
        if self.schema.moment is None:
            raise InvalidModel('between needs a schema with a moment field')
        _check_version(version)
        wanted = {key for key, seconds in self.backend.moments(version=version).items()
                  if start <= seconds < end}
        return sorted(self._scan(version, wanted) if wanted else (), key=self.schema.moment_of)

    def _scan(self, version: int | None, wanted: set[str] | None = None,
              **options: object) -> list[T]:
        """Read this model's records, or those in `wanted`, in primary-key index order.

        `options` go to the backend's ``records``.
        """
        _check_version(version)

        def match(key: str) -> bool:
            if wanted is not None and key not in wanted:
                return False
            _check_hiding([key], self._hide)
            return self._hide or self.schema.primary_key_of(key) is not None

        found = {}
        for key, data in self.backend.records(version=version, match=match, **options).items():
            record = self._decode(key, data, foreign=self._hide)
            if record is not None:
                found[self.schema.key(getattr(record, self.schema.primary_key))] = record
        return [found[key] for key in sorted(found)]

    def query(self, where: Callable[[T], object] | None = None, /, *,
              version: int | None = None, **fields: object) -> list[T]:
        """Return the records whose fields equal ``fields`` and for which ``where`` is true.

        ``store.query(channel='news')`` or ``store.query(lambda video: video.rating > 4)``.
        Fields in the schema's ``indexes`` decide which records are read. A query without
        one of them reads all of this model's records.
        """
        if where is not None and not callable(where):
            raise InvalidModel('query takes a function of one record, or field=value filters')
        for name, value in fields.items():
            self.schema.check_field(name, value)
        options = {}
        if indexed := [name for name in self.schema.indexes if name in fields]:
            options['where'] = self._may_match(indexed, fields)
        return [record for record in self._scan(version, **options)
                if all(getattr(record, name) == value for name, value in fields.items())
                and (where is None or where(record))]


    def _may_match(self, names: list[str], fields: dict[str, object]) -> Callable[[Entry], bool]:
        """Whether a record can have these field values, judged by its index entry alone.

        True for a record whose tokens this schema does not recognize: one written without them,
        with other indexes, by another schema or version, or under another key.
        """
        size = crypto.SIGNATURE_SIZE
        positions = [size + crypto.TOKEN_SIZE * self.schema.indexes.index(name) for name in names]
        values = [self.schema.index_field(name, fields[name]) for name in names]
        full = size + crypto.TOKEN_SIZE * len(self.schema.indexes)

        def may_match(entry: Entry) -> bool:
            found = entry.tokens
            wanted = crypto.field_tokens(self._secret, entry.digest, self.schema.index_signature,
                                         values)
            if len(found) != full or found[:size] != wanted[:size]:
                return True
            return all(found[at:at + crypto.TOKEN_SIZE] == wanted[i:i + crypto.TOKEN_SIZE]
                       for i, at in zip(range(size, len(wanted), crypto.TOKEN_SIZE), positions))

        return may_match


class ModelDatabase:
    """Several named schemas sharing one backend, plus batched writes.

    ``key`` is required and applies to every model, as for ``ModelStore``; so does ``hide_keys``.

    Every schema needs a distinct ``name`` when more than one is registered, so
    each model owns the ``<name>:`` key prefix and cannot collide with another.
    """

    def __init__(self, backend: ModelBackend, schemas: Iterable[ModelSchema], *,
                 key: bytes | None, hide_keys: bool = False):
        schemas = tuple(schemas)
        if not schemas or not all(isinstance(schema, ModelSchema) for schema in schemas):
            raise InvalidModel('At least one ModelSchema is required')
        names = [schema.name for schema in schemas]
        if len(schemas) > 1 and None in names:
            raise InvalidModel('Every schema needs a name when several share a dataset')
        if len(set(names)) != len(names):
            raise InvalidModel('Schema names must be distinct')
        if len({schema.model_type for schema in schemas}) != len(schemas):
            raise InvalidModel('Each model type may be registered once')
        self.backend = backend
        self._stores = {schema.model_type: ModelStore(schema, backend, key=key,
                                                      hide_keys=hide_keys)
                        for schema in schemas}

    @classmethod
    def open(cls, location: str | Path | Rendition | Dataset,
             schemas: Iterable[ModelSchema], *, key: bytes | None,
             hide_keys: bool = False) -> 'ModelDatabase':
        """Open like ``ModelStore.open``; URL and rendition datasets are read-only."""
        return cls(DatasetBackend(_open_dataset(location)), schemas, key=key,
                   hide_keys=hide_keys)

    @property
    def schemas(self) -> list[ModelSchema]:
        return [store.schema for store in self._stores.values()]

    def store(self, model_type: type[T]) -> ModelStore[T]:
        """Return the store for one registered model type."""
        try:
            return self._stores[model_type]
        except (KeyError, TypeError) as exc:
            raise InvalidModel(f'Model type {model_type!r} is not registered') from exc

    def session(self) -> 'ModelSession':
        """Stage writes for several models and publish them as one dataset version."""
        return ModelSession(self)

    def rotate_key(self, new_key: bytes | None, *, hide_keys: bool | None = None) -> int | None:
        """Re-encrypt every record under ``new_key`` as one new version, and switch to it.

        Covers the whole dataset, including records of schemas not registered here. Hidden
        primary keys need every schema registered, since only the records hold their keys.
        ``hide_keys`` also turns hiding on or off. Returns the version, or None when empty.
        Earlier versions keep the old key: see docs/models.md before relying on this
        after a leak.
        """
        stores = list(self._stores.values())
        secret, hidden = stores[0]._secret, stores[0]._hide
        hide = hidden if hide_keys is None else hide_keys
        _check_secret(new_key, hide)
        tokens = {}

        def change(records: dict[str, bytes]) -> dict[str, bytes]:
            _check_hiding(records, hidden)
            result = {}
            for key, data in records.items():
                plain = _unseal(secret, key, data)
                if hidden:
                    owner = next((store for store in stores if store.schema.owns(plain)), None)
                    if owner is None:
                        raise InvalidModel('Register every schema in the dataset to rotate '
                                           'the key of hidden primary keys')
                    record = owner._decode(key, data)
                    key = owner.schema.key(getattr(record, owner.schema.primary_key))
                if hide:
                    key = crypto.hide_key(new_key, key)
                result[key] = plain if new_key is None else crypto.seal(new_key, key, plain)
                if len(result[key]) > self.backend.max_value_size:
                    raise CapacityExceeded('An encrypted record exceeds the payload byte limit')
                for schema in self.schemas:
                    if schema.indexes and plain.startswith(schema._header):
                        tokens[key] = _tokens(schema, new_key, schema.decode(plain), result[key])
            return result

        indexed = any(schema.indexes for schema in self.schemas)
        version = self.backend.rewrite(change, **({'tokens': tokens} if indexed else {}))
        for store in stores:
            store._secret, store._hide = new_key, hide
        return version


class ModelSession:
    """Staged writes published by ``commit`` (or a clean ``with`` exit) as one version.

    Preconditions are checked atomically at commit: ``create`` needs an absent key,
    ``update`` and ``delete`` a present one, ``put`` neither. A key may be staged once.
    An exception inside ``with`` discards the staged writes.
    """

    def __init__(self, database: ModelDatabase):
        self.database = database
        self.version: int | None = None
        self._puts: dict[str, bytes] = {}
        self._deletes: list[str] = []
        self._absent: list[str] = []
        self._present: list[str] = []
        self._names: dict[str, str | int] = {}
        self._index_data: dict[str, dict] = {}
        self._done = False

    def __enter__(self) -> 'ModelSession':
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if exc_type is None:
            self.commit()
        else:
            self._done = True

    def _stage(self, store: ModelStore, key: str, primary_key: str | int) -> None:
        if self._done:
            raise InvalidModel('Session is already closed')
        if key in self._puts or key in self._deletes:
            raise InvalidModel(f'Key {store.schema.key(primary_key)!r} is already staged '
                               'in this session')
        with store._writing(primary_key):  # refuses a dataset with the other key hiding
            self._names[key] = primary_key

    def _put(self, record: object) -> str:
        store = self.database.store(type(record))
        key, data = store._encode(record)
        self._stage(store, key, getattr(record, store.schema.primary_key))
        self._puts[key] = data
        for kind, value in store._index_data(key, data, record).items():
            self._index_data.setdefault(kind, {}).update(value)
        return key

    def create(self, record: object) -> None:
        self._absent.append(self._put(record))

    def update(self, record: object) -> None:
        self._present.append(self._put(record))

    def put(self, record: object) -> None:
        self._put(record)

    def delete(self, model_type: type, primary_key: str | int) -> None:
        store = self.database.store(model_type)
        key = store._key(primary_key)
        self._stage(store, key, primary_key)
        self._deletes.append(key)
        self._present.append(key)

    def commit(self) -> int | None:
        """Publish the staged writes; return the new version, or None when nothing is staged."""
        if self._done:
            raise InvalidModel('Session is already closed')
        self._done = True
        if self._puts or self._deletes:
            store = next(iter(self.database._stores.values()))
            with store._naming(self._names):
                self.version = self.database.backend.apply(
                    self._puts, self._deletes, self._absent, self._present, **self._index_data)
        return self.version
