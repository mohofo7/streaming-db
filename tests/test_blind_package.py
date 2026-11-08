import csv
import hashlib
import json
import shutil
import subprocess
import sys

import pytest

from scripts import blind_package as blind

FPS = 8
SECONDS = 4
SIZE = (320, 180)
ATTRIBUTION = 'Synthetic fixture (c) Example Attribution Holder, CC-BY-4.0'


def _encode(output, source, container, audio=False):
    output.mkdir(parents=True)
    argv = ['ffmpeg', '-v', 'error', '-y', '-threads', '1', '-f', 'lavfi', '-i',
            f'testsrc2=size={SIZE[0]}x{SIZE[1]}:rate={FPS}:duration={SECONDS}{source}']
    if audio:
        argv += ['-f', 'lavfi', '-i', f'sine=frequency=440:duration={SECONDS}', '-c:a', 'aac']
    argv += ['-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '18', '-g', str(FPS),
             '-sc_threshold', '0', '-pix_fmt', 'yuv420p']
    if container == 'hls':
        media = output / 'video.m3u8'
        argv += ['-f', 'hls', '-hls_time', '1', '-hls_playlist_type', 'vod',
                 '-hls_flags', 'independent_segments', '-hls_segment_filename',
                 str(output / 'seg-%06d.ts'), str(media)]
    else:
        media = output / 'video.mkv'
        argv += ['-f', 'matroska', str(media)]
    subprocess.run(argv, check=True, timeout=60)
    return media


@pytest.fixture(scope='session')
def media_root(tmp_path_factory):
    root = tmp_path_factory.mktemp('bench')
    clean, marked = '', ',drawbox=x=40:y=40:w=60:h=60:color=white:t=fill'
    _encode(root / 'clean-baseline', clean, 'hls', audio=True)
    _encode(root / 'baseline', marked, 'hls', audio=True)
    _encode(root / 'clean-vp9', clean, 'mkv')
    _encode(root / 'vp9', marked, 'mkv')
    _encode(root / 'half', f'{marked},scale=160:90', 'hls')
    return root


def _pair(slot, case='baseline', transport='hls', clean=None, marked=None, clip='synthclipx'):
    suffix = 'm3u8' if transport == 'hls' else 'mkv'
    return {'id': f'{clip}-{case}-{slot}', 'clip_id': clip, 'case_id': case,
            'clean': clean or f'clean-{case}/video.{suffix}',
            'marked': marked or f'{case}/video.{suffix}', 'start_seconds': slot,
            'duration_seconds': 1, 'transport': transport, 'attribution': ATTRIBUTION}


def _workspace(media_root, tmp_path, pairs):
    root = tmp_path / 'bench'
    shutil.copytree(media_root, root)
    path = root / 'pairs.json'
    path.write_text(json.dumps({'schema_version': 1, 'pairs': pairs}))
    return path


def _decode(path, start_frame=None, frames=None):
    vf = ['settb=expr=1/8', 'setpts=N']
    if start_frame is not None:
        vf.append(f'trim=start_frame={start_frame}:end_frame={start_frame + frames}')
    return subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-map', '0:v:0',
                           '-vf', ','.join(vf), '-vsync', 'passthrough', '-f', 'rawvideo',
                           '-pix_fmt', 'yuv420p', 'pipe:1'],
                          check=True, capture_output=True, timeout=60).stdout


def _probe(path):
    return json.loads(subprocess.run(
        ['ffprobe', '-v', 'error', '-count_frames', '-show_entries',
         'stream=codec_type,width,height,nb_read_frames:format=duration', '-of', 'json',
         str(path)], check=True, capture_output=True, timeout=60).stdout)


def _fake_pairs(count, cases=('baseline',)):
    return [dict(_pair(i, case=case), id=f'{case}-p{i}') for case in cases for i in range(count)]


def test_assignment_is_seeded_and_deterministic():
    pairs = _fake_pairs(9)
    first = blind.assign_trials(pairs, seed=7, controls=3)
    assert first == blind.assign_trials(pairs, seed=7, controls=3)
    assert first != blind.assign_trials(pairs, seed=8, controls=3)
    assert [t['trial'] for t in first] == [f'trial-{i:03d}' for i in range(1, 13)]


@pytest.mark.parametrize('count', [1, 2, 7, 10])
def test_marked_side_is_counterbalanced(count):
    for seed in range(20):
        trials = blind.assign_trials(_fake_pairs(count), seed=seed, controls=0)
        sides = [t['marked_side'] for t in trials]
        assert abs(sides.count('a') - sides.count('b')) <= 1
        assert sorted(t['pair']['id'] for t in trials) == sorted(
            f'baseline-p{i}' for i in range(count))
    orders = {tuple(t['marked_side'] for t in blind.assign_trials(_fake_pairs(2), seed, 0))
              for seed in range(20)}
    assert orders == {('a', 'b'), ('b', 'a')}


def test_marked_side_is_balanced_within_each_case():
    cases = ('baseline', 'crf18', 'crf23')
    for seed in range(200):
        trials = blind.assign_trials(_fake_pairs(7, cases), seed=seed, controls=3)
        for case in cases:
            sides = [t['marked_side'] for t in trials
                     if not t['control'] and t['pair']['case_id'] == case]
            assert len(sides) == 7 and abs(sides.count('a') - sides.count('b')) == 1


def test_controls_are_clean_clean_and_interleaved():
    pairs = _fake_pairs(6)
    trials = blind.assign_trials(pairs, seed=3, controls=4)
    controls = [t for t in trials if t['control']]
    assert len(controls) == 4 and len(trials) == 10
    assert all(t['marked_side'] is None for t in controls)
    assert len({t['pair']['id'] for t in controls}) == 4
    positions = {seed: [t['control'] for t in blind.assign_trials(pairs, seed, 4)]
                 for seed in range(10)}
    assert len({tuple(p) for p in positions.values()}) > 1
    assert blind.default_controls(6) == 2 and blind.default_controls(1) == 1


def test_export_writes_exact_windows_with_neutral_names(media_root, tmp_path):
    pairs_path = _workspace(media_root, tmp_path, [_pair(1), _pair(2), _pair(3)])
    out = tmp_path / 'package'
    key = blind.export(pairs_path, out, seed=11, controls=1, timeout=60)
    participant = out / 'participant'
    names = sorted(p.name for p in participant.iterdir())
    assert names == ['ATTRIBUTION.md', 'INSTRUCTIONS.md', 'responses.csv'] + sorted(
        f'trial-{i:03d}-{s}.mkv' for i in range(1, 5) for s in ('a', 'b', 'ref'))
    for trial in key['trials']:
        start = round(trial['start_seconds'] * FPS)
        root = pairs_path.parent
        clean = _decode(root / trial['clean'], start, FPS)
        marked = _decode(root / trial['marked'], start, FPS)
        assert clean != marked
        assert trial['sources']['ref'] == 'clean'
        for side in ('ref', 'a', 'b'):
            media = participant / f'{trial["trial"]}-{side}.mkv'
            probe = _probe(media)
            assert [s['codec_type'] for s in probe['streams']] == ['video']
            stream = probe['streams'][0]
            assert (stream['width'], stream['height']) == SIZE
            assert int(stream['nb_read_frames']) == FPS
            assert float(probe['format']['duration']) == pytest.approx(1, abs=0.5 / FPS)
            expected = marked if side == trial['marked_side'] else clean
            assert _decode(media) == expected, (trial['trial'], side)


def test_participant_package_contains_no_attribution_or_key(media_root, tmp_path):
    pairs_path = _workspace(media_root, tmp_path,
                            [_pair(0), _pair(2), _pair(1, transport='offline_matroska',
                                                       case='vp9')])
    out = tmp_path / 'package'
    blind.export(pairs_path, out, seed=5, controls=1, include_offline=True, timeout=60)
    participant = out / 'participant'
    forbidden = [b'synthclipx', b'baseline', b'vp9', b'offline', b'Attribution', b'CC-BY',
                 b'seed', b'marked', b'clean', b'control', b'pairs.json', b'.m3u8',
                 str(tmp_path).encode()]
    credits = (participant / 'ATTRIBUTION.md').read_text()
    assert ATTRIBUTION in credits and 'synthclipx' not in credits
    for path in participant.rglob('*'):
        if path.name == 'ATTRIBUTION.md':
            continue
        data = path.read_bytes()
        # Binary media: case-sensitive so random bitstream bytes are not false matches.
        text = path.suffix != '.mkv'
        for token in forbidden:
            haystack, needle = (data.lower(), token.lower()) if text else (data, token)
            assert needle not in haystack, (path.name, token)
    assert not list(participant.rglob('*.json'))
    rows = list(csv.DictReader((participant / 'responses.csv').open()))
    assert [r['trial'] for r in rows] == ['trial-001', 'trial-002', 'trial-003', 'trial-004']
    assert all(r['which_differs'] == '' and r['confidence'] == '' for r in rows)
    assert list(rows[0]) == ['trial', 'which_differs', 'confidence']
    assert ((participant / 'INSTRUCTIONS.md').read_text()
            == blind.PARTICIPANT_INSTRUCTIONS.read_text())


def test_evaluator_key_records_assignment_seed_hash_and_attribution(media_root, tmp_path):
    pairs_path = _workspace(media_root, tmp_path, [_pair(0), _pair(1)])
    out = tmp_path / 'package'
    blind.export(pairs_path, out, seed=42, controls=1, timeout=60)
    key = json.loads((out / 'evaluator' / 'key.json').read_text())
    assert not (out / 'participant' / 'evaluator').exists()
    assert key['seed'] == 42
    assert key['pairs_sha256'] == hashlib.sha256(pairs_path.read_bytes()).hexdigest()
    assert key['attributions'] == [{'clip_id': 'synthclipx', 'attribution': ATTRIBUTION}]
    assert key['participant_responses'] == 'not collected'
    assert key['design'].startswith('labelled-reference 2AFC')
    assert key['test_trials_per_case'] == {'baseline': 2}
    trials = {t['trial']: t for t in key['trials']}
    assert len(trials) == 3
    for trial in trials.values():
        assert {'pair_id', 'clip_id', 'case_id', 'transport', 'marked_side', 'control',
                'offline', 'start_seconds', 'files'} <= set(trial)
        for side in ('ref', 'a', 'b'):
            media = out / 'participant' / trial['files'][side]['name']
            assert trial['files'][side]['sha256'] == hashlib.sha256(media.read_bytes()).hexdigest()
    assert sum(t['control'] for t in trials.values()) == 1


def test_refuses_to_overwrite_existing_output(media_root, tmp_path):
    pairs_path = _workspace(media_root, tmp_path, [_pair(0)])
    out = tmp_path / 'package'
    out.mkdir()
    (out / 'keep.txt').write_text('mine')
    with pytest.raises(FileExistsError):
        blind.export(pairs_path, out, seed=1, timeout=60)
    assert [p.name for p in out.iterdir()] == ['keep.txt']


@pytest.mark.parametrize('field, value', [
    ('clean', '../outside/video.m3u8'), ('marked', '/tmp/video.m3u8')])
def test_rejects_pair_paths_escaping_pairs_directory(media_root, tmp_path, field, value):
    pairs_path = _workspace(media_root, tmp_path, [dict(_pair(0), **{field: value})])
    with pytest.raises(ValueError, match='escapes'):
        blind.export(pairs_path, tmp_path / 'package', seed=1, timeout=60)
    assert not (tmp_path / 'package').exists()


def test_rejects_playlist_segment_escaping_pairs_directory(media_root, tmp_path):
    pairs_path = _workspace(media_root, tmp_path, [_pair(0)])
    playlist = pairs_path.parent / 'baseline' / 'video.m3u8'
    playlist.write_text(playlist.read_text().replace('seg-000000.ts', '../../seg-000000.ts'))
    with pytest.raises(ValueError, match='escapes'):
        blind.export(pairs_path, tmp_path / 'package', seed=1, timeout=60)
    assert not (tmp_path / 'package').exists()


@pytest.mark.parametrize('playlist', [
    '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nvariant/index.m3u8\n',
    '#EXTM3U\n#EXTINF:1,\nvariant/index.m3u8\n'])
def test_rejects_master_and_nested_playlists(media_root, tmp_path, playlist):
    pairs_path = _workspace(media_root, tmp_path, [_pair(0)])
    root = pairs_path.parent
    (root / 'baseline' / 'variant').mkdir()
    # The nested variant is a valid file whose segment escapes the pairs directory.
    (root / 'baseline' / 'variant' / 'index.m3u8').write_text(
        '#EXTM3U\n#EXTINF:1,\n../../../outside.ts\n#EXT-X-ENDLIST\n')
    (tmp_path / 'outside.ts').write_bytes(b'')
    (root / 'baseline' / 'video.m3u8').write_text(playlist)
    with pytest.raises(ValueError, match='master/nested playlist'):
        blind.export(pairs_path, tmp_path / 'package', seed=1, timeout=60)
    assert not (tmp_path / 'package').exists()


def test_rejects_identical_clean_and_marked(media_root, tmp_path):
    pairs_path = _workspace(media_root, tmp_path,
                            [_pair(0, marked='clean-baseline/../clean-baseline/video.m3u8')])
    with pytest.raises(ValueError, match='same file'):
        blind.export(pairs_path, tmp_path / 'package', seed=1, timeout=60)
    assert not (tmp_path / 'package').exists()


@pytest.mark.parametrize('window', [{'start_seconds': 0.3}, {'duration_seconds': 0.9}])
def test_rejects_windows_that_are_not_whole_frames(media_root, tmp_path, window):
    pairs_path = _workspace(media_root, tmp_path, [dict(_pair(0), **window)])
    with pytest.raises(ValueError, match='whole frames'):
        blind.export(pairs_path, tmp_path / 'package', seed=1, timeout=60)
    assert not (tmp_path / 'package').exists()


@pytest.mark.parametrize('content', [
    None, '{not json', '{"schema_version": 1, "pairs": ["p"]}',
    json.dumps({'schema_version': 1, 'pairs': [dict(_pair(0), start_seconds='0')]}),
    json.dumps({'schema_version': 1, 'pairs': [dict(_pair(0), start_seconds=True)]}),
    json.dumps({'schema_version': 1, 'pairs': [dict(_pair(0), clean=7)]})])
def test_cli_reports_malformed_pairs_json(tmp_path, content):
    pairs_path = tmp_path / 'pairs.json'
    if content is not None:
        pairs_path.write_text(content)
    out = tmp_path / 'package'
    result = subprocess.run([sys.executable, '-m', 'scripts.blind_package', '--pairs',
                             str(pairs_path), '--output', str(out), '--seed', '1'],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 2, result.stderr
    assert result.stderr.startswith('error: ') and 'Traceback' not in result.stderr
    assert not out.exists()


def test_offline_pairs_are_excluded_by_default_and_flagged_when_included(media_root, tmp_path):
    offline = _pair(1, case='vp9', transport='offline_matroska')
    pairs_path = _workspace(media_root, tmp_path, [_pair(0), offline])
    default = blind.export(pairs_path, tmp_path / 'default', seed=2, controls=0, timeout=60)
    assert [t['transport'] for t in default['trials']] == ['hls']
    assert default['excluded_offline_pair_ids'] == [offline['id']]
    included = blind.export(pairs_path, tmp_path / 'included', seed=2, controls=0,
                            include_offline=True, timeout=60)
    flags = {t['pair_id']: t['offline'] for t in included['trials']}
    assert flags == {_pair(0)['id']: False, offline['id']: True}


def test_only_offline_pairs_without_flag_is_an_error(media_root, tmp_path):
    pairs_path = _workspace(media_root, tmp_path,
                            [_pair(1, case='vp9', transport='offline_matroska')])
    with pytest.raises(ValueError, match='include-offline'):
        blind.export(pairs_path, tmp_path / 'package', seed=1, timeout=60)


def test_missing_media_fails_before_output(media_root, tmp_path):
    pairs_path = _workspace(media_root, tmp_path, [_pair(0, marked='absent/video.m3u8')])
    with pytest.raises(ValueError, match='Missing media'):
        blind.export(pairs_path, tmp_path / 'package', seed=1, timeout=60)
    assert not (tmp_path / 'package').exists()


def test_mismatched_resolution_fails_and_removes_output(media_root, tmp_path):
    pairs_path = _workspace(media_root, tmp_path, [_pair(0, marked='half/video.m3u8')])
    out = tmp_path / 'package'
    with pytest.raises(ValueError, match='mismatch'):
        blind.export(pairs_path, out, seed=1, timeout=60)
    assert not out.exists()


def test_window_outside_media_fails_on_frame_count(media_root, tmp_path):
    pairs_path = _workspace(media_root, tmp_path, [_pair(SECONDS + 2)])
    out = tmp_path / 'package'
    argv = ['--pairs', str(pairs_path), '--output', str(out), '--seed', '1', '--timeout', '60']
    with pytest.raises(ValueError, match='frame count'):
        blind.export(pairs_path, out, seed=1, timeout=60)
    assert not out.exists()
    pairs_path.write_text(json.dumps({'schema_version': 1, 'pairs': [_pair(0)]}))
    assert blind.main(argv) == 0
    assert (out / 'evaluator' / 'key.json').is_file()


def test_cli_selects_explicit_pair_ids(media_root, tmp_path, capsys):
    pairs_path = _workspace(media_root, tmp_path, [_pair(0), _pair(1), _pair(2)])
    out = tmp_path / 'package'
    assert blind.main(['--pairs', str(pairs_path), '--output', str(out), '--seed', '9',
                       '--controls', '0', '--pair-id', _pair(2)['id'], '--timeout', '60']) == 0
    key = json.loads((out / 'evaluator' / 'key.json').read_text())
    assert [t['pair_id'] for t in key['trials']] == [_pair(2)['id']]
    assert key['selected_pair_ids'] == [_pair(2)['id']]
    assert 'evaluator' in capsys.readouterr().out
    with pytest.raises(ValueError, match='Unknown pair id'):
        blind.export(pairs_path, tmp_path / 'other', seed=1, pair_ids=['nope'], timeout=60)
