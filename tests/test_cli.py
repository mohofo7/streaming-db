import base64
import json
import subprocess
import sys

from streaming_db.__main__ import load_records


def run(*args):
    return subprocess.run([sys.executable, '-m', 'streaming_db', *map(str, args)],
                          capture_output=True, timeout=60)


def test_help_and_invalid_inputs_do_not_traceback(tmp_path):
    assert run('--help').returncode == 0
    path = tmp_path / 'records.json'
    path.write_text('{"a":"not base64"}')
    result = run('encode', '--cover', tmp_path / 'missing.mp4', '--records', path,
                 '--output', tmp_path / 'out')
    assert result.returncode != 0
    assert b'Traceback' not in result.stderr
    assert not (tmp_path / 'out').exists()


def test_cli_encode_get_and_verify_binary_values(cover, tmp_path):
    records = tmp_path / 'records.json'
    records.write_text(json.dumps({'id:42': base64.b64encode(b'hello\0\xff').decode()}))
    folder = tmp_path / 'out'
    result = run('encode', '--cover', cover, '--records', records, '--output', folder)
    assert result.returncode == 0, result.stderr
    manifest = folder / 'video.m3u8'
    result = run('get', manifest, 'id:42', '--mode', 'embedded')
    assert result.returncode == 0, result.stderr
    assert result.stdout == b'hello\0\xff'
    assert json.loads(result.stderr)['frames_decoded'] > 0
    result = run('verify', manifest, '--records', records)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['verified'] == 1
    output = tmp_path / 'value.bin'
    output.write_bytes(b'keep')
    result = run('get', manifest, 'id:42', '--output', output)
    assert result.returncode != 0
    assert output.read_bytes() == b'keep'


def test_cli_encode_for_lower_renditions(cover, tmp_path):
    records = tmp_path / 'records.json'
    records.write_text(json.dumps({'k': base64.b64encode(b'360p').decode()}))
    folder = tmp_path / 'out'
    result = run('encode', '--cover', cover, '--records', records, '--output', folder,
                 '--renditions', '360,480,720')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['profile'] == 'dct-rend-v1'
    assert json.loads((folder / 'index.json').read_text())['profile'] == 'dct-rend-v1'
    result = run('get', folder / 'video.m3u8', 'k', '--mode', 'embedded', '--rendition', '720')
    assert result.returncode == 0, result.stderr
    assert result.stdout == b'360p'


def test_cli_loads_more_than_six_records(tmp_path):
    path = tmp_path / 'many-records.json'
    path.write_text(json.dumps({f'k{index:02}': base64.b64encode(b'x').decode()
                                for index in range(10)}))
    assert len(load_records(path)) == 10


SCHEMA_MODULE = '''
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from streaming_db.model import ModelSchema


@dataclass(frozen=True)
class Note:
    id: int
    text: str
    raw: bytes
    when: Optional[datetime]


@dataclass(frozen=True)
class Tag:
    id: str


SCHEMAS = [ModelSchema(Note, 'id', name='note'), ModelSchema(Tag, 'id', name='tag')]
'''


def test_cli_model_put_get_list(cover, tmp_path):
    from streaming_db.dataset import Dataset

    (tmp_path / 'cli_schemas.py').write_text(SCHEMA_MODULE)
    folder = tmp_path / 'data'
    Dataset.create(folder, cover, mode='embedded')
    records = tmp_path / 'notes.json'
    records.write_text(json.dumps([
        {'id': 1, 'text': 'héllo', 'raw': 'AP8=', 'when': '2026-12-15T08:00:00+00:00'},
        {'id': 2, 'text': '', 'raw': '', 'when': None},
    ]))

    def model(*args):
        return subprocess.run(
            [sys.executable, '-m', 'streaming_db', 'model', *map(str, args)],
            capture_output=True, timeout=120, cwd=tmp_path)

    key = tmp_path / 'data.key'
    assert subprocess.run([sys.executable, '-m', 'streaming_db', 'keygen', key]).returncode == 0
    spec = ('--schema', 'cli_schemas:SCHEMAS', '--model', 'note', '--key-file', key)
    result = model('put', *spec, folder, records)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'version': 2, 'records': 2}
    result = model('get', *spec, folder, '1')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == json.loads(records.read_text())[0]
    result = model('list', *spec, folder)
    assert json.loads(result.stdout) == [1, 2]
    result = model('list', '--schema', 'cli_schemas:SCHEMAS', '--model', 'tag', '--no-encryption',
                   folder)
    assert json.loads(result.stdout) == []
    result = model('list', *spec, folder, '--version', '1')
    assert json.loads(result.stdout) == []
    plain = ('--schema', 'cli_schemas:SCHEMAS', '--model', 'note', '--no-encryption')
    result = model('get', *plain, folder, '1')
    assert result.returncode == 1 and b'Record is encrypted' in result.stderr

    for args in (('get', *spec, folder, '3'), ('get', *spec, folder, 'x'),
                 ('list', '--schema', 'cli_schemas:SCHEMAS', '--key-file', key, folder),
                 ('list', '--schema', 'cli_schemas:MISSING', '--key-file', key, folder),
                 ('list', '--schema', 'no_such_module:X', '--key-file', key, folder),
                 ('list', *spec[:4], folder)):
        result = model(*args)
        assert result.returncode == 1, args
        assert b'Traceback' not in result.stderr
