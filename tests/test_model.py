"""Fake-backend tests for the typed model layer in streaming_db.model."""

from dataclasses import dataclass

import pytest

from streaming_db.model import (
    CapacityExceeded,
    CorruptMedia,
    DuplicatePrimaryKey,
    InvalidModel,
    MissingRecord,
    ModelSchema,
    ModelStore,
    SchemaVersionMismatch,
    UnsupportedQuery,
)


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    age: int
    active: bool
    avatar: bytes


class FakeBackend:
    """Narrow in-memory backend that raises model errors directly."""

    max_key_size = 32
    max_value_size = 4096

    def __init__(self):
        self.records = {}
        self.versions = {1: {}}
        self.head = 1
        self.calls = []

    def get(self, key, version=None):
        self.calls.append(("get", key, version))
        if version is not None and version not in self.versions:
            raise MissingRecord(key)
        snapshot = self.versions[version or self.head]
        if key not in snapshot:
            raise MissingRecord(key)
        return snapshot[key]

    def create(self, key, value):
        self.calls.append(("create", key, value))
        if key in self.records:
            raise DuplicatePrimaryKey(key)
        return self._publish({key: value})

    def update(self, key, value):
        self.calls.append(("update", key, value))
        if key not in self.records:
            raise MissingRecord(key)
        return self._publish({key: value})

    def delete(self, key):
        self.calls.append(("delete", key))
        if key not in self.records:
            raise MissingRecord(key)
        return self._publish({key: None})

    def _publish(self, changes):
        self.head += 1
        snapshot = dict(self.records)
        for key, value in changes.items():
            if value is None:
                snapshot.pop(key, None)
            else:
                snapshot[key] = value
        self.records = snapshot
        self.versions[self.head] = dict(snapshot)
        return self.head


class ExplodingBackend(FakeBackend):
    """Fails the test if any write method is called."""

    def create(self, key, value):
        raise AssertionError("backend.create must not be called")

    def update(self, key, value):
        raise AssertionError("backend.update must not be called")

    def delete(self, key):
        raise AssertionError("backend.delete must not be called")


@pytest.fixture
def backend():
    return FakeBackend()


@pytest.fixture
def store(backend):
    return ModelStore(ModelSchema(Profile, "id", version=1), backend, key=None)


def _record(key="u1", name="Ada", age=36, active=True, avatar=b"\x89PNG"):
    return Profile(key, name, age, active, avatar)


def test_schema_and_errors_are_exported_from_model():
    import streaming_db.model as model_module

    for name in (
        "ModelSchema",
        "ModelStore",
        "MissingRecord",
        "DuplicatePrimaryKey",
        "CorruptMedia",
        "InvalidModel",
        "CapacityExceeded",
        "UnsupportedQuery",
    ):
        assert getattr(model_module, name) is not None


def test_schema_construction():
    schema = ModelSchema(Profile, "id", version=1)
    assert schema.model_type is Profile
    assert schema.primary_key == "id"
    assert schema.version == 1
    assert dict(schema._layout) == {
        "id": (str,),
        "name": (str,),
        "age": (int,),
        "active": (bool,),
        "avatar": (bytes,),
    }


def test_crud_round_trip_and_versions(store, backend):
    first = _record()
    second = _record("u2", "Grace", 45, False, b"")
    assert store.create(first) == 2
    assert store.create(second) == 3
    assert store.get("u1") == first
    updated = _record(age=37)
    assert store.update(updated) == 4
    assert store.get("u1") == updated
    assert store.delete("u1") == 5
    with pytest.raises(MissingRecord):
        store.get("u1")
    assert store.get("u2") == second


def test_get_pins_version_and_calls_backend_exactly_once(store, backend):
    first = _record()
    newer = _record(name="Updated")
    store.create(first)
    store.update(newer)
    backend.calls.clear()
    assert store.get("u1", version=2) == first
    assert store.get("u1", version=3) == newer
    assert store.get("u1") == newer
    assert backend.calls == [("get", "u1", 2), ("get", "u1", 3), ("get", "u1", None)]


def test_get_with_keyword_filters_raises_unsupported_query(store, backend):
    store.create(_record())
    with pytest.raises(UnsupportedQuery):
        store.get("u1", active=True)
    with pytest.raises(UnsupportedQuery):
        store.get(name="Ada")
    assert backend.calls == [("create", "u1", backend.records["u1"])]


def test_query_rejects_bad_filters_before_storage(store, backend):
    for bad in (lambda: store.query("id == u1"), lambda: store.query(nope=1),
                lambda: store.query(age="36"), lambda: store.query(active=1),
                lambda: store.query(version=0)):
        with pytest.raises(InvalidModel):
            bad()
    assert backend.calls == []


def test_missing_record_distinct_from_backend_failure(store, backend):
    with pytest.raises(MissingRecord):
        store.get("nope")
    assert backend.calls == [("get", "nope", None)]


def test_duplicate_create_raises_without_retry(store, backend):
    store.create(_record())
    backend.calls.clear()
    with pytest.raises(DuplicatePrimaryKey):
        store.create(_record())
    assert backend.calls == [("create", "u1", backend.versions[2]["u1"])]


def test_update_and_delete_missing_key_raise(store, backend):
    with pytest.raises(MissingRecord):
        store.update(_record("ghost"))
    with pytest.raises(MissingRecord):
        store.delete("ghost")


def test_backend_errors_propagate(store):
    class BrokenBackend(FakeBackend):
        def get(self, key, version=None):
            raise CorruptMedia("unreadable payload")

    broken = ModelStore(ModelSchema(Profile, "id", version=1), BrokenBackend(), key=None)
    with pytest.raises(CorruptMedia):
        broken.get("u1")


def test_invalid_record_makes_no_write_calls(backend):
    store = ModelStore(ModelSchema(Profile, "id", version=1), ExplodingBackend(), key=None)
    with pytest.raises(InvalidModel):
        store.create("not a record")
    with pytest.raises(InvalidModel):
        store.create(Profile("u1", "Ada", "thirty-six", True, b""))
    with pytest.raises(InvalidModel):
        store.create(Profile(123, "Ada", 36, True, b""))
    with pytest.raises(InvalidModel):
        store.update(Profile("u1", "Ada", 36, "yes", b""))
    assert backend.calls == []


def test_oversized_key_and_value_make_no_write_calls(backend):
    store = ModelStore(ModelSchema(Profile, "id", version=1), ExplodingBackend(), key=None)
    with pytest.raises(CapacityExceeded):
        store.create(_record("k" * 33))
    with pytest.raises(CapacityExceeded):
        store.create(_record(avatar=b"x" * 4097))
    with pytest.raises(CapacityExceeded):
        store.update(_record("k" * 64))
    assert backend.calls == []


def test_oversized_read_key_makes_no_backend_get(backend):
    store = ModelStore(ModelSchema(Profile, "id", version=1), ExplodingBackend(), key=None)
    with pytest.raises(CapacityExceeded):
        store.get("k" * 33)
    with pytest.raises(InvalidModel):
        store.get(123)
    assert backend.calls == []


def test_get_rejects_invalid_version_before_backend(store, backend):
    with pytest.raises(InvalidModel):
        store.get("u1", version=0)
    with pytest.raises(InvalidModel):
        store.get("u1", version="3")
    assert backend.calls == []


def test_non_model_bytes_are_corrupt_media_not_version_mismatch(store, backend):
    store.create(_record())
    backend.records["u1"] = b"\x00not-a-model"
    backend.versions[backend.head] = dict(backend.records)
    with pytest.raises(CorruptMedia):
        store.get("u1")


def test_truncated_model_payload_is_corrupt_media(store, backend):
    store.create(_record())
    # Valid SDBM envelope, but truncated fields: broken body, still CorruptMedia.
    backend.records["u1"] = store.schema.encode(_record())[:-2]
    backend.versions[backend.head] = dict(backend.records)
    with pytest.raises(CorruptMedia):
        store.get("u1")


def test_recognized_envelope_with_wrong_version_is_schema_version_mismatch(store, backend):
    store.create(_record())
    # Valid SDBM magic but a version the schema does not declare.
    payload = b"SDBM" + (2).to_bytes(4, "big") + store.schema.encode(_record())[8:]
    backend.records["u1"] = payload
    backend.versions[backend.head] = dict(backend.records)
    with pytest.raises(SchemaVersionMismatch):
        store.get("u1")


def test_stored_primary_key_mismatch_is_corrupt(store, backend):
    record = _record()
    store.create(record)
    payload = store.schema.encode(_record("other"))
    backend.records["u1"] = payload
    backend.versions[backend.head] = dict(backend.records)
    with pytest.raises(CorruptMedia):
        store.get("u1")


def test_schema_rejects_unsupported_field_type():
    @dataclass(frozen=True)
    class Odd:
        id: str
        ratio: dict[str, int]

    with pytest.raises(InvalidModel):
        ModelSchema(Odd, "id", version=1)


def test_schema_rejects_missing_primary_key():
    with pytest.raises(InvalidModel):
        ModelSchema(Profile, "nope", version=1)
