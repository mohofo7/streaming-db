"""End-to-end showcase: a small product catalog stored in video, read back from a platform.

    python examples/showcase/run.py --provider mock --output results/mock.json
    MUX_TOKEN_ID=... MUX_TOKEN_SECRET=... \
        python examples/showcase/run.py --provider mux --output results/mux.json
    PEERTUBE_URL=http://localhost:9000 PEERTUBE_USERNAME=root PEERTUBE_PASSWORD=... \
        python examples/showcase/run.py --provider peertube --output results/peertube.json

Steps: make a 20 s 1280x720 cover, encode the catalog as one hybrid snapshot, upload it,
then read every product cold (new reader per lookup) through the platform's stream in each
index mode the platform permits, and record bytes, requests and time per read. The sidecar
index stays local because a video platform hosts only the video. A sidecar from another
snapshot checks that a mismatch is caught. Every number in the output is measured.
"""

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.benchmark import provenance  # noqa: E402
from scripts.provider_survival import make_cover, media_info  # noqa: E402
from streaming_db.model import (  # noqa: E402
    MAX_KEY, MAX_VALUE, ModelSchema, ModelStore, generate_key,
)
from streaming_db.packet import IntegrityError  # noqa: E402
from streaming_db.providers import ProviderStore  # noqa: E402
from streaming_db.store import VideoStore, _encode  # noqa: E402


@dataclass
class Product:
    sku: str
    name: str
    price_cents: int
    in_stock: bool


SCHEMA = ModelSchema(Product, 'sku')
CATALOG = [
    Product('sku-001', 'Walnut desk lamp', 4900, True),
    Product('sku-002', 'Linen notebook, A5', 1250, True),
    Product('sku-003', 'Brass pen', 3800, False),
    Product('sku-004', 'Wool desk mat', 2900, True),
    Product('sku-005', 'Oak monitor stand', 8900, True),
    Product('sku-006', 'Ceramic mug, 350 ml', 1800, False),
]
# Seconds of the video that two products belong to; the others sit anywhere.
MOMENTS = {'sku-002': 12.5, 'sku-005': 16}
# One key per run: the platform only ever sees AES-256-GCM ciphertext in the pixels.
KEY = generate_key()
# (mode, use local sidecar). 'external' and 'hybrid' read the index from the local sidecar.
CASES = [('embedded', False), ('external', True), ('hybrid', True)]


class ReadOnlyBackend:
    """ModelStore backend over one provider-backed reader; reads only."""
    max_key_size, max_value_size = MAX_KEY, MAX_VALUE

    def __init__(self, store: ProviderStore):
        self.store = store

    def get(self, key, version=None):
        if version is not None:
            raise ValueError('A single snapshot has no versions')
        return self.store.get(key)

    def create(self, key, value):
        raise PermissionError('read-only')

    update = delete = create


def frame_hashes(source):
    """MD5 of every decoded video frame, in order."""
    out = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(source), '-map', '0:v',
                          '-f', 'framemd5', '-'], capture_output=True, text=True, check=True,
                         timeout=600).stdout
    return [line.rsplit(',', 1)[-1].strip() for line in out.splitlines()
            if line and not line.startswith('#')]


def provider_for(name, args, stack):
    if name == 'mux':
        from streaming_db.providers.mux import MuxProvider
        return MuxProvider(video_quality=args.video_quality)
    if name == 'peertube':
        from streaming_db.providers.peertube import PeerTubeProvider
        return PeerTubeProvider(lossless_upload=args.lossless_upload)
    from streaming_db.providers.mock import CREDENTIAL_ENV, MockPlatform, MockProvider
    key = secrets.token_hex(16)
    os.environ[CREDENTIAL_ENV] = key
    platform = MockPlatform(key)
    stack.append(platform)
    return MockProvider(platform)


def cold_read(provider, asset, mode, sidecar, product):
    store = ProviderStore(provider, asset, mode=mode, sidecar=sidecar)
    start = time.monotonic()
    try:
        got = ModelStore(SCHEMA, ReadOnlyBackend(store), key=KEY).get(product.sku)
        error = None
    except (IntegrityError, KeyError, ValueError) as exc:
        got, error = None, f'{type(exc).__name__}: {exc}'
    stats = store._store.stats if store._store else None
    return {
        'sku': product.sku, 'exact': got == product, 'error': error,
        'seconds': round(time.monotonic() - start, 3),
        'bytes': stats.bytes_received if stats else None,
        'requests': len(stats.requests) if stats else None,
        'request_paths': stats.requests if stats else None,
    }


def run(args):
    stack = []
    try:
        with tempfile.TemporaryDirectory(prefix='showcase-') as scratch:
            scratch = Path(scratch)
            cover = scratch / 'cover.mp4'
            make_cover('testsrc', args.fps, cover)
            sealer = ModelStore(SCHEMA, ReadOnlyBackend(None), key=KEY)
            records = dict(sealer._encode(p) for p in CATALOG)
            manifest, layout = _encode(cover, records, scratch / 'snapshot', 'hybrid',
                                       version=4, moments=MOMENTS)
            snapshot_bytes = sum(f.stat().st_size for f in manifest.parent.iterdir())
            sidecar = manifest.parent / 'index.json'
            other = _encode(cover, dict([sealer._encode(Product('sku-999', 'Other', 1, True))]),
                            scratch / 'other', 'hybrid')[0]

            provider = provider_for(args.provider, args, stack)
            start = time.monotonic()
            asset = provider.upload(manifest.parent)
            upload_seconds = time.monotonic() - start
            rendition = provider.resolve(asset)

            reads = {}
            for mode, use_sidecar in CASES:
                reads[mode] = [cold_read(provider, asset, mode, sidecar if use_sidecar else None,
                                         p) for p in CATALOG]
            # From the platform's video alone: which second each tied record is in.
            stream = provider.resolve(asset)
            index = VideoStore(stream.url, mode='embedded', hosts=stream.hosts).directory()
            moments = {e.key: {'moment': e.moment, 'last_second': e.start + e.count - 1}
                       for e in index.entries if e.moment is not None}
            mismatch = {mode: cold_read(provider, asset, mode, other.parent / 'index.json',
                                        CATALOG[0]) for mode in ('external', 'hybrid')}
            result = {
                'provider': args.provider,
                'when_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'cover': f'ffmpeg testsrc2 1280x720 {args.fps} fps, 20 s (synthetic)',
                'records': len(CATALOG),
                'encryption': 'AES-256-GCM, random key per run',
                'snapshot_bytes_local': snapshot_bytes,
                'snapshot_id': layout.directory.snapshot.hex(),
                'upload_seconds': round(upload_seconds, 1),
                'rendition': {'id': rendition.rendition_id, 'media': rendition.media},
                'reads': reads,
                'moments': moments,
                'sidecar_mismatch': mismatch,
                'catalog': [asdict(p) for p in CATALOG],
            }
            if args.probe:
                # ffprobe the platform's stream once, so codec/GOP/size are measured, not assumed.
                result['rendition']['probe'] = media_info(rendition.url)
                # Did the platform re-encode, or serve our own stream back? Compare pixels.
                local, served = frame_hashes(manifest), frame_hashes(rendition.url)
                result['rendition']['frames'] = len(served)
                result['rendition']['identical_frames'] = sum(
                    a == b for a, b in zip(local, served))
    finally:
        for item in stack:
            item.close()
    return result


def summary(result):
    lines = [(f"{result['provider']}: {result['records']} records, "
              f"snapshot {result['snapshot_bytes_local']} B local")]
    for mode, rows in result['reads'].items():
        ok = sum(r['exact'] for r in rows)
        sizes = [r['bytes'] for r in rows if r['bytes'] is not None]
        reqs = [r['requests'] for r in rows if r['requests'] is not None]
        span = f'{min(sizes)}-{max(sizes)} B, {min(reqs)}-{max(reqs)} requests' if sizes else ''
        lines.append(f'  {mode:9} exact {ok}/{len(rows)}  {span}')
    for mode, row in result['sidecar_mismatch'].items():
        lines.append(f"  mismatched sidecar, {mode}: exact={row['exact']} error={row['error']}")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--provider', choices=['mock', 'mux', 'peertube'], default='mock')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--fps', type=int, default=24)
    parser.add_argument('--video-quality', choices=['basic', 'plus', 'premium'])
    parser.add_argument('--probe', action='store_true',
                        help='ffprobe the platform stream and count frames identical to ours')
    parser.add_argument('--lossless-upload', action='store_true',
                        help='PeerTube: upload a lossless re-encode so it must transcode')
    args = parser.parse_args(argv)
    if args.output.exists():
        parser.error(f'{args.output} exists')
    result = run(args)
    result['provenance'] = provenance()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(summary(result))
    return result


if __name__ == '__main__':
    main()
