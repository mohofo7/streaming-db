"""Field filters, hidden primary keys, and key rotation."""

import json
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional

import pytest

from streaming_db import crypto
from streaming_db.dataset import Dataset, StaleHead
from streaming_db.index import CapacityExceeded
from streaming_db.model import (
    DatasetBackend,
    DuplicatePrimaryKey,
    EncryptedRecord,
    InvalidModel,
    MissingRecord,
    ModelDatabase,
    ModelSchema,
    ModelStore,
    WrongKey,
    generate_key,
)
from tests.test_model_types import MemoryBackend


@dataclass(frozen=True)
class Film:
    id: int
    genre: str
    rating: Optional[float] = None


@dataclass(frozen=True)
class Actor:
    id: str
    name: str


FILMS = ModelSchema(Film, 'id', name='film')
ACTORS = ModelSchema(Actor, 'id', name='actor')
RECORDS = [Film(10, 'drama', 4.5), Film(2, 'drama'), Film(7, 'war', 3.0), Actor('ada', 'Ada')]


def _database(key, hide=False, backend=None, schemas=(FILMS, ACTORS)):
    return ModelDatabase(backend or MemoryBackend(), schemas, key=key, hide_keys=hide)


def _filled(key, hide=False):
    db = _database(key, hide)
    with db.session() as session:
        for record in RECORDS:
            session.create(record)
    return db


@pytest.mark.parametrize('hide', [None, False, True])
def test_query_filters_one_model(hide):
    films = _filled(None if hide is None else generate_key(), bool(hide)).store(Film)
    everything = films.query()
    assert everything == [RECORDS[0], RECORDS[1], RECORDS[2]]  # index order: '10' < '2' < '7'
    assert films.keys() == [10, 2, 7]
    assert films.query(genre='drama') == [RECORDS[0], RECORDS[1]]
    assert films.query(genre='drama', rating=None) == [RECORDS[1]]
    assert films.query(lambda film: (film.rating or 0) > 3) == [RECORDS[0]]
    assert films.query(lambda film: film.id < 9, genre='war') == [RECORDS[2]]
    assert films.query(genre='none') == []
    films.delete(10)
    assert films.query(genre='drama') == [RECORDS[1]]
    assert films.query(genre='drama', version=2) == [RECORDS[0], RECORDS[1]]


def test_hidden_keys_leave_no_trace_in_storage():
    key = generate_key()
    db = _filled(key, hide=True)
    # A long key: three letters like 'ada' also turn up by chance in random ciphertext.
    db.store(Actor).create(Actor('ada-lovelace', 'Ada'))
    stored = db.backend.records()
    assert len(stored) == 5 and all(crypto.is_hidden_key(name) for name in stored)
    raw = repr(stored)
    assert not any(word in raw for word in ('film', 'actor', 'ada-lovelace'))
    assert db.store(Actor).get('ada') == RECORDS[3]
    assert _filled(generate_key(), hide=True).backend.keys() != db.backend.keys()
    with pytest.raises(MissingRecord) as missing:
        db.store(Film).get(99)
    assert missing.value.args == (99,)
    with pytest.raises(DuplicatePrimaryKey) as duplicate:
        db.store(Film).create(RECORDS[0])
    assert duplicate.value.args == (10,)
    session = db.session()
    session.delete(Film, 99)
    with pytest.raises(MissingRecord) as missing:
        session.commit()
    assert missing.value.args == (99,)


def test_hidden_and_visible_keys_never_mix():
    key = generate_key()
    with pytest.raises(InvalidModel, match='needs an encryption key'):
        _database(None, hide=True)
    for made_hidden in (True, False):
        backend = _filled(key, made_hidden).backend
        before = len(backend.snapshots)
        other = _database(key, not made_hidden, backend)
        for attempt in (lambda: other.store(Film).create(Film(1, 'new')),  # noqa: B023
                        lambda: other.store(Film).delete(10),  # noqa: B023
                        lambda: other.session().put(Film(1, 'new')),  # noqa: B023
                        lambda: other.store(Film).keys(),  # noqa: B023
                        lambda: other.store(Film).query(),  # noqa: B023
                        lambda: other.rotate_key(generate_key())):  # noqa: B023
            with pytest.raises(InvalidModel, match='hide'):
                attempt()
        assert len(backend.snapshots) == before


@pytest.mark.parametrize('before', [None, False, True])
@pytest.mark.parametrize('after', [None, False, True])
def test_rotation_between_every_key_mode(before, after):
    old = None if before is None else generate_key()
    new = None if after is None else generate_key()
    db = _filled(old, bool(before))
    films = db.store(Film)
    assert db.rotate_key(new, hide_keys=bool(after)) == 3  # one version for all records
    assert films.query() == RECORDS[:3]
    assert _database(new, bool(after), db.backend).store(Actor).get('ada') == RECORDS[3]
    films.create(Film(1, 'late'))
    assert films.get(1) == Film(1, 'late')
    past = _database(old, bool(before), db.backend).store(Film)
    assert past.get(10, version=2) == RECORDS[0]  # history keeps the old key
    if old != new:
        with pytest.raises((WrongKey, EncryptedRecord, MissingRecord)):
            past.get(10)


def test_rotation_covers_unregistered_schemas_or_refuses():
    old, new = generate_key(), generate_key()
    visible = _filled(old).backend
    _database(old, backend=visible, schemas=[FILMS]).rotate_key(new)
    assert _database(new, backend=visible).store(Actor).get('ada') == RECORDS[3]

    hidden = _filled(old, hide=True).backend
    db = _database(old, True, hidden, [FILMS])
    with pytest.raises(InvalidModel, match='every schema'):
        db.rotate_key(new)
    assert len(hidden.snapshots) == 2
    assert db.store(Film).get(10) == RECORDS[0]  # a failed rotation keeps the old key


def test_failed_rotations_change_nothing():
    key = generate_key()
    db = _filled(key)
    wrong = _database(generate_key(), backend=db.backend)
    with pytest.raises(WrongKey):
        wrong.rotate_key(generate_key())
    with pytest.raises(InvalidModel):
        db.rotate_key(None, hide_keys=True)
    plain = _database(None)
    plain.store(Actor).create(Actor('a', 'x' * 4060))
    with pytest.raises(CapacityExceeded):
        plain.rotate_key(key)
    assert len(db.backend.snapshots) == 2 and len(plain.backend.snapshots) == 2
    empty = _database(key)
    assert empty.rotate_key(generate_key()) is None


def test_video_rotation_refuses_a_stale_handle_and_url_datasets(cover, tmp_path):
    key, new = generate_key(), generate_key()
    dataset = Dataset.create(tmp_path / 'films', cover)
    db = ModelDatabase.open(dataset, [FILMS], key=key)
    db.store(Film).create(RECORDS[0])
    stale = ModelDatabase.open(tmp_path / 'films', [FILMS], key=key)
    db.store(Film).create(RECORDS[1])
    with pytest.raises(StaleHead):
        stale.rotate_key(new)  # would have dropped the second film
    assert db.rotate_key(new, hide_keys=True) == 4
    reader = ModelStore.open(tmp_path / 'films', FILMS, key=new, hide_keys=True)
    assert reader.query(genre='drama') == RECORDS[:2]
    row = dataset.versions()[-1]
    sidecar = (tmp_path / 'films' / row['path'] / 'index.json').read_text()
    assert 'film' not in sidecar
    remote = Dataset(tmp_path / 'films', dataset._catalog, remote_base='http://127.0.0.1:9/')
    with pytest.raises(PermissionError):
        ModelDatabase(DatasetBackend(remote), [FILMS], key=new, hide_keys=True).rotate_key(key)


def test_cli_query_and_rotate(cover, tmp_path):
    (tmp_path / 'app.py').write_text(
        'from dataclasses import dataclass\n'
        'from typing import Optional\n'
        'from streaming_db.model import ModelSchema\n'
        '@dataclass\nclass Film:\n'
        '    id: int\n    genre: str\n    rating: Optional[float] = None\n'
        "FILMS = ModelSchema(Film, 'id', name='film')\n")
    (tmp_path / 'films.json').write_text(json.dumps([
        {'id': 1, 'genre': 'war', 'rating': 4.0}, {'id': 2, 'genre': '7', 'rating': None}]))
    Dataset.create(tmp_path / 'data', cover)

    def cli(*args, ok=True):
        result = subprocess.run([sys.executable, '-m', 'streaming_db', *args], cwd=tmp_path,
                                capture_output=True, text=True)
        assert (result.returncode == 0) is ok, result.stderr
        return json.loads(result.stdout) if ok else result.stderr

    def model(command, key, *args, **options):
        return cli('model', command, '--schema', 'app:FILMS', '--key-file', key, *args, **options)

    cli('keygen', 'old.key')
    cli('keygen', 'new.key')
    model('put', 'old.key', 'data', 'films.json')
    assert model('rotate-key', 'old.key', '--new-key-file', 'new.key', '--new-hide-keys',
                 'data') == {'version': 3}
    assert [r['id'] for r in model('query', 'new.key', '--hide-keys', '--where', 'genre=7',
                                   '--where', 'rating=null', 'data')] == [2]
    assert [r['id'] for r in model('query', 'new.key', '--hide-keys', '--where', 'rating=4',
                                   'data')] == [1]
    assert 'hide_keys' in model('list', 'new.key', 'data', ok=False)
    assert 'no field' in model('query', 'new.key', '--hide-keys', '--where', 'x=1', 'data',
                               ok=False)
