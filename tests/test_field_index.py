"""ModelSchema(indexes=...): filters that skip records by the tokens in the index."""

import base64
import json
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from streaming_db import crypto
from streaming_db import dataset as dataset_module
from streaming_db.crypto import hide_key, seal
from streaming_db.dataset import Dataset
from streaming_db.index import Entry, _token_extras, build_snapshot, value_digest
from streaming_db.model import (
    EncryptedRecord,
    InvalidModel,
    ModelDatabase,
    ModelSchema,
    ModelStore,
    SchemaVersionMismatch,
    WrongKey,
    _tokens,
)
from tests.test_browser_library import needs_node, read
from tests.test_model_types import MemoryBackend


@dataclass(frozen=True)
class Film:
    id: int
    genre: str
    year: int | None = None
    seen: bool = False
    at: datetime | None = None
    rating: float = 0.0


@dataclass(frozen=True)
class Actor:
    id: str
    genre: str


INDEXES = ('genre', 'year', 'seen', 'at')
FILMS = ModelSchema(Film, 'id', name='film', indexes=INDEXES)
PLAIN = ModelSchema(Film, 'id', name='film')
ACTORS = ModelSchema(Actor, 'id', name='actor')
AT = datetime(2026, 1, 2, 3, 4, 5, 60, tzinfo=timezone.utc)
RECORDS = [Film(i, 'drama' if i % 5 == 0 else f'genre {i}', 1990 + i if i % 2 else None, i == 3,
                AT if i == 4 else None, i / 2) for i in range(10)]
MODES = [None, False, True]
RANDOM = random.Random()


@pytest.fixture(autouse=True)
def _same_bytes_every_run(monkeypatch):
    """One wrong record in 65,536 passes a token by design, which would fail a read count."""
    RANDOM.seed(1)
    monkeypatch.setattr(crypto, 'os', SimpleNamespace(urandom=RANDOM.randbytes))


def generate_key():
    return RANDOM.randbytes(32)


class IndexedBackend(MemoryBackend):
    """Keeps tokens per version and remembers which records were read."""

    def __init__(self):
        super().__init__()
        self.tokens, self.reads = [{}], []

    def apply(self, puts, deletes, absent, present, tokens={}):
        version = super().apply(puts, deletes, absent, present)
        kept = {k: v for k, v in self.tokens[-1].items() if k not in puts and k not in deletes}
        self.tokens.append(kept | tokens)
        return version

    def rewrite(self, change, tokens={}):
        before = self.records()
        after = change(before)
        return self.apply(after, before.keys() - after.keys(), (), (), tokens)

    def records(self, version=None, match=None, where=None):
        found = {}
        for key, data in super().records(version, match).items():
            extras = _token_extras(self.tokens[(version or 0) - 1].get(key, b''))
            if where is None or where(Entry(key, 0, 1, len(data), value_digest(data), extras)):
                found[key] = data
        self.reads = list(found)
        return found


def _filled(mode, schema=FILMS):
    key = None if mode is None else generate_key()
    db = ModelDatabase(IndexedBackend(), [schema, ACTORS], key=key, hide_keys=bool(mode))
    with db.session() as session:
        for record in RECORDS:
            session.create(record)
    return key, db


def _open(db, key, mode, schema):
    return ModelStore(schema, db.backend, key=key, hide_keys=bool(mode))


@pytest.mark.parametrize('mode', MODES)
def test_only_matches_are_read(mode):
    key, db = _filled(mode)
    films = db.store(Film)
    for filters in ({'genre': 'drama'}, {'year': 1997}, {'year': None}, {'seen': True},
                    {'at': AT}, {'genre': 'none'}, {'genre': 'drama', 'year': None}):
        expected = [f for f in RECORDS if all(getattr(f, n) == v for n, v in filters.items())]
        assert films.query(**filters) == expected
        assert len(db.backend.reads) == len(expected), filters
    assert films.query(lambda film: film.id > 0, genre='drama') == [RECORDS[5]]
    assert len(db.backend.reads) == 2
    assert films.query(rating=1.0) == [RECORDS[2]]  # not indexed
    assert len(db.backend.reads) == 10

    films.update(Film(1, 'drama'))
    films.create(Film(20, 'drama'))
    films.delete(5)
    assert [f.id for f in films.query(genre='drama')] == [0, 1, 20]
    assert len(db.backend.reads) == 3
    assert [f.id for f in films.query(genre='drama', version=2)] == [0, 5]
    assert films.query(genre='genre 1') == [] and db.backend.reads == []


@pytest.mark.parametrize('mode', MODES)
def test_unrecognized_tokens_never_hide_a_record(mode):
    key, db = _filled(mode)
    drama = [RECORDS[0], RECORDS[5]]
    fewer = ModelSchema(Film, 'id', name='film', indexes=('year', 'genre'))
    for schema in (PLAIN, fewer):  # another reader's idea of the indexes
        assert _open(db, key, mode, schema).query(genre='drama') == drama
        assert len(db.backend.reads) == 10
    _open(db, key, mode, PLAIN).create(Film(30, 'drama'))  # a writer that knows no index
    assert db.store(Film).query(genre='drama') == [RECORDS[0], Film(30, 'drama'), RECORDS[5]]
    assert len(db.backend.reads) == 3
    db.store(Actor).create(Actor('ada', 'drama'))
    assert len(db.store(Film).query(genre='drama')) == 3
    with pytest.raises(SchemaVersionMismatch):
        _open(db, key, mode, ModelSchema(Film, 'id', 2, 'film', indexes=INDEXES)).query(genre='no')
    if mode is not None:
        with pytest.raises(WrongKey):
            _open(db, generate_key(), mode, FILMS).query(genre='no')
    if mode is False:
        with pytest.raises(EncryptedRecord):
            _open(db, None, mode, FILMS).query(genre='no')


def test_sealed_tokens_do_not_show_equal_values():
    _, db = _filled(True)
    films = db.store(Film)
    before = dict(db.backend.tokens[-1])
    parts = [t[i:i + 2] for t in before.values() for i in range(0, len(t), 2)]
    # 60 random pairs of bytes: repeats are unlikely, while 'drama', None and False repeat a lot.
    assert len(parts) == 60 and len(set(parts)) >= 55
    films.update(RECORDS[0])  # same record again
    changed = [k for k, t in db.backend.tokens[-1].items() if t != before[k]]
    assert len(changed) == 1


@pytest.mark.parametrize('before', MODES)
@pytest.mark.parametrize('after', MODES)
def test_rotation_rebuilds_tokens_and_indexes_old_records(before, after):
    old, db = _filled(before, PLAIN)
    new = None if after is None else generate_key()
    db.store(Actor).create(Actor('ada', 'drama'))
    db = ModelDatabase(db.backend, [FILMS, ACTORS], key=old, hide_keys=bool(before))
    db.rotate_key(new, hide_keys=bool(after))
    assert db.store(Film).query(genre='drama') == [RECORDS[0], RECORDS[5]]
    # With hidden keys nothing tells an unindexed model's record from an old film.
    assert len(db.backend.reads) == (3 if after else 2)


def test_bad_indexes_are_refused():
    for bad in ('genre', ('nope',), ('rating',), ('genre', 'genre'), ('id',) * 9):
        with pytest.raises(InvalidModel):
            ModelSchema(Film, 'id', indexes=bad)
    assert ModelSchema(Film, 'id', indexes=['genre']) == ModelSchema(Film, 'id', indexes=('genre',))
    with pytest.raises(ValueError, match='index v4'):
        build_snapshot({'a': b''}, 20, 'hybrid', 3, tokens={'a': b'x'})


@pytest.mark.parametrize('full', [False, True])
def test_index_in_a_video(cover, tmp_path, monkeypatch, full):
    key = generate_key()
    schema = ModelSchema(Film, 'id', name='film', indexes=('genre',))
    dataset = Dataset.create(tmp_path / 'films', cover)
    store = ModelStore.open(dataset, schema, key=key, hide_keys=True)
    with ModelDatabase.open(dataset, [schema], key=key, hide_keys=True).session() as session:
        for record in RECORDS[:4]:
            session.create(record)
    if full:
        monkeypatch.setattr(dataset_module, '_update', lambda *args: None)
    store.update(Film(1, 'drama', rating=5.0))  # the other records are carried over
    entries = dataset._entries(None)
    assert [len(entry.tokens) for entry in entries] == [6] * 4

    read_keys = []
    real = dataset_module.VideoStore._record
    monkeypatch.setattr(dataset_module.VideoStore, '_record', lambda self, entry, *rest: (
        read_keys.append(entry.key), real(self, entry, *rest))[1])
    assert [film.id for film in store.query(genre='drama')] == [0, 1]
    assert len(read_keys) == 2
    row = dataset.versions()[-1]
    (tmp_path / 'films' / row['path'] / 'index.json').unlink()  # the tokens are in the video too
    assert [film.id for film in store.query(genre='genre 2')] == [2]
    assert len(read_keys) == 3


@needs_node
@pytest.mark.parametrize('mode', MODES)
def test_browser_reads_only_matches(tmp_path, mode):
    key = None if mode is None else generate_key()
    films = RECORDS[:6] + [Film(-300, 'Grüße 🎬', -2**70)]
    records, tokens = {}, {}
    for film in films:
        name = FILMS.key(film.id)
        name = hide_key(key, name) if mode else name
        data = FILMS.encode(film)
        records[name] = seal(key, name, data) if key else data
        tokens[name] = _tokens(FILMS, key, film, records[name])
    options = {'key': key and base64.b64encode(key).decode(), 'hideKeys': bool(mode)}
    out = read(tmp_path, records, f"""
        const schema = {{ name: 'film', primaryKey: 'id', indexes: {json.dumps(INDEXES)}, fields: {{
          id: 'int', genre: 'str', year: lib.optional('int'), seen: 'bool',
          at: lib.optional('datetime'), rating: 'float' }} }};
        const ask = async (where, changes = {{}}) => {{
          const db = lib.openVideo(video, {json.dumps(options)});
          const found = await db.model({{ ...schema, ...changes }}).query(where);
          return [found.map((film) => film.id).sort((a, b) => a - b), db.records.size];
        }};
        return [await ask({{ genre: 'drama' }}), await ask({{ genre: 'Grüße 🎬', year: -(2n ** 70n) }}),
          await ask({{ year: 1993 }}), await ask({{ seen: true }}), await ask({{ year: null }}),
          await ask({{ at: '{AT.isoformat()}' }}), await ask({{ genre: 'none' }}),
          await ask({{ rating: 1 }}), await ask((film) => film.rating === 1), await ask(),
          await ask({{ genre: 'drama' }}, {{ indexes: ['genre'] }}),
          await caught(() => ask({{ nope: 1 }})), await caught(() => ask({{ year: '1993' }})),
          await caught(() => ask({{}}, {{ indexes: ['nope'] }})),
          await caught(() => ask({{ genre: 'none' }}, {{ version: 2 }}))];""",
               version=4, windows=40, tokens=tokens)
    everything = [-300, 0, 1, 2, 3, 4, 5]
    assert out == [[[0, 5], 2], [[-300], 1], [[3], 1], [[3], 1], [[0, 2, 4], 3], [[4], 1], [[], 0],
                   [[2], 7], [[2], 7], [everything, 7], [[0, 5], 7],
                   'usage', 'usage', 'usage', 'schema']
