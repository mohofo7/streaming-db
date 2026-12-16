import base64
import os
import subprocess
import sys
from dataclasses import dataclass

import pytest

from streaming_db import crypto
from streaming_db.index import CapacityExceeded
from streaming_db.model import (
    CorruptMedia, EncryptedRecord, InvalidKey, ModelDatabase, ModelSchema, ModelStore, WrongKey,
    generate_key,
)
from tests.test_model_types import MemoryBackend


@dataclass(frozen=True)
class Note:
    id: str
    body: str


NOTES = ModelSchema(Note, 'id', name='note')


def _store(backend, key):
    return ModelDatabase(backend, [NOTES], key=key).store(Note)


def test_stored_bytes_are_ciphertext_and_round_trip():
    backend, key = MemoryBackend(), generate_key()
    store = _store(backend, key)
    store.create(Note('n1', 'secret meeting at noon'))
    stored = backend.get('note:n1')
    assert stored.startswith(b'SDBE\x01') and b'secret' not in stored
    assert len(stored) == len(NOTES.encode(Note('n1', 'secret meeting at noon'))) + crypto.OVERHEAD
    assert store.get('n1').body == 'secret meeting at noon'
    key_, data = store._encode(Note('n1', 'moved to one'))
    backend.apply({key_: data}, (), (), (key_,))
    assert store.get('n1').body == 'moved to one'
    assert store.get('n1', version=2).body == 'secret meeting at noon'
    assert store.keys() == ['n1']  # primary keys are not encrypted


def test_no_key_wrong_key_and_plaintext_mismatch_fail_clearly():
    backend, key = MemoryBackend(), generate_key()
    _store(backend, key).create(Note('n1', 'x'))
    with pytest.raises(EncryptedRecord, match='its key'):
        _store(backend, None).get('n1')
    with pytest.raises(WrongKey):
        _store(backend, generate_key()).get('n1')
    plain = MemoryBackend()
    _store(plain, None).create(Note('n1', 'x'))
    with pytest.raises(EncryptedRecord, match='not encrypted'):
        _store(plain, key).get('n1')


def test_tampered_or_moved_ciphertext_is_rejected():
    backend, key = MemoryBackend(), generate_key()
    store = _store(backend, key)
    store.create(Note('a', 'alpha'))
    store.create(Note('b', 'beta'))
    sealed = backend.get('note:a')
    flipped = sealed[:-1] + bytes([sealed[-1] ^ 1])
    backend.snapshots.append({'note:a': flipped, 'note:b': sealed})
    with pytest.raises(WrongKey):
        store.get('a')
    with pytest.raises(WrongKey):  # a's ciphertext copied under b's key
        store.get('b')
    backend.snapshots.append({'note:a': sealed[:10]})
    with pytest.raises(CorruptMedia):
        store.get('a')


def test_keys_are_validated_and_budget_includes_overhead():
    for bad in (b'short', 'x' * 32, bytearray(32)):
        with pytest.raises(InvalidKey):
            ModelStore(NOTES, MemoryBackend(), key=bad)
    with pytest.raises(TypeError):
        ModelStore(NOTES, MemoryBackend())  # the key choice is never implicit
    store = _store(MemoryBackend(), generate_key())
    header = len(NOTES.encode(Note('n', '')))
    fits = 4096 - crypto.OVERHEAD - header  # header already holds the body's length prefix
    store.create(Note('n', 'x' * fits))
    with pytest.raises(CapacityExceeded):
        store.create(Note('m', 'x' * (fits + 1)))
    with pytest.raises(InvalidKey):
        crypto.parse_key('not base64!')
    assert crypto.parse_key(base64.b64encode(b'k' * 32).decode() + '\n') == b'k' * 32


def test_cli_keygen_and_key_sources(tmp_path):
    def cli(*args, env=None):
        return subprocess.run([sys.executable, '-m', 'streaming_db', *map(str, args)],
                              capture_output=True, text=True, env=env, cwd=tmp_path)

    key_file = tmp_path / 'db.key'
    assert cli('keygen', key_file).returncode == 0
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert len(crypto.parse_key(key_file.read_text())) == 32
    again = cli('keygen', key_file)
    assert again.returncode == 1 and 'exists' in again.stderr
    env = {**os.environ, 'STREAMING_DB_KEY': key_file.read_text()}
    for args, environment in [((), None), (('--key-file', key_file), env),
                              (('--no-encryption', '--key-file', key_file), None)]:
        result = cli('model', 'list', '--schema', 'x:Y', *args, tmp_path, env=environment)
        assert result.returncode == 1
        assert 'exactly one of --key-file' in result.stderr
