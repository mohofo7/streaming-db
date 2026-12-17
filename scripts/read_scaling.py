"""E1: bytes, requests and time for one cold record lookup vs full media size, as slots grow."""

import argparse
import json
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.benchmark import provenance  # noqa: E402
from scripts.benchmark_metrics import measured_server  # noqa: E402
from scripts.provider_survival import make_cover  # noqa: E402
from streaming_db.index import MODES, CapacityExceeded, build_snapshot  # noqa: E402
from streaming_db.providers.base import as_mp4  # noqa: E402
from streaming_db.store import VideoStore, _encode  # noqa: E402

TRANSPORTS = ('hls', 'mp4')
COVER = 'synthetic testsrc2 1280x720 24fps'


def records_for(n, value_size=32, seed=0):
    rng = random.Random(seed)
    return {f'r:{i:06d}': rng.randbytes(value_size) for i in range(n)}


def _fits(n, slots, mode, value_size):
    try:
        build_snapshot(records_for(n, value_size), slots, mode)
        return True
    except CapacityExceeded:
        return False


def max_records(slots, mode, value_size=32):
    """Largest n that fits: double until it overflows, then binary search."""
    lo, hi = 0, 1
    while _fits(hi, slots, mode, value_size):
        lo, hi = hi, hi * 2
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if _fits(mid, slots, mode, value_size) else (lo, mid)
    return lo


def _lookup(url, mode, key, expected, ledger, occupied):
    index = ledger.snapshot()
    started = time.monotonic()
    row = {'key': key, 'exact': False, 'bytes': 0, 'requests': 0, 'segment_slots': [],
           'seconds': 0.0, 'status': 'failed'}
    reader = None
    try:
        reader = VideoStore(url, mode=mode)  # new store: cold
        row['exact'] = reader.get(key) == expected
    except Exception as exc:  # a failed read is data, not a crash
        row['error'] = f'{type(exc).__name__}: {exc}'
    row['seconds'] = time.monotonic() - started
    server = ledger.since(index)
    row.update(bytes=server['body_bytes'], requests=server['requests'])
    if reader is not None:
        row['segment_slots'] = list(reader.stats.segment_slots)
        if server['body_bytes'] != reader.stats.bytes_received:
            row['error'] = 'server/client byte counts differ'
        elif set(row['segment_slots']) - set(occupied):
            row['error'] = 'read slots outside occupied windows'
    row['status'] = 'passed' if row['exact'] and 'error' not in row else 'failed'
    return row


def run_point(cover, slots, records, mode, transport, work, lookups, seed):
    work = Path(work)
    values = records_for(records)
    manifest, layout = _encode(cover, values, Path(tempfile.mkdtemp(dir=work)) / 'snap', mode)
    folder = manifest.parent
    if transport == 'mp4':
        with as_mp4(manifest) as video:
            shutil.copyfile(video, folder / 'snapshot.mp4')
        media = [folder / 'snapshot.mp4']
        name = 'snapshot.mp4'
    else:
        media = [p for p in folder.iterdir() if p.name != 'index.json']
        name = 'video.m3u8'
    keys = random.Random(seed).sample(sorted(values), min(lookups, len(values)))
    with measured_server(folder.parent) as (base, ledger):
        rows = [_lookup(f'{base}/snap/{name}', mode, key, values[key], ledger,
                        layout.packets) for key in keys]
    return {'slots': slots, 'records': records, 'mode': mode, 'transport': transport,
            'media_bytes': sum(p.stat().st_size for p in media), 'lookups': rows,
            'status': 'passed' if rows and all(r['status'] == 'passed' for r in rows)
            else 'failed'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--slots', type=int, nargs='+', default=[30, 60, 120, 300, 600])
    parser.add_argument('--modes', nargs='+', choices=MODES, default=list(MODES))
    parser.add_argument('--transports', nargs='+', choices=TRANSPORTS, default=list(TRANSPORTS))
    parser.add_argument('--lookups', type=int, default=20)
    parser.add_argument('--seed', type=int, default=0)
    args = parser.parse_args(argv)
    if args.output.exists():
        parser.error(f'{args.output} exists')
    points = []
    with tempfile.TemporaryDirectory() as scratch:
        scratch = Path(scratch)
        for slots in args.slots:
            cover = scratch / f'cover-{slots}.mp4'
            make_cover('testsrc', 24, cover, seconds=slots)
            for mode in args.modes:
                n = max_records(slots, mode)
                for transport in args.transports:
                    points.append(run_point(cover, slots, n, mode, transport, scratch,
                                            args.lookups, args.seed))
                    print(slots, mode, transport, n, points[-1]['status'], file=sys.stderr)
            cover.unlink()
    result = {'experiment': 'e1-read-scaling', 'cover': COVER, 'provenance': provenance(),
              'points': points}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x') as f:
        f.write(json.dumps(result, indent=2, allow_nan=False) + '\n')
    return 0 if all(p['status'] == 'passed' for p in points) else 1


if __name__ == '__main__':
    sys.exit(main())
