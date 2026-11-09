import argparse
import base64
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .index import MAX_SLOTS, MODES
from .store import VideoStore, encode


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def load_records(path: str) -> dict[str, bytes]:
    with Path(path).open('rb') as source:
        raw = source.read(65537)
    if len(raw) > 65536:
        raise ValueError('Records JSON exceeds 64 KiB')
    try:
        obj = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(obj, dict) or not 1 <= len(obj) <= MAX_SLOTS:
            raise ValueError(f'Expected 1..{MAX_SLOTS} key/base64-value pairs')
        return {key: base64.b64decode(value, validate=True) for key, value in obj.items()}
    except (TypeError, RecursionError) as exc:
        raise ValueError('Values must be base64 strings') from exc


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Experimental seekable video key/value storage')
    sub = parser.add_subparsers(dest='command', required=True)
    writer = sub.add_parser('encode', help='Embed a snapshot into a 720p cover video')
    writer.add_argument('--cover', required=True)
    writer.add_argument('--records', required=True, help='JSON object of key: base64(value)')
    writer.add_argument('--output', required=True, help='New output directory; never overwritten')
    writer.add_argument('--index-mode', choices=MODES, default='hybrid')
    for command in ('get', 'verify'):
        reader = sub.add_parser(command)
        reader.add_argument(
            'manifest',
            help='Local path or HTTP(S) URL of video.m3u8, or HTTP(S) URL of an .mp4',
        )
        reader.add_argument('--mode', choices=MODES, default='hybrid')
        reader.add_argument('--sidecar', help='Explicit sidecar file (or same-origin URL)')
        if command == 'get':
            reader.add_argument('key')
            reader.add_argument('--output', default='-', help='New file, or - for binary stdout')
        else:
            reader.add_argument('--records', required=True, help='Expected key/base64-value pairs')
    args = parser.parse_args(argv)
    try:
        if args.command == 'encode':
            manifest = encode(args.cover, load_records(args.records), args.output, args.index_mode)
            print(json.dumps({'manifest': str(manifest), 'index_mode': args.index_mode}))
            return 0
        store = VideoStore(args.manifest, args.sidecar, args.mode)
        if args.command == 'get':
            value = store.get(args.key)
            if args.output == '-':
                sys.stdout.buffer.write(value)
                sys.stdout.buffer.flush()
            else:
                with Path(args.output).open('xb') as output:
                    output.write(value)
            print(json.dumps(asdict(store.stats)), file=sys.stderr)
        else:
            records = load_records(args.records)
            for key, expected in records.items():
                if store.get(key) != expected:
                    raise ValueError(f'Value mismatch for {key!r}')
            print(json.dumps({'verified': len(records), 'stats': asdict(store.stats)}))
        return 0
    except (ValueError, OSError, KeyError) as exc:
        print(f'streaming-db: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
