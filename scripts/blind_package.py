"""Blinded clean/marked trial package exporter; never creates participant responses."""

import argparse
import csv
import hashlib
import json
import math
import platform
import random
import shutil
import subprocess
import sys
from collections import Counter
from fractions import Fraction
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.benchmark_metrics import MissingTool, command, save_json  # noqa: E402

PARTICIPANT_INSTRUCTIONS = Path(__file__).resolve().parents[1] / 'docs' / \
    'visual-assessment-participant.md'
TRANSPORTS = {'hls': '.m3u8', 'offline_matroska': '.mkv'}
TEXT_FIELDS = ('id', 'clip_id', 'case_id', 'clean', 'marked', 'transport', 'attribution')
WINDOW_FIELDS = ('start_seconds', 'duration_seconds')
FIELDS = TEXT_FIELDS + WINDOW_FIELDS
DESIGN = ('labelled-reference 2AFC: ref is always the clean window; on test trials one of a/b '
          'is marked and the other clean; on controls ref, a and b are all clean')


def _sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _inside(root, base, value):
    local = (base / value).resolve()
    if Path(value).is_absolute() or '://' in value or not local.is_relative_to(root):
        raise ValueError(f'Media path escapes pairs directory: {value}')
    return local


def _check_media(root, media):
    if not media.is_file():
        raise ValueError(f'Missing media: {media.relative_to(root)}')
    if media.suffix != '.m3u8':
        return
    for line in media.read_text().splitlines():
        line = line.strip()
        if 'STREAM-INF' in line or (not line.startswith('#') and '.m3u8' in line.lower()):
            raise ValueError(f'Unsupported master/nested playlist in {media.relative_to(root)}; '
                             'pairs must reference media playlists of segments')
        if 'URI=' in line:
            raise ValueError(f'Unsupported playlist URI tag in {media.relative_to(root)}')
        if line and not line.startswith('#'):
            if not _inside(root, media.parent, line).is_file():
                raise ValueError(f'Missing media: segment {line} of {media.relative_to(root)}')


def load_pairs(path, include_offline=False, pair_ids=None):
    """Validate pairs.json and return (selected pairs, excluded offline ids, sha256, root)."""
    try:
        raw = path.read_bytes()
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ValueError(f'Cannot read pairs file {path}: {exc}') from exc
    if not isinstance(data, dict) or data.get('schema_version') != 1 \
            or not isinstance(data.get('pairs'), list):
        raise ValueError('Expected pairs.json schema_version 1 with a pairs list')
    pairs = data['pairs']
    for pair in pairs:
        if not isinstance(pair, dict):
            raise ValueError(f'Pair entry is not an object: {pair!r}')
        missing = [field for field in FIELDS if field not in pair]
        if missing:
            raise ValueError(f'Pair {pair.get("id")} lacks {missing}')
        if any(not isinstance(pair[field], str) for field in TEXT_FIELDS):
            raise ValueError(f'Pair {pair["id"]!r}: {", ".join(TEXT_FIELDS)} must be strings')
        if any(isinstance(pair[f], bool) or not isinstance(pair[f], (int, float))
               or not math.isfinite(pair[f]) for f in WINDOW_FIELDS):
            raise ValueError(f'Pair {pair["id"]}: start/duration_seconds must be numbers')
        if pair['transport'] not in TRANSPORTS:
            raise ValueError(f'Unknown transport for {pair["id"]}: {pair["transport"]}')
        if any(not str(pair[side]).endswith(TRANSPORTS[pair['transport']])
               for side in ('clean', 'marked')):
            raise ValueError(f'Media suffix does not match transport for {pair["id"]}')
        if not pair['start_seconds'] >= 0 or not pair['duration_seconds'] > 0:
            raise ValueError(f'Invalid window for {pair["id"]}')
    ids = [pair['id'] for pair in pairs]
    if len(ids) != len(set(ids)):
        raise ValueError('Duplicate pair ids')
    if pair_ids is not None:
        unknown = sorted(set(pair_ids) - set(ids))
        if unknown:
            raise ValueError(f'Unknown pair id: {", ".join(unknown)}')
        pairs = [pair for pair in pairs if pair['id'] in set(pair_ids)]
    excluded = [p['id'] for p in pairs if p['transport'] != 'hls' and not include_offline]
    selected = [p for p in pairs if p['id'] not in excluded]
    if not selected:
        raise ValueError('No pairs selected' + (
            '; offline_matroska pairs need --include-offline' if excluded else ''))
    root = path.parent.resolve()
    for pair in selected:
        if _inside(root, root, pair['clean']) == _inside(root, root, pair['marked']):
            raise ValueError(f'Clean and marked are the same file for {pair["id"]}')
    for pair in selected:
        for side in ('clean', 'marked'):
            _check_media(root, _inside(root, root, pair[side]))
    return selected, excluded, hashlib.sha256(raw).hexdigest(), root


def default_controls(count):
    return max(1, math.ceil(count / 4))


def assign_trials(pairs, seed, controls):
    """Seeded order: marked side balanced to within one per case, controls interleaved."""
    rng = random.Random(seed)
    cases = {}
    for pair in pairs:
        cases.setdefault(pair['case_id'], []).append(pair)
    trials = []
    for case in sorted(cases):
        group = cases[case]
        sides = ['a', 'b'] * (len(group) // 2) + ([rng.choice('ab')] if len(group) % 2 else [])
        rng.shuffle(sides)
        trials += [{'pair': pair, 'control': False, 'marked_side': side}
                   for pair, side in zip(group, sides)]
    sources = []
    while len(sources) < controls:
        sources += rng.sample(pairs, len(pairs))
    trials += [{'pair': pair, 'control': True, 'marked_side': None}
               for pair in sources[:controls]]
    rng.shuffle(trials)
    for number, trial in enumerate(trials, 1):
        trial['trial'] = f'trial-{number:03d}'
    return trials


def _probe(path, logs, label, timeout, entries):
    return json.loads(command(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file',
                               *entries, '-of', 'json', str(path)], logs, label, timeout))


def _profile(path, logs, label, timeout):
    streams = _probe(path, logs, label, timeout, [
        '-select_streams', 'v:0', '-show_entries',
        'stream=width,height,pix_fmt,avg_frame_rate'])['streams']
    if not streams:
        raise ValueError(f'No video stream: {path.name}')
    return streams[0]


def _cut(source, target, start, frames, fps, profile, logs, label, timeout):
    window = (f'settb=expr={fps.denominator}/{fps.numerator},setpts=N,'
              f'trim=start_frame={start}:end_frame={start + frames},setpts=PTS-STARTPTS')
    command(['ffmpeg', '-v', 'error', '-nostdin', '-threads', '1', '-protocol_whitelist',
             'file', '-i', str(source), '-map', '0:v:0', '-an', '-sn', '-dn',
             '-map_metadata', '-1', '-map_chapters', '-1', '-vf', window,
             '-vsync', 'passthrough', '-c:v', 'ffv1', '-level', '3', '-g', '1',
             '-threads', '1', '-pix_fmt', profile['pix_fmt'], '-fflags', '+bitexact',
             '-f', 'matroska', str(target)], logs, label, timeout)
    try:
        probe = _probe(target, logs, f'{label}-verify', timeout, [
            '-count_frames', '-show_entries',
            'stream=codec_type,width,height,pix_fmt,nb_read_frames:format=duration'])
    except subprocess.CalledProcessError as exc:
        raise ValueError(f'{target.name}: unreadable export, frame count 0 != {frames} '
                         '(window outside media?)') from exc
    streams = probe['streams']
    if [stream['codec_type'] for stream in streams] != ['video']:
        raise ValueError(f'{target.name}: expected exactly one video stream and no audio')
    stream = streams[0]
    if (stream['width'], stream['height'], stream['pix_fmt']) != (
            profile['width'], profile['height'], profile['pix_fmt']):
        raise ValueError(f'{target.name}: resolution/pixel format mismatch with source')
    if int(stream.get('nb_read_frames', 0)) != frames:
        raise ValueError(f'{target.name}: frame count {stream.get("nb_read_frames")} != '
                         f'{frames} (window outside media?)')
    duration = float(probe['format']['duration'])
    if abs(duration - frames / fps) > 0.5 / fps:
        raise ValueError(f'{target.name}: duration {duration} != {float(frames / fps)}')
    return {'name': target.name, 'sha256': _sha256(target), 'frames': frames,
            'duration_seconds': duration}


def export(pairs_path, output, seed, controls=None, include_offline=False, pair_ids=None,
           timeout=300):
    pairs_path, output = Path(pairs_path).resolve(), Path(output)
    if output.exists():
        raise FileExistsError(f'Output exists; refusing to overwrite: {output}')
    selected, excluded, digest, root = load_pairs(pairs_path, include_offline, pair_ids)
    controls = default_controls(len(selected)) if controls is None else controls
    if controls < 0:
        raise ValueError('--controls must be >= 0')
    trials = assign_trials(selected, seed, controls)
    output.mkdir(parents=True)
    participant, evaluator = output / 'participant', output / 'evaluator'
    logs = evaluator / 'logs'
    participant.mkdir()
    evaluator.mkdir()
    try:
        profiles = {}
        for pair in selected:
            for side in ('clean', 'marked'):
                media = _inside(root, root, pair[side])
                if media not in profiles:
                    profiles[media] = _profile(media, logs, f'probe-{len(profiles):04d}',
                                               timeout)
            clean, marked = (profiles[_inside(root, root, pair[s])] for s in ('clean', 'marked'))
            if clean != marked:
                raise ValueError(f'Clean/marked profile mismatch for {pair["id"]}: '
                                 f'{clean} != {marked}')
            fps = Fraction(clean['avg_frame_rate'])
            if any((Fraction(str(pair[f])) * fps).denominator != 1 for f in WINDOW_FIELDS):
                raise ValueError(f'Window of {pair["id"]} is not whole frames at {fps} fps')
        records = []
        for trial in trials:
            pair = trial['pair']
            clean, marked = (_inside(root, root, pair[s]) for s in ('clean', 'marked'))
            profile = profiles[clean]
            fps = Fraction(profile['avg_frame_rate'])
            start = int(Fraction(str(pair['start_seconds'])) * fps)
            frames = int(Fraction(str(pair['duration_seconds'])) * fps)
            roles = {'ref': 'clean'} | {side: 'marked' if side == trial['marked_side']
                                        else 'clean' for side in 'ab'}
            files = {side: _cut(marked if role == 'marked' else clean,
                                participant / f'{trial["trial"]}-{side}.mkv', start, frames,
                                fps, profile, logs, f'{trial["trial"]}-{side}', timeout)
                     for side, role in roles.items()}
            records.append({
                'trial': trial['trial'], 'pair_id': pair['id'], 'clip_id': pair['clip_id'],
                'case_id': pair['case_id'], 'transport': pair['transport'],
                'offline': pair['transport'] != 'hls', 'control': trial['control'],
                'marked_side': trial['marked_side'], 'sources': roles,
                'clean': pair['clean'], 'marked': pair['marked'],
                'start_seconds': pair['start_seconds'],
                'duration_seconds': pair['duration_seconds'], 'start_frame': start,
                'frames': frames, 'fps': str(fps), 'width': profile['width'],
                'height': profile['height'], 'pix_fmt': profile['pix_fmt'], 'files': files})
        shutil.copyfile(PARTICIPANT_INSTRUCTIONS, participant / 'INSTRUCTIONS.md')
        with (participant / 'responses.csv').open('w', newline='') as handle:
            writer = csv.writer(handle)
            writer.writerow(['trial', 'which_differs', 'confidence'])
            writer.writerows([record['trial'], '', ''] for record in records)
        attributions = {}
        for pair in selected:
            entry = {'clip_id': pair['clip_id'], 'attribution': pair['attribution']}
            if 'license' in pair:
                entry['license'] = pair['license']
            attributions.setdefault(json.dumps(entry, sort_keys=True), entry)
        # Package-level credits only: no clip ids or per-trial mapping.
        credits = sorted({(e['attribution'], e.get('license', '')) for e in attributions.values()})
        (participant / 'ATTRIBUTION.md').write_text(
            '# Credits\n\nThis package contains excerpts of:\n\n'
            + ''.join(f'- {a}{f" ({lic})" if lic else ""}\n' for a, lic in credits))
        key = {
            'schema_version': 1,
            'warning': 'Evaluator-only assignment key; never give to participants',
            'seed': seed, 'pairs_path': str(pairs_path), 'pairs_sha256': digest,
            'selected_pair_ids': None if pair_ids is None else [p['id'] for p in selected],
            'include_offline': include_offline, 'excluded_offline_pair_ids': excluded,
            'design': DESIGN, 'responses': 'which_differs a|b (forced choice), confidence 1-3',
            'controls': controls, 'test_trials': len(selected),
            'test_trials_per_case': dict(sorted(Counter(p['case_id'] for p in selected).items())),
            'export': 'FFV1 level 3 lossless Matroska, video only, metadata stripped',
            'python': platform.python_version(),
            'ffmpeg': subprocess.run(['ffmpeg', '-version'], capture_output=True,
                                     text=True).stdout.splitlines()[0],
            'participant_responses': 'not collected', 'perceptual_conclusion': 'none',
            'attributions': sorted(attributions.values(), key=lambda e: e['clip_id']),
            'trials': records}
        save_json(evaluator / 'key.json', key)
    except subprocess.CalledProcessError as exc:
        # Logs are removed with the output, so surface the failing tool's stderr here.
        stderr = max(logs.glob('*.stderr'), key=lambda p: p.stat().st_mtime, default=None)
        tail = stderr.read_text(errors='replace').strip()[-500:] if stderr else ''
        shutil.rmtree(output, ignore_errors=True)
        raise ValueError(f'{Path(exc.cmd[0]).name} failed ({exc.returncode}): {tail}') from exc
    except BaseException:
        shutil.rmtree(output, ignore_errors=True)
        raise
    return key


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pairs', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--seed', type=int, required=True)
    parser.add_argument('--controls', type=int,
                        help='clean/clean control trials (default: ceil(pairs / 4))')
    parser.add_argument('--include-offline', action='store_true',
                        help='also export offline_matroska (VP9/AV1) pairs, flagged in the key')
    parser.add_argument('--pair-id', dest='pair_ids', action='append',
                        help='export only this pair id (repeatable)')
    parser.add_argument('--timeout', type=float, default=300)
    args = parser.parse_args(argv)
    try:
        export(args.pairs, args.output, args.seed, args.controls, args.include_offline,
               args.pair_ids, args.timeout)
    except (ValueError, OSError, MissingTool, subprocess.SubprocessError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2
    print(f'Participant package: {args.output / "participant"}')
    print(f'Evaluator-only key (do not share): {args.output / "evaluator" / "key.json"}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
