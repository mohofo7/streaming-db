"""YouTube (or other provider) transcode survival kit for dct-v1.

make:  build marked 1280x720 test videos plus expected.json (what each window should carry).
check: decode the provider's renditions offline and report, per video, the output format,
       per-window packet recovery and raw bit errors, and whether every record reads back.

Uploading and downloading is a manual step (YouTube Studio); this script never talks to a
provider.
"""

import argparse
import base64
import hashlib
import http.server
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path

import numpy as np

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.benchmark import RECORDS as SMALL_RECORDS, load_corpus, provenance  # noqa: E402
from scripts.benchmark_metrics import packet_diagnostic, sample_codeword, save_json  # noqa: E402
from streaming_db.codec import HEIGHT, WIDTH  # noqa: E402
from streaming_db.packet import Packet, encode_packet  # noqa: E402
from streaming_db.store import VideoStore, _encode  # noqa: E402

SECONDS = 20
# 13 x 150 B fills all 20 one-second windows of a 20 s hybrid snapshot.
FULL_RECORDS = {f'r:{i:02d}': bytes((i * 7 + j) % 256 for j in range(150)) for i in range(13)}
PAYLOADS = {'small': SMALL_RECORDS, 'full': FULL_RECORDS}
# Generated covers (CC0, no download). Natural corpus clips can be added with --corpus.
GENERATED = {
    'gray': 'color=c=gray:s=1280x720:r={fps}',
    'testsrc': 'testsrc2=s=1280x720:r={fps}',
    'mandelbrot': 'mandelbrot=s=1280x720:r={fps}',
}
# (cover, fps, payload). Kept small: every video is a manual upload and download.
DEFAULT_VARIANTS = [('gray', 24, 'small'), ('testsrc', 24, 'small'), ('mandelbrot', 24, 'small'),
                    ('testsrc', 30, 'small'), ('testsrc', 60, 'small'),
                    ('mandelbrot', 24, 'full')]


def run(argv, timeout=600):
    return subprocess.run(list(map(str, argv)), capture_output=True, check=True,
                          timeout=timeout).stdout


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_cover(source, fps, path, seconds=SECONDS):
    """source: generator name or a local clip; output is a 1280x720 CFR H.264 cover."""
    if source in GENERATED:
        inputs = ['-f', 'lavfi', '-i', GENERATED[source].format(fps=fps)]
    else:
        inputs = ['-stream_loop', '-1', '-i', source]
    run(['ffmpeg', '-v', 'error', '-y', *inputs, '-an', '-t', seconds,
         '-vf', f'scale={WIDTH}:{HEIGHT},fps={fps}', '-c:v', 'libx264', '-crf', '12',
         '-preset', 'fast', '-pix_fmt', 'yuv420p', path])


def make(output, variants, sources):
    output = Path(output).resolve()
    output.mkdir()
    (output / 'upload').mkdir()
    kit = {'schema_version': 1, 'profile': 'dct-v1', 'seconds': SECONDS, 'videos': {}}
    with tempfile.TemporaryDirectory(dir=output) as scratch:
        scratch = Path(scratch)
        for cover_id, fps, payload in variants:
            name = f'sdb-{cover_id}-{fps}fps-{payload}'
            cover = scratch / f'{name}-cover.mp4'
            make_cover(sources.get(cover_id, cover_id), fps, cover)
            records = PAYLOADS[payload]
            manifest, layout = _encode(cover, records, scratch / name, 'hybrid')
            video = output / 'upload' / f'{name}.mp4'
            # The HLS segments are already the marked encode; remux them into one MP4.
            run(['ffmpeg', '-v', 'error', '-i', manifest, '-c', 'copy',
                 '-movflags', '+faststart', video])
            (output / f'{name}.index.json').write_bytes(layout.directory.to_bytes())
            kit['videos'][name] = {
                'cover': cover_id, 'fps': fps, 'payload': payload,
                'upload_sha256': sha256(video),
                'snapshot': layout.directory.snapshot.hex(),
                'records': {k: base64.b64encode(v).decode() for k, v in records.items()},
                'packets': {str(s): {'kind': p.kind, 'snapshot': p.snapshot.hex(),
                                     'payload': p.payload.hex()}
                            for s, p in sorted(layout.packets.items())}}
            print(f'made {video.name}', file=sys.stderr)
    save_json(output / 'expected.json', kit)
    return kit


def media_info(path):
    data = json.loads(run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                           'stream=codec_name,profile,width,height,avg_frame_rate,r_frame_rate,'
                           'nb_frames,bit_rate,pix_fmt:format=duration,format_name',
                           '-of', 'json', path]))
    keys = run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-skip_frame', 'nokey',
                '-show_entries', 'frame=pts_time', '-of', 'csv=p=0', path]).decode().split()
    keys = [float(k.strip(',')) for k in keys if k.strip(',')]
    gaps = np.diff(keys) if len(keys) > 1 else np.array([])
    return {**data['streams'][0], 'format': data['format'],
            'keyframes': len(keys), 'keyframe_times': keys[:40],
            'keyframe_interval_s': {'min': float(gaps.min()), 'max': float(gaps.max())}
            if gaps.size else None,
            'keyframe_every_second': bool(keys) and all(
                any(abs(k - s) < 1e-3 for k in keys) for s in range(int(float(
                    data['format']['duration']))))}


def window_diagnostics(path, video, fps_out):
    raw = run(['ffmpeg', '-v', 'error', '-i', path, '-an', '-vf', 'extractplanes=y',
               '-fps_mode', 'passthrough', '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1'])
    frames = np.frombuffer(raw, np.uint8).reshape(-1, HEIGHT, WIDTH)
    results = {}
    for slot, p in video['packets'].items():
        slot = int(slot)
        expected = Packet(p['kind'], bytes.fromhex(p['snapshot']), bytes.fromhex(p['payload']))
        window = frames[round(slot * fps_out):round((slot + 1) * fps_out)]
        if not len(window):
            results[str(slot)] = {'status': 'failed', 'error': 'window has no frames'}
            continue
        observed, sampled = sample_codeword(window)
        result = packet_diagnostic(observed, expected)
        result.pop('observed_hex')
        result.pop('recovered', None)
        results[str(slot)] = {**result, 'frames': len(window), 'frames_sampled': sampled}
    return len(frames), results


@contextmanager
def range_server(root):
    """Loopback HTTP with single byte-range support (the MP4 reader needs Range)."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = Path(root) / self.path.lstrip('/')
            if path.parent != Path(root) or not path.is_file():
                self.send_error(404)
                return
            raw = path.read_bytes()
            match = re.fullmatch(r'bytes=(\d+)-(\d*)', self.headers.get('Range', ''))
            if match:
                start = int(match[1])
                end = min(int(match[2] or len(raw) - 1), len(raw) - 1)
                body = raw[start:end + 1]
                self.send_response(206)
                self.send_header('Content-Range', f'bytes {start}-{end}/{len(raw)}')
                self.send_header('ETag', '"kit"')
            else:
                body = raw
                self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the reader closes early once it has enough bytes

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}'
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def readback(path, video, index):
    """Every record through the production reader over loopback HTTP, per read mode."""
    out = {}
    with tempfile.TemporaryDirectory() as root:
        shutil.copyfile(path, Path(root) / 'video.mp4')
        shutil.copyfile(index, Path(root) / 'index.json')
        with range_server(root) as url:
            for mode in ('external', 'embedded'):
                rows = {}
                for key, value in video['records'].items():
                    try:
                        got = VideoStore(f'{url}/video.mp4', mode=mode).get(key)
                        rows[key] = 'exact' if got == base64.b64decode(value) else 'mismatch'
                    except Exception as exc:  # report every failure kind, keep going
                        rows[key] = f'{type(exc).__name__}: {exc}'
                out[mode] = {'exact': sum(v == 'exact' for v in rows.values()),
                             'total': len(rows), 'records': rows}
    return out


def first_window_bits(path):
    """Codeword sampled from second 0, or None if the file is not a decodable 720p video."""
    try:
        raw = run(['ffmpeg', '-v', 'error', '-i', path, '-an', '-t', '1', '-vf', 'extractplanes=y',
                   '-fps_mode', 'passthrough', '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1'], timeout=120)
        frames = np.frombuffer(raw, np.uint8).reshape(-1, HEIGHT, WIDTH)
        return np.unpackbits(np.frombuffer(sample_codeword(frames[:60])[0], np.uint8))
    except (subprocess.SubprocessError, ValueError):
        return None


def match_downloads(downloads, kit):
    """Map kit video name -> file: by file name, else by nearest window-0 codeword.

    The fingerprint fallback handles renamed files (e.g. YouTube titles or chat uploads);
    random data differs in ~1020 of 2040 bits, so a match needs well under that.
    """
    files = sorted(p for p in Path(downloads).iterdir() if p.is_file()
                   and p.suffix.lower() in ('', '.mp4', '.mov', '.webm', '.mkv'))
    found, unmatched = {}, []
    for path in files:
        stem = path.stem.lower().replace(' ', '-').replace('_', '-')
        names = [n for n in kit['videos'] if n in stem]
        if len(names) == 1 and names[0] not in found:
            found[names[0]] = path
        else:
            unmatched.append(path)
    truth = {n: np.unpackbits(np.frombuffer(encode_packet(
        v['packets']['0']['kind'], bytes.fromhex(v['packets']['0']['snapshot']),
        bytes.fromhex(v['packets']['0']['payload'])), np.uint8))
        for n, v in kit['videos'].items() if n not in found}
    for path in unmatched:
        bits = first_window_bits(path)
        if bits is None or not truth:
            continue
        name, distance = min(((n, int((bits != t).sum())) for n, t in truth.items()),
                             key=lambda item: item[1])
        if distance < 600:
            found[name] = path
            truth.pop(name)
    return found


def check_one(path, video, index):
    info = media_info(path)
    row = {'file': Path(path).name, 'sha256': sha256(path), 'media': info}
    if (info['width'], info['height']) != (WIDTH, HEIGHT):
        row['status'] = 'unsupported'
        row['reason'] = f"rendition is {info['width']}x{info['height']}; dct-v1 needs 1280x720"
        return row
    fps_out = float(Fraction(info['avg_frame_rate']))
    frames, windows = window_diagnostics(path, video, fps_out)
    exact = sum(w.get('exact') is True for w in windows.values())
    errors = [w['raw_bit_errors'] for w in windows.values() if 'raw_bit_errors' in w]
    row.update(frames=frames, expected_frames=SECONDS * video['fps'], fps_out=fps_out,
               windows=windows, exact_windows=exact, total_windows=len(windows),
               raw_bit_errors={'max': max(errors, default=None),
                               'mean': float(np.mean(errors)) if errors else None,
                               'of_bits': 2040},
               readback=readback(path, video, index))
    ok = exact == len(windows)
    row['status'] = 'passed' if ok and any(
        m['exact'] == m['total'] for m in row['readback'].values()) else (
        'windows-only' if ok else 'failed')
    return row


def check(kit_dir, downloads, report_path, include_uploads=False):
    kit_dir = Path(kit_dir).resolve()
    kit = json.loads((kit_dir / 'expected.json').read_text())
    report = {'schema_version': 1, 'source': 'uploads (control)' if include_uploads
              else str(downloads), 'videos': {}}
    found = {} if include_uploads else match_downloads(downloads, kit)
    for name, video in kit['videos'].items():
        index = kit_dir / f'{name}.index.json'
        path = (kit_dir / 'upload' / f'{name}.mp4') if include_uploads else found.get(name)
        if path is None:
            report['videos'][name] = {'status': 'missing'}
            continue
        try:
            report['videos'][name] = check_one(path, video, index)
        except Exception as exc:
            report['videos'][name] = {'status': 'failed', 'error': f'{type(exc).__name__}: {exc}'}
        print(summary_line(name, report['videos'][name]), file=sys.stderr)
    report['provenance'] = provenance()
    save_json(Path(report_path), report)
    return report


def summary_line(name, row):
    if 'exact_windows' not in row:
        return f"{name}: {row['status']} {row.get('reason') or row.get('error') or ''}".strip()
    m, r = row['media'], row['readback']
    return (f"{name}: {row['status']} | {m['codec_name']} {m['width']}x{m['height']} "
            f"{row['fps_out']:.3g}fps {int(m.get('bit_rate') or 0) // 1000} kb/s, "
            f"keyframes {m['keyframe_interval_s']} | windows {row['exact_windows']}/"
            f"{row['total_windows']} exact, raw bit errors max {row['raw_bit_errors']['max']} "
            f"mean {row['raw_bit_errors']['mean']:.1f}/2040 | records external "
            f"{r['external']['exact']}/{r['external']['total']}, embedded "
            f"{r['embedded']['exact']}/{r['embedded']['total']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    maker = sub.add_parser('make', help='Build the upload kit')
    maker.add_argument('--output', type=Path, required=True, help='New kit directory')
    maker.add_argument('--corpus', type=Path,
                       help='Prepared corpus manifest; adds its clips at 24 fps, small payload')
    checker = sub.add_parser('check', help='Analyze downloaded provider renditions')
    checker.add_argument('--kit', type=Path, required=True)
    source = checker.add_mutually_exclusive_group(required=True)
    source.add_argument('--downloads', type=Path, help='Folder with the downloaded videos')
    source.add_argument('--control', action='store_true',
                        help='Check the kit\'s own upload files (expects all exact)')
    checker.add_argument('--report', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'make':
        variants, sources = list(DEFAULT_VARIANTS), {}
        if args.corpus:
            manifest = load_corpus(args.corpus)
            for clip in manifest['clips']:
                sources[clip['id']] = str(args.corpus.parent / clip['path'])
                variants.append((clip['id'], 24, 'small'))
        make(args.output, variants, sources)
        return 0
    report = check(args.kit, args.downloads, args.report, args.control)
    return 0 if all(v['status'] == 'passed' for v in report['videos'].values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
