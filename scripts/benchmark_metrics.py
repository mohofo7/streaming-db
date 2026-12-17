"""Benchmark-only measurements; no reader/codec policy changes."""

import functools
import http.server
import json
import math
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from streaming_db.codec import DCTCodec
from streaming_db.packet import decode_packet, encode_packet


class MissingTool(RuntimeError):
    """A required media executable is not installed."""


def save_json(path, value):
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')
    temporary.replace(path)


def command(argv, logs, label, timeout):
    """Persist argv and stderr even on timeout/nonzero exit."""
    logs.mkdir(exist_ok=True, parents=True)
    metadata = {'argv': list(map(str, argv)), 'timeout_seconds': timeout, 'status': 'running'}
    path = logs / f'{label}.json'
    save_json(path, metadata)
    start = time.monotonic()
    try:
        with (logs / f'{label}.stderr').open('wb') as stderr:
            result = subprocess.run(metadata['argv'], stdout=subprocess.PIPE, stderr=stderr,
                                    timeout=timeout, check=True)
        metadata.update(status='passed', returncode=result.returncode)
        return result.stdout
    except subprocess.TimeoutExpired:
        metadata['status'] = 'timed_out'
        raise
    except subprocess.CalledProcessError as exc:
        metadata.update(status='failed', returncode=exc.returncode)
        raise
    except FileNotFoundError as exc:
        metadata.update(status='unsupported', error=str(exc))
        raise MissingTool(f'Executable not found: {metadata["argv"][0]}') from exc
    except OSError as exc:
        metadata.update(status='failed', error=str(exc))
        raise
    finally:
        metadata['elapsed_seconds'] = time.monotonic() - start
        save_json(path, metadata)


def packet_diagnostic(observed, expected):
    truth = encode_packet(expected.kind, expected.snapshot, expected.payload)
    if len(observed) != len(truth):
        raise ValueError('Expected a complete observed codeword')
    delta = np.bitwise_xor(np.frombuffer(observed, np.uint8), np.frombuffer(truth, np.uint8))
    result = {'raw_bit_errors': int(np.unpackbits(delta).sum()),
              'raw_symbol_errors': int(np.count_nonzero(delta)), 'total_bits': 2040,
              'total_symbols': 255, 'ecc_decoded': False, 'exact': False,
              'post_ecc_bit_errors': None, 'post_ecc_symbol_errors': None,
              'recovered': None, 'observed_hex': observed.hex()}
    try:
        packet = decode_packet(observed)
        corrected = encode_packet(packet.kind, packet.snapshot, packet.payload)
        post = np.bitwise_xor(np.frombuffer(corrected, np.uint8), np.frombuffer(truth, np.uint8))
        result.update(ecc_decoded=True, exact=packet == expected,
                      post_ecc_bit_errors=int(np.unpackbits(post).sum()),
                      post_ecc_symbol_errors=int(np.count_nonzero(post)),
                      recovered={'kind': packet.kind, 'snapshot': packet.snapshot.hex(),
                                 'payload_hex': packet.payload.hex()})
        result['status'] = 'passed' if result['exact'] else 'failed'
    except ValueError as exc:
        result.update(status='failed', error=str(exc))
    return result


def sample_codeword(frames, codec=None):
    if not 1 <= len(frames) <= 60:
        raise ValueError('Expected 1..60 bounded window frames')
    codec = codec or DCTCodec()
    indices = np.linspace(0, len(frames) - 1, min(8, len(frames)), dtype=int)
    if hasattr(codec, 'window_scores'):
        scores = codec.window_scores(frames[indices])
    else:
        scores = np.zeros(2040, dtype=np.float32)
        for index in indices:
            scores += codec.scores(frames[index])
    return np.packbits(scores > 0).tobytes(), len(indices)


def aggregate_quality(rows):
    if not rows or any(r['samples'] <= 0 or not math.isfinite(r['mse'])
                       or r['mse'] < 0 or not math.isfinite(r['ssim']) for r in rows):
        raise ValueError('Quality needs nonempty finite measured samples')
    samples = sum(r['samples'] for r in rows)
    mse = sum(r['mse'] * r['samples'] for r in rows) / samples
    return {'mse': mse, 'ssim': sum(r['ssim'] * r['samples'] for r in rows) / samples,
            'psnr_db': 'inf' if mse == 0 else 10 * math.log10(255 ** 2 / mse),
            'samples': samples, 'frames': len(rows)}


def matched_quality(clean, marked, occupied, logs, timeout):
    def profile(path, label):
        data = command(['ffprobe', '-v', 'error', '-threads', '1', '-count_frames',
                        '-select_streams', 'v:0', '-show_entries',
                        'stream=width,height,avg_frame_rate,nb_read_frames', '-of', 'json',
                        str(path)], logs, label, timeout)
        return json.loads(data)['streams'][0]
    left, right = profile(clean, 'probe-clean'), profile(marked, 'probe-marked')
    if left != right:
        raise ValueError('Matched media is not aligned in dimensions/frame rate/frame count')
    from fractions import Fraction
    fps = float(Fraction(left['avg_frame_rate']))
    ssim_path, psnr_path = (logs / 'ssim.txt').resolve(), (logs / 'psnr.txt').resolve()
    command(['ffmpeg', '-hide_banner', '-nostats', '-threads', '1',
             '-protocol_whitelist', 'file,crypto,data', '-i', str(clean), '-threads', '1',
             '-protocol_whitelist', 'file,crypto,data', '-i', str(marked),
             '-filter_complex_threads', '1', '-filter_complex',
             f'[0:v]settb=expr=1/{fps},setpts=N,split[a][b];'
             f'[1:v]settb=expr=1/{fps},setpts=N,split[c][d];'
             f'[a][c]ssim=stats_file={ssim_path}[s];'
             f'[b][d]psnr=stats_file={psnr_path}[p]',
             '-map', '[s]', '-map', '[p]', '-an', '-f', 'null', '-'],
            logs, 'quality', timeout)
    ssims = [float(x) for x in re.findall(r'All:([-\d.e+]+)', ssim_path.read_text())]
    mses = [float(x) for x in re.findall(r'mse_avg:([-\d.e+]+)', psnr_path.read_text())]
    if len(ssims) != len(mses) or len(ssims) != int(left['nb_read_frames']):
        raise ValueError('Missing quality frame measurements')
    pixels = left['width'] * left['height'] * 3 // 2
    rows = [{'ssim': s, 'mse': m, 'samples': pixels} for s, m in zip(ssims, mses)]
    windows = {}
    for slot in occupied:
        subset = rows[round(slot * fps):round((slot + 1) * fps)]
        if len(subset) != round(fps):
            raise ValueError('Incomplete occupied quality window')
        windows[str(slot)] = aggregate_quality(subset)
    occupied_rows = [row for i, row in enumerate(rows) if int(i / fps) in occupied]
    return {'status': 'passed', 'alignment': left, 'whole_clip': aggregate_quality(rows),
            'occupied': aggregate_quality(occupied_rows), 'windows': windows,
            'worst_ssim_window': min(windows, key=lambda k: windows[k]['ssim']),
            'worst_psnr_window': max(windows, key=lambda k: windows[k]['mse']),
            'scope': 'matched transformed clean/marked YUV420, not human imperceptibility'}


class BodyLedger:
    def __init__(self):
        self.condition = threading.Condition()
        self.active = 0
        self.events = []

    def snapshot(self):
        with self.condition:
            if not self.condition.wait_for(lambda: self.active == 0, timeout=30):
                raise TimeoutError('HTTP response accounting did not settle')
            return len(self.events)

    def since(self, index):
        self.snapshot()
        events = self.events[index:]
        return {'body_bytes': sum(e['body_bytes'] for e in events),
                'requests': len(events), 'responses': events}


@contextmanager
def measured_server(root):
    ledger = BodyLedger()

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def end_headers(self):
            super().end_headers()
            self.body_started = True

        def do_GET(self):
            self.body_started, self.body_bytes, self.response_status = False, 0, None
            original = self.wfile
            handler = self

            class Writer:
                def write(self, data):
                    count = original.write(data)
                    if handler.body_started:
                        handler.body_bytes += count
                    return count

                def __getattr__(self, name):
                    return getattr(original, name)

            with ledger.condition:
                ledger.active += 1
            self.wfile = Writer()
            try:
                if not self.send_range():
                    super().do_GET()
                self.wfile.flush()
            finally:
                self.wfile = original
                with ledger.condition:
                    ledger.events.append({'path': self.path, 'status': self.response_status,
                                          'body_bytes': self.body_bytes})
                    ledger.active -= 1
                    ledger.condition.notify_all()

        def send_range(self):
            """Single 'bytes=a-b' Range (SimpleHTTPRequestHandler ignores it); True if served."""
            match = re.fullmatch(r'bytes=(\d+)-(\d*)', self.headers.get('Range', ''))
            path = Path(self.translate_path(self.path))
            if not match or not path.is_file():
                return False
            raw = path.read_bytes()
            start = int(match[1])
            end = min(int(match[2] or len(raw) - 1), len(raw) - 1)
            if start > end:
                return False
            body = raw[start:end + 1]
            self.send_response(206)
            self.send_header('Content-Range', f'bytes {start}-{end}/{len(raw)}')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('ETag', f'"{path.stat().st_mtime_ns}-{len(raw)}"')
            self.end_headers()
            self.wfile.write(body)
            return True

        def send_response(self, code, message=None):
            self.response_status = code
            super().send_response(code, message)

    server = http.server.ThreadingHTTPServer(
        ('127.0.0.1', 0), functools.partial(Handler, directory=str(root)))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', ledger
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
