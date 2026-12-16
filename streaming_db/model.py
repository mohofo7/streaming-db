"""Primary-key access to typed records in immutable video datasets."""

from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Generic, NoReturn, Protocol, TypeVar

from . import crypto
from .dataset import Dataset, DuplicateRecord, StaleHead, UnknownDatasetVersion, WriterBusy
from .index import MAX_KEY, MAX_VALUE, CapacityExceeded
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
    ``keys`` is needed only for ``ModelStore.keys`` and ``apply`` only for sessions.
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
              absent: Iterable[str], present: Iterable[str]) -> int:
        with _dataset_errors(None):
            return self.dataset.apply(puts, deletes, absent=absent, present=present)


def _open_dataset(location: str | Path | Rendition | Dataset) -> Dataset:
    if isinstance(location, Dataset):
        return location
    if isinstance(location, Rendition):
        location = location.url
    return Dataset.open(location)


def _check_version(version: int | None) -> None:
    if version is not None and (type(version) is not int or version < 1):
        raise InvalidModel('Dataset version must be a positive integer')


class ModelStore(Generic[T]):
    """Expose one caller-managed schema over a dataset's primary-key space.

    ``key`` is required: a 32-byte AES-256 key (see ``generate_key``) seals every record
    with AES-256-GCM before it is embedded, or ``None`` stores records in the clear,
    readable by anyone who has the video.
    """

    def __init__(self, schema: ModelSchema[T], backend: ModelBackend, *, key: bytes | None):
        if key is not None:
            crypto.check_key(key)
        self.schema = schema
        self.backend = backend
        self._secret = key

    @classmethod
    def open(cls, location: str | Path | Rendition | Dataset,
             schema: ModelSchema[T], *, key: bytes | None) -> 'ModelStore[T]':
        """Open a dataset path, HTTP(S) URL, provider rendition, or Dataset.

        URL and rendition datasets are read-only: writes raise ``PermissionError``.
        """
        return cls(schema, DatasetBackend(_open_dataset(location)), key=key)

    def _key(self, primary_key: str | int) -> str:
        return self.schema.key(primary_key, max_size=self.backend.max_key_size)

    def get(self, primary_key: str | int | None = None, version: int | None = None,
            **filters: object) -> T:
        """Read one primary key at the opened head or an explicit dataset version."""
        if filters:
            raise UnsupportedQuery('Only a direct primary key is supported')
        if primary_key is None:
            raise InvalidModel('A primary key is required')
        _check_version(version)
        key = self._key(primary_key)
        data = self.backend.get(key, version=version)
        if type(data) is not bytes or len(data) > self.backend.max_value_size:
            raise CorruptMedia('Stored payload violates the active profile')
        if self._secret is not None:
            data = crypto.open_sealed(self._secret, key, data)
        elif crypto.is_sealed(data):
            raise EncryptedRecord('Record is encrypted; open the dataset with its key')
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
        key = self._key(getattr(record, self.schema.primary_key))
        if self._secret is not None:
            data = crypto.seal(self._secret, key, data)
        return key, data

    def create(self, record: T) -> int:
        """Publish a snapshot adding a new primary key and return its version."""
        key, data = self._encode(record)
        return self.backend.create(key, data)

    def update(self, record: T) -> int:
        """Publish a snapshot replacing the record at its existing primary key."""
        key, data = self._encode(record)
        return self.backend.update(key, data)

    def delete(self, primary_key: str | int) -> int:
        """Publish a snapshot removing the primary key and return its version."""
        return self.backend.delete(self._key(primary_key))

    def keys(self, version: int | None = None) -> list[str | int]:
        """List this model's primary keys at the head or a pinned dataset version."""
        _check_version(version)
        found = (self.schema.primary_key_of(key) for key in self.backend.keys(version=version))
        return [primary_key for primary_key in found if primary_key is not None]

    def query(self, *args: object, **kwargs: object) -> NoReturn:
        """Reject filters, joins, and full-text queries before accessing storage."""
        raise UnsupportedQuery('Field filters, joins, and full-text queries are unsupported')


class ModelDatabase:
    """Several named schemas sharing one backend, plus batched writes.

    ``key`` is required and applies to every model, as for ``ModelStore``.

    Every schema needs a distinct ``name`` when more than one is registered, so
    each model owns the ``<name>:`` key prefix and cannot collide with another.
    """

    def __init__(self, backend: ModelBackend, schemas: Iterable[ModelSchema], *,
                 key: bytes | None):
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
        self._stores = {schema.model_type: ModelStore(schema, backend, key=key)
                        for schema in schemas}

    @classmethod
    def open(cls, location: str | Path | Rendition | Dataset,
             schemas: Iterable[ModelSchema], *, key: bytes | None) -> 'ModelDatabase':
        """Open like ``ModelStore.open``; URL and rendition datasets are read-only."""
        return cls(DatasetBackend(_open_dataset(location)), schemas, key=key)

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
        self._done = False

    def __enter__(self) -> 'ModelSession':
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if exc_type is None:
            self.commit()
        else:
            self._done = True

    def _stage(self, key: str) -> None:
        if self._done:
            raise InvalidModel('Session is already closed')
        if key in self._puts or key in self._deletes:
            raise InvalidModel(f'Key {key!r} is already staged in this session')

    def _put(self, record: object) -> str:
        key, data = self.database.store(type(record))._encode(record)
        self._stage(key)
        self._puts[key] = data
        return key

    def create(self, record: object) -> None:
        self._absent.append(self._put(record))

    def update(self, record: object) -> None:
        self._present.append(self._put(record))

    def put(self, record: object) -> None:
        self._put(record)

    def delete(self, model_type: type, primary_key: str | int) -> None:
        key = self.database.store(model_type)._key(primary_key)
        self._stage(key)
        self._deletes.append(key)
        self._present.append(key)

    def commit(self) -> int | None:
        """Publish the staged writes; return the new version, or None when nothing is staged."""
        if self._done:
            raise InvalidModel('Session is already closed')
        self._done = True
        if self._puts or self._deletes:
            self.version = self.database.backend.apply(
                self._puts, self._deletes, self._absent, self._present)
        return self.version
