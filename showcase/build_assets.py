"""Build the showcase's media and measured numbers. Run from the repo root:

    python showcase/build_assets.py

Writes showcase/public/media/: original.mp4, data.mp4, index.json, indices.json,
delta.png and stats.json. Every number the page shows comes from stats.json.
"""
import base64
import json
import platform
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.provider_survival import range_server  # noqa: E402
from streaming_db.codec import DCTCodec  # noqa: E402
from streaming_db.store import VideoStore, encode  # noqa: E402

OUT = ROOT / 'showcase' / 'public' / 'media'
SECONDS, FPS = 12, 24
RECORDS = {
    'hello': b'Hello from inside the pixels. This sentence rode through an H.264 encode as DCT coefficients.',
    'planet:mars': json.dumps({'name': 'Mars', 'moons': ['Phobos', 'Deimos'], 'day_hours': 24.6,
                               'gravity_ms2': 3.72}).encode(),
    'user:ada': json.dumps({'id': 1815, 'name': 'Ada Lovelace', 'role': 'analyst',
                            'notes': 'first published algorithm, 1843'}).encode(),
    'poem:ozymandias': (
        'I met a traveller from an antique land, Who said: Two vast and trunkless legs of stone '
        'Stand in the desert. Near them, on the sand, Half sunk a shattered visage lies, whose frown, '
        'And wrinkled lip, and sneer of cold command, Tell that its sculptor well those passions read '
        'Which yet survive, stamped on these lifeless things, The hand that mocked them, and the heart '
        'that fed; And on the pedestal, these words appear: My name is Ozymandias, King of Kings; '
        'Look on my Works, ye Mighty, and despair! Nothing beside remains. Round the decay Of that '
        'colossal Wreck, boundless and bare The lone and level sands stretch far away. '
        '(Percy Bysshe Shelley, 1818)').encode(),
}


def ff(*args):
    return subprocess.run(['ffmpeg', '-hide_banner', '-v', 'info', '-y', *args],
                          check=True, capture_output=True, text=True).stderr


def quality(video, reference):
    log = ff('-i', video, '-i', reference, '-lavfi', '[0:v][1:v]psnr;[0:v][1:v]ssim', '-f', 'null', '-')
    return {'psnr_y': float(re.search(r'PSNR y:([\d.]+)', log)[1]),
            'ssim_y': float(re.search(r'SSIM Y:([\d.]+)', log)[1])}


def luma(video, t):
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(t), '-i', video, '-frames:v', '1',
                          '-f', 'rawvideo', '-pix_fmt', 'gray', '-'], check=True, capture_output=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(720, 1280)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        cover = tmp / 'cover.mp4'
        # Same generator and settings as scripts/provider_survival.py covers.
        ff('-f', 'lavfi', '-i', f'mandelbrot=s=1280x720:r={FPS}', '-an', '-t', str(SECONDS),
           '-c:v', 'libx264', '-crf', '12', '-preset', 'fast', '-pix_fmt', 'yuv420p', str(cover))
        started = time.perf_counter()
        encode(cover, RECORDS, tmp / 'snap', mode='hybrid')
        encode_seconds = time.perf_counter() - started
        # Remux only (no re-encode): the pixels in data.mp4 are the encoder's output.
        ff('-allowed_extensions', 'ALL', '-i', str(tmp / 'snap' / 'video.m3u8'), '-c', 'copy',
           '-movflags', '+faststart', str(OUT / 'data.mp4'))
        # The original gets the encoder's own x264 settings (crf 18, preset fast) without data.
        ff('-i', str(cover), '-c:v', 'libx264', '-preset', 'fast', '-crf', '18', '-pix_fmt', 'yuv420p',
           '-movflags', '+faststart', str(OUT / 'original.mp4'))
        (OUT / 'index.json').write_bytes((tmp / 'snap' / 'index.json').read_bytes())

        stats = {
            'generated': time.strftime('%Y-%m-%d'),
            'machine': f'{platform.system()} {platform.machine()}, Python {platform.python_version()}',
            'seconds': SECONDS, 'fps': FPS,
            'records': len(RECORDS), 'record_bytes': sum(map(len, RECORDS.values())),
            'encode_seconds': round(encode_seconds, 2),
            'bytes': {'original': (OUT / 'original.mp4').stat().st_size,
                      'data': (OUT / 'data.mp4').stat().st_size},
            'quality_vs_cover': {'original': quality(str(OUT / 'original.mp4'), str(cover)),
                                 'data': quality(str(OUT / 'data.mp4'), str(cover))},
            'reads': {},
        }

        # What the encoder writes into one frame before H.264: embed(frame) - frame, slot 3 ('hello').
        codec = DCTCodec()
        frame = luma(str(cover), 3.5)
        from streaming_db.packet import encode_packet
        delta = codec.embed(frame, encode_packet(4, b'\0' * 16, b'x' * 100)).astype(np.int16) - frame
        stats['delta'] = {'max_abs': int(np.abs(delta).max()),
                          'changed_pixels_pct': round(float((delta != 0).mean() * 100), 1),
                          'blocks_used': int(codec.indices.size),
                          'blocks_total': 1280 * 720 // 64}
        img = np.clip(128 + delta.astype(np.int32) * 8, 0, 255).astype(np.uint8)
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'gray', '-s', '1280x720',
                        '-i', '-', str(OUT / 'delta.png')], input=img.tobytes(), check=True)

        (OUT / 'indices.json').write_text(json.dumps(codec.indices.tolist()))
        with range_server(OUT) as base:
            for key, value in RECORDS.items():
                reader = VideoStore(f'{base}/data.mp4', mode='embedded')
                got = reader.get(key)
                assert got == value, key
                s = vars(reader.stats)
                stats['reads'][key] = {'bytes': len(value), 'bytes_received': s['bytes_received'],
                                       'frames_decoded': s['frames_decoded'],
                                       'requests': len(s['requests']), 'slots': s['segment_slots'],
                                       'seconds': round(s['elapsed_seconds'], 2)}
        stats['records_b64'] = {k: base64.b64encode(v).decode() for k, v in RECORDS.items()}
    (OUT / 'stats.json').write_text(json.dumps(stats, indent=1))
    print(json.dumps({k: v for k, v in stats.items() if k != 'records_b64'}, indent=1))


if __name__ == '__main__':
    main()
