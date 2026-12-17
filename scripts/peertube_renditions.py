"""Read records from a real platform's lower renditions: PeerTube's own 360p/480p/720p HLS.

Needs a throwaway PeerTube with low renditions on (``ci/peertube``):

    PEERTUBE_LOW_RENDITIONS=true docker compose -f ci/peertube/docker-compose.yml up -d
    PEERTUBE_URL=http://localhost:9000 PEERTUBE_USERNAME=root PEERTUBE_PASSWORD=ci-root-password \
        python scripts/peertube_renditions.py --cover cover.mp4 --cover-label "synthetic ..." \
        --output /tmp/runs/peertube-renditions.json

Per cover it encodes one dct-v1 snapshot (target 720p) and one dct-rend-v1 snapshot (targets
360/480/720), uploads both, waits until PeerTube has transcoded every rendition, then per
rendition measures the raw bit error rate before Reed-Solomon and reads every record cold
through the rendition's HLS playlist (embedded mode: no sidecar, profile detected). dct-v1's
reader refuses renditions below 720p; its raw numbers there come from upscaling to 1280x720
and are labelled ``v1_read_by_upscaling``. PeerTube chooses the bitrates; they are recorded.
"""
import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.benchmark import provenance  # noqa: E402
from scripts.rendition_survival import (  # noqa: E402
    cold_read, quality, records_for, sha256, window_errors,
)
from streaming_db.codec import PROFILES, DCTCodec  # noqa: E402
from streaming_db.media import cover_profile  # noqa: E402
from streaming_db.packet import encode_packet  # noqa: E402
from streaming_db.providers.peertube import PeerTubeProvider, _hls_files  # noqa: E402
from streaming_db.store import _encode  # noqa: E402


def wait_for(provider, asset, heights, timeout=1800):
    deadline = time.monotonic() + timeout
    while True:
        files = _hls_files(provider._video(asset))
        if set(heights) <= {f.get('height') for f in files}:
            return files
        if time.monotonic() > deadline:
            raise TimeoutError(f'PeerTube did not publish {heights}')
        time.sleep(3)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--cover', type=Path, required=True)
    parser.add_argument('--cover-label', required=True)
    parser.add_argument('--output', type=Path, required=True, help='New JSON file')
    parser.add_argument('--renditions', default='360,480,720')
    parser.add_argument('--record-size', type=int, default=150)
    args = parser.parse_args(argv)
    if args.output.exists():
        raise SystemExit(f'{args.output} exists')
    heights = [int(h) for h in args.renditions.split(',')]
    provider = PeerTubeProvider()
    with urlopen(f'{provider.url}/api/v1/config', timeout=20) as response:
        version = json.load(response)['serverVersion']
    fps, slots = cover_profile(args.cover)
    records = records_for(slots, args.record_size)
    report = {'schema_version': 1, 'platform': f'PeerTube {version} (ci/peertube, '
              'PEERTUBE_LOW_RENDITIONS=true, default x264 transcoding profile)',
              'cover': {'label': args.cover_label, 'path': str(args.cover),
                        'sha256': sha256(args.cover), 'fps': fps, 'seconds': slots},
              'records': {'count': len(records), 'bytes_each': args.record_size},
              'profiles': {}}
    with tempfile.TemporaryDirectory(prefix='peertube-renditions-') as scratch:
        for profile, targets in (('dct-v1', [720]), ('dct-rend-v1', heights)):
            snapshot = Path(scratch) / profile
            _, layout = _encode(args.cover, records, snapshot, 'hybrid', renditions=targets)
            truth = {slot: encode_packet(p.kind, p.snapshot, p.payload)
                     for slot, p in layout.packets.items()}
            started = time.monotonic()
            asset = provider.upload(snapshot)
            files = wait_for(provider, asset, heights)
            entry = {'targets': targets, 'asset': asset.asset_id,
                     'upload_to_all_renditions_seconds': round(time.monotonic() - started, 1),
                     'marked_quality': quality(args.cover, snapshot / 'video.m3u8'),
                     'renditions': []}
            spec, codec = PROFILES[profile], DCTCodec(profile)
            for height in heights:
                info = next(f for f in files if f.get('height') == height)
                provider.height = height
                url = provider.resolve(asset).url
                width = info.get('width')
                upscale = not spec.accepts(width, height)
                row = {'height': height, 'width': width, 'fps': info.get('fps'),
                       'platform_kbps': round(info['size'] * 8 / slots / 1000, 1),
                       'raw': window_errors(url, width, height, codec, truth, fps, upscale)}
                if upscale:
                    row['raw']['v1_read_by_upscaling'] = True
                    row['read'] = 'reader refuses this rendition for this profile'
                else:
                    row['read'] = cold_read(url, records)
                entry['renditions'].append(row)
                print(profile, height, json.dumps(row), flush=True)
            report['profiles'][profile] = entry
    report['provenance'] = provenance()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x') as out:
        json.dump(report, out, indent=1)
        out.write('\n')


if __name__ == '__main__':
    main()
