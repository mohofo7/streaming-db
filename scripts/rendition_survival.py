"""Which codec profile survives a platform's lower renditions, and at what cost.

For each profile, encode one snapshot from the cover (dct-v1 targets 720p only, dct-rend-v1
targets the lowest requested rendition), then re-encode it the way a platform's ladder
would: scale to each rendition height and compress with libx264 at a capped bitrate, as
2-second fMP4 HLS. Per rendition and bitrate it measures:

* raw bit error rate before Reed-Solomon, and how many windows still decode;
* an end-to-end cold read of every record through ``VideoStore`` (embedded mode, no
  sidecar, profile detected from the media) where the profile accepts that rendition;

and once per profile the luma PSNR/SSIM of the marked snapshot against the cover.
dct-v1's reader refuses renditions below 720p; its raw numbers there come from upscaling
the rendition back to 1280x720 (bicubic) and are labelled ``v1_read_by_upscaling``.

    python scripts/rendition_survival.py --cover cover.mp4 --cover-label "synthetic testsrc2" \
        --output /tmp/runs/renditions.json
"""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.benchmark import provenance  # noqa: E402
from streaming_db.codec import (  # noqa: E402
    PROFILES, SAMPLES_PER_WINDOW, DCTCodec, profile_for_renditions)
from streaming_db.index import build_snapshot  # noqa: E402
from streaming_db.media import cover_profile, luma_filter  # noqa: E402
from streaming_db.packet import CODEWORD_SIZE, IntegrityError, decode_packet, encode_packet  # noqa: E402
from streaming_db.store import VideoStore, _encode  # noqa: E402

SIZES = {360: (640, 360), 480: (854, 480), 720: (1280, 720)}
DEFAULT_LADDER = {360: [150, 250, 400, 700, 1000], 480: [250, 400, 700, 1000, 1500],
                  720: [500, 800, 1500, 2500]}  # kbit/s


def run(argv, timeout=600):
    return subprocess.run([str(a) for a in argv], capture_output=True, check=True,
                          timeout=timeout).stdout


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def records_for(slots, size, seed=7):
    """As many fixed-size random records as the snapshot layout fits."""
    rng = np.random.default_rng(seed)
    for count in range(slots, 0, -1):
        records = {f'r{i:03}': rng.bytes(size) for i in range(count)}
        try:
            build_snapshot(records, slots, 'hybrid')
            return records
        except ValueError:
            continue
    raise ValueError('Cover too short for any record')


def quality(reference, distorted):
    """Luma PSNR and SSIM of `distorted` against `reference` (same size and frame count)."""
    out = subprocess.run(['ffmpeg', '-v', 'info', '-i', str(distorted), '-i', str(reference),
                          '-lavfi', '[0:v]extractplanes=y[a];[1:v]extractplanes=y[b];'
                          '[a][b]psnr;[0:v]extractplanes=y[c];[1:v]extractplanes=y[d];[c][d]ssim',
                          '-f', 'null', '-'], capture_output=True, text=True, check=True,
                         timeout=600).stderr
    psnr = float(re.search(r'PSNR .*average:([\d.inf]+)', out).group(1))
    ssim = float(re.search(r'SSIM .*All:([\d.]+)', out).group(1))
    return {'psnr_db': psnr, 'ssim': ssim}


def transcode(snapshot, folder, height, kbps, fps):
    width, _ = SIZES[height]
    folder.mkdir()
    run(['ffmpeg', '-v', 'error', '-i', snapshot / 'video.m3u8', '-an',
         '-vf', f'scale={width}:{height}:flags=bicubic', '-c:v', 'libx264',
         '-preset', 'medium', '-b:v', f'{kbps}k', '-maxrate', f'{kbps}k',
         '-bufsize', f'{2 * kbps}k', '-g', str(2 * fps), '-pix_fmt', 'yuv420p',
         '-f', 'hls', '-hls_time', '2', '-hls_playlist_type', 'vod',
         '-hls_segment_type', 'fmp4', '-hls_segment_filename', folder / 's%03d.m4s',
         folder / 'video.m3u8'])
    media = sum(p.stat().st_size for p in folder.iterdir() if p.suffix in ('.m4s', '.mp4'))
    return media


def window_errors(manifest, width, height, codec, truth, fps, upscale):
    """Raw bit errors per window (pre-RS) and whether each window's packet decodes."""
    if upscale:
        chain = 'scale=1280:720:flags=bicubic,format=gray'
    else:
        chain, _ = luma_filter(codec, width, height)
    grid_w, grid_h = codec.base
    raw = run(['ffmpeg', '-v', 'error', '-i', manifest, '-an', '-vf', chain,
               '-fps_mode', 'passthrough', '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1'])
    frames = np.frombuffer(raw, np.uint8).reshape(-1, grid_h, grid_w)
    rows = []
    for slot, codeword in truth.items():
        window = frames[slot * fps:(slot + 1) * fps]
        picks = window[np.linspace(0, len(window) - 1, min(SAMPLES_PER_WINDOW, len(window)),
                                   dtype=int)]
        bits = codec.window_bits(picks)
        errors = int(np.unpackbits(np.bitwise_xor(
            np.frombuffer(bits, np.uint8), np.frombuffer(codeword, np.uint8))).sum())
        try:
            ok = decode_packet(bits) is not None
        except IntegrityError:
            ok = False
        rows.append((errors, ok))
    errors = [e for e, _ in rows]
    return {'windows': len(rows), 'bits_per_window': CODEWORD_SIZE * 8,
            'bit_error_rate': sum(errors) / (len(rows) * CODEWORD_SIZE * 8),
            'max_bit_errors_in_a_window': max(errors),
            'windows_decoded': sum(ok for _, ok in rows)}


def cold_read(manifest, records):
    """Every record through a new embedded-mode reader (no sidecar, profile detected)."""
    start = time.monotonic()
    correct, failures = 0, {}
    for key, value in records.items():
        try:
            correct += VideoStore(manifest, mode='embedded').get(key) == value
        except (IntegrityError, KeyError, ValueError) as exc:
            failures[type(exc).__name__] = failures.get(type(exc).__name__, 0) + 1
    return {'records': len(records), 'records_correct': correct, 'failures': failures,
            'seconds': round(time.monotonic() - start, 2)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--cover', type=Path, required=True)
    parser.add_argument('--cover-label', required=True,
                        help='What the cover is, e.g. "synthetic FFmpeg testsrc2"')
    parser.add_argument('--output', type=Path, required=True, help='New JSON file')
    parser.add_argument('--renditions', default='360,480,720')
    parser.add_argument('--ladder', type=json.loads,
                        help='JSON {"360": [kbps, ...], ...}; default sweeps typical ladders')
    parser.add_argument('--record-size', type=int, default=150)
    args = parser.parse_args(argv)
    if args.output.exists():
        raise SystemExit(f'{args.output} exists')
    heights = [int(h) for h in args.renditions.split(',')]
    ladder = ({int(k): v for k, v in args.ladder.items()} if args.ladder
              else {h: DEFAULT_LADDER[h] for h in heights})
    fps, slots = cover_profile(args.cover)
    records = records_for(slots, args.record_size)
    report = {'schema_version': 1, 'cover': {
        'label': args.cover_label, 'path': str(args.cover), 'sha256': sha256(args.cover),
        'fps': fps, 'seconds': slots},
        'records': {'count': len(records), 'bytes_each': args.record_size},
        'transcode': 'libx264 preset medium, capped bitrate (maxrate = b, bufsize = 2b), '
                     'bicubic scale, GOP 2 s, 2 s fMP4 HLS segments',
        'profiles': {}}
    with tempfile.TemporaryDirectory(prefix='renditions-') as scratch:
        scratch = Path(scratch)
        clean = scratch / 'clean.mp4'
        # The same libx264 CRF 18 pass the encoder uses, without data, as the quality floor.
        run(['ffmpeg', '-v', 'error', '-i', args.cover, '-an', '-t', slots, '-vf', f'fps={fps}',
             '-c:v', 'libx264', '-preset', 'fast', '-crf', '18', '-g', fps, '-pix_fmt',
             'yuv420p', clean])
        report['clean_reencode_quality'] = quality(args.cover, clean)
        for profile in ('dct-v1', profile_for_renditions(heights)):
            if profile in report['profiles']:
                continue
            targets = [720] if profile == 'dct-v1' else heights
            snapshot = scratch / profile
            _, layout = _encode(args.cover, records, snapshot, 'hybrid', renditions=targets)
            truth = {slot: encode_packet(p.kind, p.snapshot, p.payload)
                     for slot, p in layout.packets.items()}
            spec = PROFILES[profile]
            entry = {'targets': targets, 'analysis_grid': list(spec.base),
                     'coefficient_pairs': [list(p) for p in spec.pairs],
                     'repetitions': spec.repetitions, 'strength': spec.strength,
                     'payload_bytes_per_window': len(truth[0]) * spec.lanes,
                     'windows_used': len(truth),
                     'marked_quality': quality(args.cover, snapshot / 'video.m3u8'),
                     'renditions': []}
            codec = DCTCodec(profile)
            for height in heights:
                for kbps in ladder[height]:
                    folder = scratch / f'{profile}-{height}-{kbps}'
                    media = transcode(snapshot, folder, height, kbps, fps)
                    upscale = not spec.accepts(*SIZES[height])
                    row = {'height': height, 'size': list(SIZES[height]), 'target_kbps': kbps,
                           'measured_kbps': round(media * 8 / slots / 1000, 1),
                           'raw': window_errors(folder / 'video.m3u8', *SIZES[height], codec,
                                                truth, fps, upscale)}
                    if upscale:
                        row['raw']['v1_read_by_upscaling'] = True
                        row['read'] = 'reader refuses this rendition for this profile'
                    else:
                        row['read'] = cold_read(folder / 'video.m3u8', records)
                    entry['renditions'].append(row)
                    print(profile, height, kbps, json.dumps(row), flush=True)
                    shutil.rmtree(folder)
            report['profiles'][profile] = entry
    report['provenance'] = provenance()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x') as out:
        json.dump(report, out, indent=1)
        out.write('\n')


if __name__ == '__main__':
    main()
