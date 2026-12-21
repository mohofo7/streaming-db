"""Reproducible corpus transformation matrix and real loopback HLS measurements."""

import argparse
import hashlib
import json
import platform
import subprocess
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

try:
    import resource  # Unix only; peak RSS is left out elsewhere
except ImportError:
    resource = None

import numpy as np

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.benchmark_metrics import (  # noqa: E402
    MissingTool, aggregate_quality as aggregate_quality, command, matched_quality,
    measured_server, packet_diagnostic, sample_codeword, save_json,
)
from scripts.corpus import validate_manifest  # noqa: E402
from streaming_db import sync  # noqa: E402
from streaming_db.codec import HEIGHT, IDENTITY, WIDTH, DCTCodec  # noqa: E402
from streaming_db.index import CHUNK_SIZE, MODES, build_snapshot  # noqa: E402
from streaming_db.media import UnsupportedRandomAccess, cover_profile  # noqa: E402
from streaming_db.packet import IntegrityError, decode_packet, encode_packet  # noqa: E402
from streaming_db.store import VideoStore  # noqa: E402

RECORDS = {'a:first': bytes(range(128)), 'm:middle': b'rarely changing records' * 20,
           'z:last': b'last-window-data' * 8}
PRIMARY = ('baseline', 'crf18', 'crf23')
CASES = ('baseline', 'crf18', 'crf23', 'crf28', 'crf23x2', 'crf23x3',
         'cfr30', 'half-resolution', 'crop-rescale', 'crop-asymmetric', 'crop-downscale',
         'letterbox', 'hevc', 'vp9', 'av1')
NATIVE_PROFILE_REASON = 'Native 1280x720 required; no upscaling'
MUXING_REASON = 'benchmark HLS muxing produced non-1 s segments'
READER_REASON = 'production VideoStore reader decodes dct-v1 only'


class DCTWindowCodec:
    """Benchmark window adapter; the default keeps dct-v1 measurements unchanged."""
    profile = 'dct-v1'
    pix_fmt = 'gray'
    frame_shape = (HEIGHT, WIDTH)

    def __init__(self, profile=None):
        if profile is not None:
            self.profile = profile
        self.codec = DCTCodec(self.profile if self.profile.startswith('dct-') else 'dct-v1')
        # Sync profiles realign any received size; the others need native 1280x720.
        self.any_size = self.codec.profile.sync
        self.last_geometry = None

    def embed_window(self, frames, codeword):
        for frame in frames:
            luma = frame[:WIDTH * HEIGHT].reshape(HEIGHT, WIDTH)
            luma[:] = self.codec.embed(luma, codeword)

    def scores(self, frame):
        return self.codec.scores(frame)

    def window_scores(self, frames):
        """Sync profiles, like the reader: identity first, the located geometry if RS fails.

        Each window starts cold (no geometry carried over), so its cost is the worst case."""
        frames = list(frames)
        if not self.any_size:
            return sum(self.scores(f) for f in frames)
        self.codec.geometry = None
        started = time.process_time()
        for geometry in self.codec._geometries(frames):
            aligned = frames if geometry == IDENTITY else [sync.warp(f, geometry) for f in frames]
            scores = sum(self.codec.scores(f) for f in aligned)
            try:
                decode_packet(np.packbits(scores > 0).tobytes())
                break
            except IntegrityError:
                continue
        self.last_geometry = {'scale_y': geometry[0], 'shift_y': geometry[1],
                              'scale_x': geometry[2], 'shift_x': geometry[3],
                              'cpu_seconds': time.process_time() - started}
        return scores


def _file_hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def benchmark_layout(cover_hash, slots):
    layout = build_snapshot(RECORDS, slots, 'hybrid')
    seed = json.dumps({'version': 1, 'cover_sha256': cover_hash, 'slots': slots,
                       'records': {k: v.hex() for k, v in RECORDS.items()}}, sort_keys=True)
    identity = hashlib.sha256(seed.encode()).digest()[:16]
    return replace(layout, directory=replace(layout.directory, snapshot=identity),
                   packets={s: replace(p, snapshot=identity) for s, p in layout.packets.items()})


def load_corpus(path):
    manifest = json.loads(path.read_text())
    if manifest.get('schema_version') != 1 or manifest.get('status') != 'prepared':
        raise ValueError('Expected prepared corpus schema 1')
    if not manifest.get('clips'):
        raise ValueError('Corpus is empty')
    for clip in manifest['clips']:
        relative = Path(clip['path'])
        local = (path.parent / relative).resolve()
        if relative.is_absolute() or local.parent != path.parent.resolve():
            raise ValueError('Corpus path escapes manifest directory')
        if _file_hash(local) != clip.get('prepared_sha256'):
            raise ValueError(f'Prepared hash mismatch: {clip["id"]}')
    validate_manifest(manifest)
    return manifest


def playlist_segments(media):
    """Return (EXTINF duration, segment path) pairs from a local benchmark playlist."""
    segments, duration = [], None
    for line in media.read_text().splitlines():
        if line.startswith('#EXTINF:'):
            duration = line[len('#EXTINF:'):].split(',')[0]
        elif line and not line.startswith('#'):
            if duration is None or Path(line).name != line:
                raise ValueError(f'Unexpected playlist entry: {line}')
            segments.append((duration, media.parent / line))
            duration = None
    return segments


def measure_operation(url, mode, scenario, ledger, occupied):
    start_index = ledger.snapshot()
    started = time.monotonic()
    reader = None
    result = {'status': 'failed', 'records': {}, 'client': None}
    try:
        reader = VideoStore(url, mode=mode)
        keys = list(RECORDS) if scenario == 'all_records' else (
            ['z:last'] if scenario == 'cold_last' else ['zz:missing'])
        for key in keys:
            try:
                value = reader.get(key)
                exact = key in RECORDS and value == RECORDS[key]
                result['records'][key] = {'exact': exact, 'sha256': hashlib.sha256(value).hexdigest(),
                                          'length': len(value)}
            except KeyError:
                if scenario != 'missing_key':
                    raise
                result['missing_key_confirmed'] = True
                continue
            except (ValueError, OSError) as exc:
                result['records'][key] = {'exact': False, 'error': str(exc)}
        success = (result.get('missing_key_confirmed', False) if scenario == 'missing_key'
                   else all(r['exact'] for r in result['records'].values()))
        result['status'] = 'passed' if success else 'failed'
    except UnsupportedRandomAccess as exc:
        result.update(status='unsupported', error=str(exc))
    except (ValueError, OSError, KeyError) as exc:
        result.update(status='failed', error=str(exc))
    finally:
        result['elapsed_seconds'] = time.monotonic() - started
        if reader is not None:
            result['client'] = asdict(reader.stats)
        result['server'] = ledger.since(start_index)
        result['body_accounting_matches'] = (
            result['server']['body_bytes'] == result['client']['bytes_received']
            if result['client'] is not None else None)
        if result['body_accounting_matches'] is False:
            result.update(status='failed', accounting_error='Server/client body counts differ')
        outside = sorted(set(result['client']['segment_slots'] if result['client'] else ())
                         - set(occupied))
        if outside:
            result.update(status='failed',
                          scan_error=f'Read slots outside occupied windows: {outside}')
    return result


def execute_cases(selected, report_path, evaluate, report=None):
    if set(selected) - set(CASES) or not selected or len(set(selected)) != len(selected):
        raise ValueError(f'Invalid case selection: {selected}')
    report = report if report is not None else {}
    report.update(schema_version=1, target_met=False, target_status='not_evaluated',
                  cases={case: {'status': 'skipped', 'reason': 'not selected'} for case in CASES})
    save_json(report_path, report)
    for case in selected:
        result = report['cases'][case] = {'status': 'running'}
        save_json(report_path, report)
        started = time.monotonic()
        try:
            evaluate(case, result)
            if result['status'] == 'running':
                result['status'] = 'passed'
        except subprocess.TimeoutExpired as exc:
            result.update(status='timed_out', error=str(exc))
        except (MissingTool, UnsupportedRandomAccess) as exc:
            result.update(status='unsupported', error=str(exc))
        except Exception as exc:
            result.update(status='failed', error=f'{type(exc).__name__}: {exc}')
        finally:
            result['elapsed_seconds'] = time.monotonic() - started
            save_json(report_path, report)
    evaluated = all(report['cases'][c]['status'] not in ('skipped', 'running') for c in PRIMARY)
    report['target_met'] = all(report['cases'][c]['status'] == 'passed' for c in PRIMARY)
    report['target_status'] = 'passed' if report['target_met'] else (
        'failed' if evaluated else 'not_evaluated')
    save_json(report_path, report)
    return report


def encoder_settings(case, fps):
    encoder, crf, extra, filters, output_fps = 'libx264', '23', [], [], fps
    if case.startswith('crf') and 'x' not in case:
        crf = case[3:]
    if case == 'baseline':
        crf = '18'
    if case == 'cfr30':
        output_fps = 30 if fps != 30 else 24
        filters = [f'fps={output_fps}']
    elif case == 'half-resolution':
        filters = ['scale=640:360:flags=bicubic']
    elif case == 'crop-rescale':
        filters = ['crop=1248:688:16:16,scale=1280:720:flags=bicubic']
    elif case == 'crop-asymmetric':
        filters = ['crop=1200:660:50:20,scale=1280:720:flags=bicubic']
    elif case == 'crop-downscale':
        filters = ['crop=1100:620:100:60,scale=854:480:flags=bicubic']
    elif case == 'letterbox':
        filters = ['pad=1280:800:0:40,scale=1280:720:flags=bicubic']
    elif case == 'hevc':
        encoder, crf = 'libx265', '23'
        extra = ['-preset', 'fast', '-x265-params',
                 f'pools=1:frame-threads=1:keyint={fps}:min-keyint={fps}:scenecut=0:open-gop=0']
    elif case == 'vp9':
        encoder, crf = 'libvpx-vp9', '32'
        extra = ['-b:v', '0', '-deadline', 'realtime', '-cpu-used', '8', '-row-mt', '1']
    elif case == 'av1':
        encoder, crf = 'libaom-av1', '32'
        extra = ['-b:v', '0', '-cpu-used', '8', '-row-mt', '1']
    if encoder == 'libx264':
        extra = ['-preset', 'fast', '-keyint_min', str(output_fps), '-sc_threshold', '0']
    return {'encoder': encoder, 'crf': crf, 'extra': extra, 'filters': filters,
            'fps': output_fps, 'container': 'matroska' if case in ('vp9', 'av1') else 'hls'}


def encode_output(source_args, output, settings, logs, label, timeout, input_fps,
                  pre_filters=()):
    output.mkdir()
    # Renumber frames so muxer CFR logic cannot drop/duplicate frames between matched pairs.
    filters = [*pre_filters, f'setpts=N/({input_fps}*TB)', *settings['filters']]
    argv = ['ffmpeg', '-v', 'error', '-y', '-threads', '1', '-filter_threads', '1',
            '-protocol_whitelist', 'file,pipe,crypto,data', *source_args, '-map', '0:v:0',
            '-an', '-c:v', settings['encoder'], '-crf', settings['crf'], '-threads', '2',
            '-g', str(settings['fps']), *settings['extra'], '-pix_fmt', 'yuv420p',
            '-fps_mode', 'passthrough', '-vf', ','.join(filters)]
    if settings['container'] == 'hls':
        media = output / 'video.m3u8'
        argv += ['-f', 'hls', '-hls_time', '1', '-hls_playlist_type', 'vod',
                 '-hls_flags', 'independent_segments', '-hls_segment_filename',
                 str(output / 'seg-%06d.ts'), str(media)]
    else:
        media = output / 'video.mkv'
        argv += ['-f', 'matroska', str(media)]
    command(argv, logs, label, timeout)
    return media


def baseline_pair(cover, output, layout, fps, slots, timeout, codec=None, stats=None):
    logs = output / 'logs' / 'baseline'
    raw = output / 'marked.yuv'
    command(['ffmpeg', '-v', 'error', '-y', '-threads', '1', '-i', str(cover), '-an',
             '-vf', f'fps={fps}', '-t', str(slots), '-threads', '1', '-f', 'rawvideo',
             '-pix_fmt', 'yuv420p', str(raw)], logs, 'decode-cover', timeout)
    try:
        size = WIDTH * HEIGHT * 3 // 2
        if raw.stat().st_size != slots * fps * size:
            raise ValueError('Unexpected decoded frame count')
        frames = np.memmap(raw, dtype=np.uint8, mode='r+', shape=(slots * fps, size))
        codec = codec or DCTWindowCodec()
        start = time.process_time()
        for slot, packet in layout.packets.items():
            codeword = encode_packet(packet.kind, packet.snapshot, packet.payload)
            codec.embed_window(frames[slot * fps:(slot + 1) * fps], codeword)
        if stats is not None:
            stats['embed_cpu_seconds'] = time.process_time() - start
            stats['embedded_windows'] = len(layout.packets)
        frames.flush()
        del frames
        settings = encoder_settings('baseline', fps)
        clean = encode_output(['-i', str(cover), '-t', str(slots)], output / 'clean-baseline',
                              settings, logs, 'encode-clean', timeout, fps, [f'fps={fps}'])
        marked = encode_output(['-f', 'rawvideo', '-pix_fmt', 'yuv420p', '-s', '1280x720',
                                '-r', str(fps), '-i', str(raw)], output / 'baseline',
                               settings, logs, 'encode-marked', timeout, fps)
        (marked.parent / 'index.json').write_bytes(layout.directory.to_bytes())
        return clean, marked
    finally:
        raw.unlink(missing_ok=True)


def diagnostics(media, layout, logs, timeout, checkpoint, codec=None):
    results = {}
    codec = codec or DCTWindowCodec()
    planes = ['-vf', 'extractplanes=y'] if codec.pix_fmt == 'gray' else []
    segments = playlist_segments(media) if media.suffix == '.m3u8' else None
    for slot, expected in layout.packets.items():
        result = results[str(slot)] = {'status': 'running', 'expected_kind': expected.kind}
        try:
            source = segments[slot][1] if segments is not None else media
            input_args = ['-i', str(source)] if media.suffix == '.m3u8' else [
                '-ss', str(slot), '-i', str(media)]
            metadata = json.loads(command(
                ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                 'stream=width,height', '-of', 'json', str(source)],
                logs, f'window-{slot}-probe', timeout))['streams'][0]
            shape = (metadata['height'], metadata['width'])
            if shape != (HEIGHT, WIDTH) and not getattr(codec, 'any_size', False):
                result.update(status='unsupported', reason=NATIVE_PROFILE_REASON)
                continue
            raw = command(['ffmpeg', '-v', 'error', '-threads', '1', *input_args, '-an',
                           *planes, '-t', '1', '-fps_mode', 'passthrough', '-frames:v', '60',
                           '-threads', '1', '-f', 'rawvideo', '-pix_fmt', codec.pix_fmt,
                           'pipe:1'], logs, f'window-{slot}-decode', timeout)
            frames = np.frombuffer(raw, np.uint8).reshape(
                -1, *(shape if getattr(codec, 'any_size', False) else codec.frame_shape))
            start = time.process_time()
            observed, sampled = sample_codeword(frames, codec)
            result.update(packet_diagnostic(observed, expected), frames_decoded=len(frames),
                          frames_sampled=sampled,
                          score_cpu_seconds=time.process_time() - start)
            if getattr(codec, 'last_geometry', None) is not None:
                result['geometry'] = codec.last_geometry
        except subprocess.TimeoutExpired as exc:
            result.update(status='timed_out', error=str(exc))
        except MissingTool as exc:
            result.update(status='unsupported', error=str(exc))
        except Exception as exc:
            result.update(status='failed', error=str(exc))
        finally:
            checkpoint(results)
    return results


def run(cover, output, cases=None, timeout=300, attribution='Local caller-supplied synthetic cover',
        clip_id=None, codec=None):
    cover, output = Path(cover).resolve(), Path(output).resolve()
    selected = list(CASES if cases is None else cases)
    if set(selected) - set(CASES) or not selected or len(selected) != len(set(selected)):
        raise ValueError('Invalid case selection')
    fps, slots = cover_profile(cover)
    cover_hash = _file_hash(cover)
    layout = benchmark_layout(cover_hash, slots)
    output.mkdir()
    report_path = output / 'report.json'
    codec = codec or DCTWindowCodec()
    report = {'profile': codec.profile, 'input': str(cover), 'input_sha256': cover_hash,
              'clip_id': clip_id or cover.stem, 'attribution': attribution,
              'fps': fps, 'seconds': slots, 'selected_cases': selected,
              'command_timeout_seconds': timeout, 'human_assessment': 'not run',
              'transport': 'loopback HTTP HLS VOD; response bodies exclude headers',
              'snapshot': layout.directory.snapshot.hex(),
              'records': {k: {'length': len(v), 'sha256': hashlib.sha256(v).hexdigest()}
                          for k, v in RECORDS.items()},
              'occupied_slots': sorted(layout.packets), 'directory': json.loads(
                  layout.directory.to_bytes()), 'provenance': provenance(),
              'capacity': {'payload_bytes': sum(map(len, RECORDS.values())),
                           'nominal_data_bytes_per_window': CHUNK_SIZE,
                           'nominal_data_bits_per_second': CHUNK_SIZE * 8,
                           'occupied_packet_bytes': len(layout.packets) * 255,
                           'measured_payload_bits_per_second': sum(map(len, RECORDS.values())) * 8
                           / slots, 'sidecar_bytes': len(layout.directory.to_bytes())}}
    pairs = {'schema_version': 1, 'pairs': []}
    save_json(output / 'pairs.json', pairs)
    baseline = None
    installed = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], capture_output=True,
                               check=True, timeout=20).stdout.decode()

    with measured_server(output) as (base, ledger):
        def evaluate(case, result):
            nonlocal baseline
            settings = encoder_settings(case, fps)
            result['settings'] = settings
            if settings['encoder'] not in installed.split():
                result.update(status='unsupported', reason=f'Encoder {settings["encoder"]} absent')
                return
            if baseline is None:
                report['embedding'] = {}
                baseline = baseline_pair(cover, output, layout, fps, slots, timeout, codec,
                                         report['embedding'])
            logs = output / 'logs' / case
            clean, marked = baseline
            if case != 'baseline':
                passes = int(case[-1]) if case in ('crf23x2', 'crf23x3') else 1
                result['passes'] = passes
                for generation in range(1, passes + 1):
                    suffix = case if generation == passes else f'{case}-pass{generation}'
                    clean = encode_output(['-i', str(clean)], output / f'clean-{suffix}', settings,
                                          logs, f'pass{generation}-clean', timeout, fps)
                    marked = encode_output(['-i', str(marked)], output / suffix, settings,
                                           logs, f'pass{generation}-marked', timeout, fps)
                if settings['container'] == 'hls':
                    (marked.parent / 'index.json').write_bytes(layout.directory.to_bytes())
            result['media'] = {'clean': str(clean.relative_to(output)),
                               'marked': str(marked.relative_to(output))}
            result['media_bytes'] = {}
            for name, media in [('clean', clean), ('marked', marked)]:
                paths = list(media.parent.glob('*.ts')) if media.suffix == '.m3u8' else [media]
                result['media_bytes'][name] = sum(p.stat().st_size for p in paths)
            size = result['media_bytes']
            result['media_overhead_bytes'] = size['marked'] - size['clean']
            result['media_overhead_ratio'] = (size['marked'] - size['clean']) / size['clean']
            save_json(report_path, report)
            if settings['container'] == 'hls':
                windows = result['hls_windows'] = {
                    name: [d for d, _ in playlist_segments(media)]
                    for name, media in [('extinf', marked), ('clean_extinf', clean)]}
                if any(len(d) != slots or any(float(x) != 1.0 for x in d)
                       for d in windows.values()):
                    result.update(status='failed', reason=MUXING_REASON)
                    return
            if settings['container'] == 'hls' and codec.profile != 'dct-v1':
                result.update(transport_status='not_evaluated', transport_reason=READER_REASON,
                              reads=None, evaluation='offline bounded-window packet diagnostics')
            elif settings['container'] == 'hls':
                result['transport_status'] = 'evaluated'
                result['reads'] = {}
                for mode in MODES:
                    result['reads'][mode] = {}
                    for scenario in ('all_records', 'cold_last', 'missing_key'):
                        result['reads'][mode][scenario] = measure_operation(
                            f'{base}/{marked.parent.name}/video.m3u8', mode, scenario, ledger,
                            layout.packets)
                        save_json(report_path, report)
            else:
                result.update(transport_status='unsupported',
                              transport_reason='VP9/AV1 native HLS transport not evaluated',
                              reads=None, evaluation='offline bounded-window packet diagnostics')
            try:
                result['quality'] = matched_quality(clean, marked, layout.packets, logs, timeout)
            except subprocess.TimeoutExpired as exc:
                result['quality'] = {'status': 'timed_out', 'error': str(exc)}
            except Exception as exc:
                result['quality'] = {'status': 'failed', 'error': str(exc)}
            save_json(report_path, report)

            def checkpoint(value):
                result['packets'] = value
                save_json(report_path, report)
            diagnostics(marked, layout, logs, timeout, checkpoint, codec)
            if resource:
                report['peak_rss_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            if all(p.get('reason') == NATIVE_PROFILE_REASON for p in result['packets'].values()):
                result['case_reason'] = 'outside native 1280x720 profile'
            statuses = [p['status'] for p in result['packets'].values()]
            statuses.append(result['quality']['status'])
            if result['reads'] is not None:
                statuses += [op['status'] for mode in result['reads'].values()
                             for op in mode.values()]
            result['status'] = ('timed_out' if 'timed_out' in statuses else
                                'failed' if 'failed' in statuses else
                                'unsupported' if 'unsupported' in statuses else 'passed')
            if result['status'] == 'passed':
                for slot in layout.packets:
                    pairs['pairs'].append({'id': f'{report["clip_id"]}-{case}-{slot}',
                                           'clip_id': report['clip_id'], 'case_id': case,
                                           'clean': str(clean.relative_to(output)),
                                           'marked': str(marked.relative_to(output)),
                                           'start_seconds': slot, 'duration_seconds': 1,
                                           'transport': 'hls' if settings['container'] == 'hls'
                                           else 'offline_matroska',
                                           'attribution': attribution})
                save_json(output / 'pairs.json', pairs)
        return execute_cases(selected, report_path, evaluate, report)


def provenance():
    root = Path(__file__).resolve().parents[1]
    def output(argv):
        return subprocess.run(argv, capture_output=True, text=True, timeout=20,
                              check=True, cwd=root).stdout.strip()
    return {'python': sys.version, 'platform': platform.platform(),
            'ffmpeg': output(['ffmpeg', '-version']), 'ffprobe': output(['ffprobe', '-version']),
            'git_commit': output(['git', 'rev-parse', 'HEAD']),
            'git_status': output(['git', 'status', '--porcelain']),
            'script_sha256': {str(p.relative_to(root)): _file_hash(p) for p in
                              (Path(__file__).resolve(), root / 'scripts/benchmark_metrics.py')},
            'argv': sys.argv}


def run_corpus(manifest_path, output, cases=None, timeout=300, codec=None):
    manifest_path, output = manifest_path.resolve(), output.resolve()
    manifest = load_corpus(manifest_path)
    output.mkdir()
    report = {'schema_version': 1, 'target_met': False, 'target_status': 'running',
              'manifest_sha256': _file_hash(manifest_path), 'corpus': manifest, 'clips': {}}
    pairs = {'schema_version': 1, 'pairs': []}
    save_json(output / 'report.json', report)
    try:
        for clip in manifest['clips']:
            try:
                result = run(manifest_path.parent / clip['path'], output / clip['id'],
                             cases=cases, timeout=timeout, clip_id=clip['id'], codec=codec,
                             attribution=manifest['sources'][clip['source_id']]['attribution'])
                report['clips'][clip['id']] = result
            except Exception as exc:
                report['clips'][clip['id']] = {'target_met': False, 'status': 'failed',
                                             'error': str(exc)}
            pair_path = output / clip['id'] / 'pairs.json'
            if pair_path.exists():
                for pair in json.loads(pair_path.read_text())['pairs']:
                    for name in ('clean', 'marked'):
                        pair[name] = str(Path(clip['id']) / pair[name])
                    pairs['pairs'].append(pair)
            save_json(output / 'pairs.json', pairs)
            save_json(output / 'report.json', report)
    finally:
        statuses = [report['clips'][c['id']].get('target_status', 'failed')
                    if c['id'] in report['clips'] else 'not_evaluated' for c in manifest['clips']]
        report['target_status'] = ('failed' if 'failed' in statuses else
                                   'passed' if set(statuses) == {'passed'} else 'not_evaluated')
        report['target_met'] = report['target_status'] == 'passed'
        save_json(output / 'report.json', report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--cover', type=Path)
    source.add_argument('--corpus', type=Path, help='Prepared manifest; validates every hash first')
    parser.add_argument('--output', type=Path, required=True, help='New output directory')
    parser.add_argument('--cases', nargs='+', choices=CASES, help='Explicit subset, others skipped')
    parser.add_argument('--timeout', type=float, default=300, help='Seconds per media command')
    parser.add_argument('--codec', choices=('dct', 'dct-sync', 'videoseal'), default='dct',
                        help='dct-sync adds the crop/rescale pilot (profile dct-sync-v1); '
                             'videoseal is experimental and needs the opt-in neural install')
    parser.add_argument('--weights', type=Path, help='Pinned VideoSeal TorchScript checkpoint')
    parser.add_argument('--neural-strength', type=float, default=0.2,
                        help='VideoSeal blender scaling_w; 0.2 is the upstream default')
    args = parser.parse_args(argv)
    if args.timeout <= 0 or not np.isfinite(args.timeout):
        parser.error('--timeout must be finite and positive')
    if (args.codec == 'videoseal') != (args.weights is not None):
        parser.error('--weights is required with, and only with, --codec videoseal')
    try:
        codec = None
        if args.codec == 'dct-sync':
            codec = DCTWindowCodec('dct-sync-v1')
        if args.codec == 'videoseal':
            from scripts.neural_codec import VideoSealTileCodec
            codec = VideoSealTileCodec(args.weights, strength=args.neural_strength)
        report = (run_corpus(args.corpus, args.output, args.cases, args.timeout, codec)
                  if args.corpus else run(args.cover, args.output, args.cases, args.timeout,
                                          codec=codec))
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps({'report': str(args.output / 'report.json'),
                      'target_met': report['target_met'], 'target_status': report['target_status']}))
    return 0 if report['target_met'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
