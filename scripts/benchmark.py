"""Reproducible local HTTP/read, H.264 robustness and matched-pipeline quality experiment."""

import argparse
import functools
import hashlib
import http.server
import json
import re
import shutil
import subprocess
import threading
from dataclasses import asdict
from pathlib import Path

from streaming_db.index import build_snapshot
from streaming_db.media import cover_profile, encode_media
from streaming_db.store import VideoStore, encode

RECORDS = {'a:first': bytes(range(128)), 'm:middle': b'rarely changing records' * 20,
           'z:last': b'last-window-data' * 8}


def transcode(source: Path, output: Path, fps: int, crf: int):
    output.mkdir()
    subprocess.run([
        'ffmpeg', '-v', 'error', '-protocol_whitelist', 'file,crypto,data', '-threads', '1',
        '-i', str(source / 'video.m3u8'), '-map', '0:v:0', '-map', '0:a?',
        '-c:v', 'libx264', '-preset', 'fast', '-crf', str(crf), '-threads', '2',
        '-g', str(fps), '-keyint_min', str(fps), '-sc_threshold', '0', '-c:a', 'aac',
        '-f', 'hls', '-hls_time', '1', '-hls_playlist_type', 'vod',
        '-hls_flags', 'independent_segments', '-hls_segment_filename',
        str(output / 'seg-%06d.ts'), str(output / 'video.m3u8'),
    ], check=True, timeout=300)
    if (source / 'index.json').exists():
        shutil.copyfile(source / 'index.json', output / 'index.json')


def quality(reference: Path, marked: Path) -> dict:
    result = subprocess.run([
        'ffmpeg', '-hide_banner', '-nostats', '-threads', '1',
        '-protocol_whitelist', 'file,crypto,data', '-i', str(reference / 'video.m3u8'),
        '-threads', '1', '-protocol_whitelist', 'file,crypto,data',
        '-i', str(marked / 'video.m3u8'), '-filter_complex_threads', '1',
        '-filter_complex', '[0:v]split[a][b];[1:v]split[c][d];[a][c]ssim[s];[b][d]psnr[p]',
        '-map', '[s]', '-map', '[p]', '-an', '-f', 'null', '-',
    ], capture_output=True, check=True, timeout=180)
    text = result.stderr.decode()
    ssim = re.search(r'SSIM.*All:([\d.]+)', text)
    psnr = re.search(r'PSNR.*average:([\d.]+|inf)', text)
    if ssim is None or psnr is None:
        raise RuntimeError('FFmpeg did not report quality metrics')
    return {'ssim_all': float(ssim[1]), 'psnr_db': psnr[1],
            'scope': 'whole clip, including windows without data; not a perceptual guarantee'}


def checks(base: str, folder: Path) -> dict:
    result = {}
    for mode in ('external', 'embedded', 'hybrid'):
        try:
            reader = VideoStore(f'{base}/{folder.name}/video.m3u8', mode=mode)
            recovered = {key: reader.get(key) for key in RECORDS}
            ok = recovered == RECORDS
            late = VideoStore(f'{base}/{folder.name}/video.m3u8', mode=mode)
            ok = (late.get('z:last') == RECORDS['z:last']) and ok
            result[mode] = {'ok': ok, 'all_records': asdict(reader.stats),
                            'cold_last_record': asdict(late.stats)}
        except (ValueError, OSError) as exc:
            result[mode] = {'ok': False, 'error': str(exc)}
    return result


def run(cover: Path, output: Path) -> dict:
    fps, slots = cover_profile(cover)
    # Preflight before allocating output or running long encodes.
    build_snapshot(RECORDS, slots, 'hybrid')
    output.mkdir()
    reference = output / 'reference'
    reference.mkdir()
    encode_media(cover, reference, {}, fps, slots)
    encode(cover, RECORDS, output / 'baseline')

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(
        ('127.0.0.1', 0), functools.partial(Handler, directory=str(output)))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f'http://127.0.0.1:{server.server_port}'
    report = {'profile': 'dct-v1', 'input': str(cover), 'input_sha256': _file_hash(cover),
              'transport': 'HTTP HLS VOD, loopback; bytes count response bodies, not HTTP/TCP headers',
              'fps': fps, 'seconds': slots, 'payload_bytes': sum(map(len, RECORDS.values())),
              'cases': {}, 'quality': {}, 'media_bytes': {}}
    try:
        report['cases']['baseline'] = checks(base, output / 'baseline')
        report['quality']['baseline'] = quality(reference, output / 'baseline')
        for crf in (18, 23, 28):
            marked, clean = output / f'crf{crf}', output / f'clean-crf{crf}'
            transcode(output / 'baseline', marked, fps, crf)
            transcode(reference, clean, fps, crf)
            report['cases'][f'crf{crf}'] = checks(base, marked)
            report['quality'][f'crf{crf}'] = quality(clean, marked)
        for folder in output.iterdir():
            if folder.is_dir():
                report['media_bytes'][folder.name] = sum(p.stat().st_size for p in folder.glob('*.ts'))
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
    report['target_met'] = all(result['ok'] for name in ('baseline', 'crf18', 'crf23')
                               for result in report['cases'][name].values())
    (output / 'report.json').write_text(json.dumps(report, indent=2))
    return report


def _file_hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cover', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='New output directory')
    args = parser.parse_args(argv)
    report = run(args.cover.resolve(), args.output.resolve())
    print(json.dumps(report, indent=2))
    return 0 if report['target_met'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
