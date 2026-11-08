import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import corpus


@pytest.fixture
def specification():
    return {
        'schema_version': 1,
        'profile': {'width': 1280, 'height': 720, 'fps': 24, 'duration_seconds': 12},
        'sources': {
            'gray': {
                'kind': 'generated', 'title': 'Synthetic static gray',
                'url': 'urn:streaming-db:synthetic:gray-v1',
                'license': 'CC0-1.0', 'license_url': 'https://creativecommons.org/publicdomain/zero/1.0/',
                'attribution': 'streaming-db contributors; synthetic stress material',
                'generator': 'color=c=gray:s=1280x720:r=24:d=12',
                'sha256': hashlib.sha256(b'color=c=gray:s=1280x720:r=24:d=12').hexdigest(),
            },
        },
        'clips': [{'id': 'static-gray', 'source_id': 'gray', 'path': 'static-gray.mp4',
                   'category': 'synthetic-low-texture-static', 'start_seconds': 0,
                   'inspection': 'Generated uniform gray, not natural footage.'}],
    }


@pytest.mark.parametrize('field,value', [
    ('width', 640), ('height', 0), ('fps', 23.976), ('duration_seconds', -1),
    ('duration_seconds', 0), ('duration_seconds', 11), ('fps', True),
])
def test_invalid_profile_rejected_before_output(tmp_path, specification, field, value):
    specification['profile'][field] = value
    out = tmp_path / 'out'
    with pytest.raises(corpus.CorpusError):
        corpus.prepare_corpus(specification, {}, out)
    assert not out.exists()


@pytest.mark.parametrize('start', [-1, float('nan'), float('inf'), True, '0'])
def test_invalid_timing_rejected_before_output(tmp_path, specification, start):
    specification['clips'][0]['start_seconds'] = start
    with pytest.raises(corpus.CorpusError):
        corpus.prepare_corpus(specification, {}, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('change', ['duplicate-id', 'duplicate-path', 'escape', 'absolute',
                                   'manifest-collision', 'missing-source', 'bad-hash',
                                   'missing-license', 'unapproved-generator'])
def test_invalid_manifest_rejected_before_output(tmp_path, specification, change):
    clip = specification['clips'][0]
    if change in ('duplicate-id', 'duplicate-path'):
        other = copy.deepcopy(clip)
        other['path' if change == 'duplicate-id' else 'id'] = (
            'another.mp4' if change == 'duplicate-id' else 'another')
        specification['clips'].append(other)
    elif change in ('escape', 'absolute', 'manifest-collision'):
        clip['path'] = {'escape': '../escape.mp4', 'absolute': '/escape.mp4',
                        'manifest-collision': 'manifest.json'}[change]
    elif change == 'missing-source':
        clip['source_id'] = 'absent'
    elif change == 'bad-hash':
        specification['sources']['gray']['sha256'] = 'z' * 64
    elif change == 'missing-license':
        del specification['sources']['gray']['license']
    else:
        specification['sources']['gray']['generator'] = 'movie=https://example.com/file'
    with pytest.raises(corpus.CorpusError):
        corpus.prepare_corpus(specification, {}, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def file_spec(specification, source):
    spec = copy.deepcopy(specification)
    spec['sources']['gray'].update(kind='file', sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    del spec['sources']['gray']['generator']
    return spec


def test_hash_mismatch_checked_for_all_sources_before_generation(tmp_path, specification):
    source = tmp_path / 'source.mov'
    source.write_bytes(b'not a video')
    spec = file_spec(specification, source)
    spec['sources']['gray']['sha256'] = '0' * 64
    # The first clip is generated; a later bad source must prevent even that output.
    spec['sources']['generated'] = specification['sources']['gray']
    first = dict(specification['clips'][0], id='first', path='first.mp4', source_id='generated')
    spec['clips'].insert(0, first)
    with pytest.raises(corpus.CorpusError, match='hash'):
        corpus.prepare_corpus(spec, {'gray': source}, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_existing_output_never_overwritten(tmp_path, specification):
    out = tmp_path / 'out'
    out.mkdir()
    sentinel = out / 'keep.txt'
    sentinel.write_text('keep')
    with pytest.raises(corpus.CorpusError):
        corpus.prepare_corpus(specification, {}, out)
    assert sentinel.read_text() == 'keep'
    assert list(out.iterdir()) == [sentinel]


@pytest.mark.parametrize('provided', [{}, {'gray': 'https://example.com/source.mov'}])
def test_only_explicit_local_sources_accepted(tmp_path, specification, provided):
    source = tmp_path / 'source.mov'
    source.write_bytes(b'source')
    with pytest.raises(corpus.CorpusError):
        corpus.prepare_corpus(file_spec(specification, source), provided, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_source_too_short_rejected_before_output(tmp_path, specification, cover):
    spec = file_spec(specification, cover)
    spec['clips'][0]['start_seconds'] = 10
    with pytest.raises(corpus.CorpusError, match='duration|short|beyond'):
        corpus.prepare_corpus(spec, {'gray': cover}, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_local_excerpt_and_generated_cover_are_reproducible(tmp_path, specification, cover):
    spec = file_spec(specification, cover)
    spec['sources']['synthetic'] = specification['sources']['gray']
    spec['clips'].append(dict(specification['clips'][0], id='synthetic', path='synthetic.mp4',
                              source_id='synthetic'))
    first = corpus.prepare_corpus(spec, {'gray': cover}, tmp_path / 'first')
    second = corpus.prepare_corpus(spec, {'gray': cover}, tmp_path / 'second')
    assert first['status'] == 'prepared'
    assert first['schema_version'] == 1
    assert first['toolchain']['ffmpeg_version'].startswith('ffmpeg version')
    assert first['toolchain']['ffprobe_version'].startswith('ffprobe version')
    assert json.loads((tmp_path / 'first/manifest.json').read_text()) == first
    assert len(first['clips']) == 2
    for a, b in zip(first['clips'], second['clips']):
        path = tmp_path / 'first' / a['path']
        assert not Path(a['path']).is_absolute()
        assert a['prepared_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert a['prepared_sha256'] == b['prepared_sha256']
        assert a['source_sha256'] == spec['sources'][a['source_id']]['sha256']
        assert a['probe']['width'] == 1280 and a['probe']['height'] == 720
        assert a['probe']['avg_frame_rate'] == '24/1'
        assert a['probe']['nb_read_frames'] == '288'
        assert float(a['probe']['duration']) == 12
        assert a['command'][0] == 'ffmpeg' and str(path) == a['command'][-1]


def test_cli_rejects_invalid_manifest_as_failed(tmp_path):
    spec = tmp_path / 'invalid.json'
    spec.write_text('{}')
    result = subprocess.run([sys.executable, 'scripts/corpus.py', '--manifest', str(spec),
                             '--output', str(tmp_path / 'out')], capture_output=True, text=True)
    assert result.returncode != 0
    assert json.loads(result.stderr)['status'] == 'failed'
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('failure,status', [('exit', 'failed'), ('timeout', 'timed_out')])
def test_failed_preparation_removes_partial_output(tmp_path, specification, monkeypatch,
                                                  failure, status):
    real_run = subprocess.run

    def interrupt(command, **kwargs):
        if command[0] == 'ffmpeg' and '-n' in command:
            Path(command[-1]).write_bytes(b'partial')
            if failure == 'timeout':
                raise subprocess.TimeoutExpired(command, 120)
            return subprocess.CompletedProcess(command, 1, '', 'encoding failed')
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, 'run', interrupt)
    with pytest.raises(corpus.PreparationError) as error:
        corpus.prepare_corpus(specification, {}, tmp_path / 'out')
    assert error.value.status == status
    assert not (tmp_path / 'out').exists()


def test_missing_tool_is_unsupported_not_success(tmp_path, specification, monkeypatch):
    monkeypatch.setenv('PATH', str(tmp_path))
    with pytest.raises(corpus.PreparationError) as error:
        corpus.prepare_corpus(specification, {}, tmp_path / 'out')
    assert error.value.status == 'unsupported'
    assert not (tmp_path / 'out').exists()


def test_repository_manifest_validates():
    specification = json.loads(Path('scripts/corpus.json').read_text())
    corpus.validate_manifest(specification)
    assert len(specification['clips']) == 4
