"""Primary-key access to typed records in immutable video datasets."""

from contextlib import contextmanager
from typing import Generic, NoReturn, Protocol, TypeVar

from .dataset import Dataset, DuplicateRecord, StaleHead, UnknownDatasetVersion, WriterBusy
from .index import MAX_KEY, MAX_VALUE, CapacityExceeded
from .model_errors import (
    CorruptMedia, DuplicatePrimaryKey, InvalidModel, MissingRecord, SchemaVersionMismatch,
    UnknownVersion, UnsupportedQuery,
)
from .packet import IntegrityError
from .schema import ModelSchema

__all__ = [
    'CapacityExceeded', 'CorruptMedia', 'DatasetBackend', 'DuplicatePrimaryKey',
    'InvalidModel', 'MissingRecord', 'ModelBackend', 'ModelSchema', 'ModelStore',
    'SchemaVersionMismatch', 'UnknownVersion', 'UnsupportedQuery',
]

T = TypeVar('T')


class ModelBackend(Protocol):
    """Byte-record storage with atomic create, update, and delete preconditions.

    Implementations report missing records, duplicate keys, and unknown versions
    using the corresponding model errors. Mutations return the published version.
    """

    @property
    def max_key_size(self) -> int: ...

    @property
    def max_value_size(self) -> int: ...

    def get(self, key: str, version: int | None = None) -> bytes: ...

    def create(self, key: str, value: bytes) -> int: ...

    def update(self, key: str, value: bytes) -> int: ...

    def delete(self, key: str) -> int: ...


@contextmanager
def _dataset_errors(key, version=None):
    try:
        yield
    except UnknownDatasetVersion as exc:
        raise UnknownVersion(version) from exc
    except DuplicateRecord as exc:
        raise DuplicatePrimaryKey(key) from exc
    except KeyError as exc:
        raise MissingRecord(key) from exc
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


class ModelStore(Generic[T]):
    """Expose one caller-managed schema over a dataset's primary-key space."""

    def __init__(self, schema: ModelSchema[T], backend: ModelBackend):
        self.schema = schema
        self.backend = backend

    def _key(self, primary_key: str | int) -> str:
        return self.schema.key(primary_key, max_size=self.backend.max_key_size)

    def get(self, primary_key: str | int | None = None, version: int | None = None,
            **filters: object) -> T:
        """Read one primary key at the opened head or an explicit dataset version."""
        if filters:
            raise UnsupportedQuery('Only a direct primary key is supported')
        if primary_key is None:
            raise InvalidModel('A primary key is required')
        if version is not None and (type(version) is not int or version < 1):
            raise InvalidModel('Dataset version must be a positive integer')
        key = self._key(primary_key)
        data = self.backend.get(key, version=version)
        if type(data) is not bytes or len(data) > self.backend.max_value_size:
            raise CorruptMedia('Stored payload violates the active profile')
        record = self.schema.decode(data)
        try:
            stored_key = self._key(getattr(record, self.schema.primary_key))
        except (InvalidModel, CapacityExceeded) as exc:
            raise CorruptMedia('Stored primary key violates the active profile') from exc
        if stored_key != key:
            raise CorruptMedia('Stored primary key does not match the indexed key')
        return record

    def _encode(self, record: T) -> tuple[str, bytes]:
        data = self.schema.encode(record, max_size=self.backend.max_value_size)
        key = self._key(getattr(record, self.schema.primary_key))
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

    def query(self, *args: object, **kwargs: object) -> NoReturn:
        """Reject filters, joins, and full-text queries before accessing storage."""
        raise UnsupportedQuery('Field filters, joins, and full-text queries are unsupported')
