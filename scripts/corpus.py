"""Offline, hash-pinned cover preparation. See docs/corpus.md for the v1 contract."""

import argparse
import copy
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path

PROFILE = {'width': 1280, 'height': 720, 'fps': 24, 'duration_seconds': 12}
GENERATOR = 'color=c=gray:s=1280x720:r=24:d=12'


class CorpusError(ValueError):
    """Invalid input; no output directory is created."""


class PreparationError(RuntimeError):
    def __init__(self, message, status='failed'):
        super().__init__(message)
        self.status = status


def _require(condition, message):
    if not condition:
        raise CorpusError(message)


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def validate_manifest(specification):
    _require(isinstance(specification, dict), 'manifest must be an object')
    _require(type(specification.get('schema_version')) is int
             and specification['schema_version'] == 1, 'unsupported schema_version')
    profile = specification.get('profile')
    _require(isinstance(profile, dict) and profile == PROFILE
             and all(type(v) is int for v in profile.values()),
             'profile must be 1280x720, 24fps, 12 seconds')
    sources = specification.get('sources')
    clips = specification.get('clips')
    _require(isinstance(sources, dict) and sources, 'sources must be a nonempty object')
    _require(isinstance(clips, list) and clips, 'clips must be a nonempty list')
    for source_id, source in sources.items():
        _require(isinstance(source_id, str) and re.fullmatch(r'[a-z0-9][a-z0-9-]*', source_id),
                 'invalid source identifier')
        _require(isinstance(source, dict), 'source must be an object')
        for field in ('title', 'url', 'license', 'license_url', 'attribution', 'sha256'):
            _require(isinstance(source.get(field), str) and source[field].strip(),
                     f'source {source_id}: missing {field}')
        _require(re.fullmatch(r'[0-9a-f]{64}', source['sha256']), 'invalid source hash')
        _require(source.get('kind') in ('file', 'generated'), 'unsupported source kind')
        if source['kind'] == 'generated':
            _require(source.get('generator') == GENERATOR, 'unsupported generator')
            _require(source['sha256'] == hashlib.sha256(GENERATOR.encode()).hexdigest(),
                     'generator hash mismatch')
    ids, paths = set(), set()
    for clip in clips:
        _require(isinstance(clip, dict), 'clip must be an object')
        identifier, path = clip.get('id'), clip.get('path')
        _require(isinstance(identifier, str)
                 and re.fullmatch(r'[a-z0-9][a-z0-9-]*', identifier), 'invalid clip identifier')
        _require(identifier not in ids, 'duplicate clip identifier')
        _require(isinstance(path, str) and re.fullmatch(r'[a-z0-9][a-z0-9-]*\.mp4', path),
                 'clip path must be a plain relative .mp4 filename')
        _require(path not in paths, 'output collision')
        source_id = clip.get('source_id')
        _require(isinstance(source_id, str) and source_id in sources, 'unknown source_id')
        for field in ('category', 'inspection'):
            _require(isinstance(clip.get(field), str) and clip[field].strip(),
                     f'clip missing {field}')
        start = clip.get('start_seconds')
        _require(type(start) in (int, float) and math.isfinite(start) and start >= 0,
                 'invalid start_seconds')
        if sources[source_id]['kind'] == 'generated':
            _require(start == 0, 'generated start_seconds must be zero')
        ids.add(identifier)
        paths.add(path)


def _run(command, timeout):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                                check=False)
    except FileNotFoundError as error:
        raise PreparationError(f'{command[0]} not installed', 'unsupported') from error
    except subprocess.TimeoutExpired as error:
        raise PreparationError(f'{command[0]} timed out', 'timed_out') from error
    if result.returncode:
        raise PreparationError(f'{command[0]} exited {result.returncode}: {result.stderr[-2000:]}')
    return result.stdout


def _probe(path, timeout, count_frames=False):
    command = ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file',
               '-select_streams', 'v:0', '-show_streams', '-of', 'json']
    if count_frames:
        command.append('-count_frames')
    command.append(str(path))
    try:
        return json.loads(_run(command, timeout))['streams'][0]
    except (KeyError, IndexError, ValueError) as error:
        raise PreparationError(f'no readable video stream: {path}') from error


def _command(clip, source, local_sources, output):
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-n', '-threads', '1',
               '-filter_threads', '1']
    if source['kind'] == 'file':
        command += ['-protocol_whitelist', 'file', '-ss', str(clip['start_seconds']),
                    '-i', str(local_sources[clip['source_id']])]
    else:
        command += ['-f', 'lavfi', '-i', source['generator']]
    return command + [
        '-map', '0:v:0', '-an', '-sn', '-dn', '-map_metadata', '-1', '-map_chapters', '-1',
        '-vf', 'setpts=PTS-STARTPTS,fps=24,scale=1280:720:flags=lanczos,setsar=1',
        '-t', '12', '-frames:v', '288', '-c:v', 'libx264', '-threads', '1',
        '-preset', 'medium', '-crf', '18', '-pix_fmt', 'yuv420p', '-g', '24',
        '-keyint_min', '24', '-sc_threshold', '0', '-fflags', '+bitexact',
        '-flags:v', '+bitexact', '-movflags', '+faststart', str(output / clip['path']),
    ]


def prepare_corpus(specification, sources, output, *, timeout=120):
    """Validate all inputs, then create a new directory and return its prepared manifest.

    ``sources`` maps file source IDs to explicit local paths. Never downloads inputs.
    Invalid input raises CorpusError; execution failures raise PreparationError with status.
    """
    validate_manifest(specification)
    _require(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0,
             'timeout must be positive and finite')
    output = Path(output).absolute()
    _require(not output.exists() and not output.is_symlink(), 'output directory already exists')
    _require(output.parent.is_dir(), 'output parent must exist')
    _require(isinstance(sources, dict), 'local sources must be a mapping')
    expected = {key for key, value in specification['sources'].items() if value['kind'] == 'file'}
    _require(set(sources) == expected, 'supply exactly the explicit local file source IDs')
    local_sources = {}
    for source_id in sorted(expected):
        supplied = sources[source_id]
        _require(isinstance(supplied, (str, Path)) and '://' not in str(supplied),
                 'source must be an explicit local path')
        path = Path(supplied).resolve()
        _require(path.is_file(), f'local source missing: {source_id}')
        _require(sha256(path) == specification['sources'][source_id]['sha256'],
                 f'source hash mismatch: {source_id}')
        local_sources[source_id] = path
    toolchain = {'ffmpeg_version': _run(['ffmpeg', '-version'], timeout),
                 'ffprobe_version': _run(['ffprobe', '-version'], timeout)}
    if 'libx264' not in _run(['ffmpeg', '-v', 'error', '-encoders'], timeout):
        raise PreparationError('libx264 encoder unavailable', 'unsupported')
    durations = {}
    for source_id, path in local_sources.items():
        try:
            duration = float(_probe(path, timeout)['duration'])
        except (KeyError, ValueError) as error:
            raise CorpusError(f'unknown video duration: {source_id}') from error
        _require(math.isfinite(duration) and duration > 0, 'invalid source duration')
        durations[source_id] = duration
    for clip in specification['clips']:
        if clip['source_id'] in durations:
            _require(clip['start_seconds'] + 12 <= durations[clip['source_id']],
                     f'excerpt beyond source duration: {clip["id"]}')
    manifest = copy.deepcopy(specification)
    manifest.update(status='prepared', toolchain=toolchain)
    try:
        output.mkdir()
    except FileExistsError as error:
        raise CorpusError('output directory already exists') from error
    try:
        for clip in manifest['clips']:
            source = manifest['sources'][clip['source_id']]
            command = _command(clip, source, local_sources, output)
            _run(command, timeout)
            path = output / clip['path']
            probe = _probe(path, timeout, count_frames=True)
            if not (probe.get('width') == 1280 and probe.get('height') == 720
                    and probe.get('avg_frame_rate') == '24/1'
                    and probe.get('nb_read_frames') == '288'
                    and probe.get('codec_name') == 'h264'
                    and probe.get('pix_fmt') == 'yuv420p'
                    and float(probe.get('duration', 0)) == 12):
                raise PreparationError(f'prepared output does not match profile: {clip["id"]}')
            clip.update(prepared_sha256=sha256(path), source_sha256=source['sha256'],
                        size_bytes=path.stat().st_size, command=command,
                        probe={key: probe[key] for key in ('width', 'height', 'avg_frame_rate',
                               'nb_read_frames', 'duration', 'codec_name', 'pix_fmt')})
        (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    except BaseException:
        shutil.rmtree(output)
        raise
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, default=Path(__file__).with_name('corpus.json'))
    parser.add_argument('--source', action='append', default=[], metavar='ID=LOCAL_PATH')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=float, default=120)
    args = parser.parse_args()
    try:
        sources = {}
        for item in args.source:
            key, separator, value = item.partition('=')
            _require(separator and key and value and key not in sources, 'invalid/duplicate --source')
            sources[key] = value
        specification = json.loads(args.manifest.read_text())
        prepare_corpus(specification, sources, args.output, timeout=args.timeout)
    except (CorpusError, PreparationError, OSError, ValueError) as error:
        print(json.dumps({'status': getattr(error, 'status', 'failed'), 'error': str(error)}),
              file=sys.stderr)
        return 1
    print(json.dumps({'status': 'prepared', 'manifest': str(args.output / 'manifest.json')}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
