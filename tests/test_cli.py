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


def test_cli_loads_more_than_six_records(tmp_path):
    path = tmp_path / 'many-records.json'
    path.write_text(json.dumps({f'k{index:02}': base64.b64encode(b'x').decode()
                                for index in range(10)}))
    assert len(load_records(path)) == 10
