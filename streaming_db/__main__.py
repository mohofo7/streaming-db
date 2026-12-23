import argparse
import base64
import importlib
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from .codec import PROFILES, profile_for
from .compare import compare
from .index import MAX_SLOTS, MODES
from .origin import read_origin
from .signature import (
    SignedOrigin,
    check_signature,
    generate_signing_key,
    parse_key,
    public_key,
)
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
        raw = source.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('Records JSON exceeds 1 MiB')
    try:
        obj = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(obj, dict) or not 1 <= len(obj) <= MAX_SLOTS:
            raise ValueError(f'Expected 1..{MAX_SLOTS} key/base64-value pairs')
        return {key: base64.b64decode(value, validate=True) for key, value in obj.items()}
    except (TypeError, RecursionError) as exc:
        raise ValueError('Values must be base64 strings') from exc


def load_schemas(spec: str) -> list:
    """Import ``module:attribute`` naming one ModelSchema or a list of them."""
    from .model import InvalidModel, ModelSchema

    module_name, _, attribute = spec.partition(':')
    if not module_name or not attribute:
        raise ValueError('--schema must look like package.module:ATTRIBUTE')
    if '' not in sys.path and str(Path.cwd()) not in sys.path:
        sys.path.insert(0, str(Path.cwd()))  # the console script lacks the cwd entry
    value = getattr(importlib.import_module(module_name), attribute)
    schemas = [value] if isinstance(value, ModelSchema) else list(value)
    if not schemas or not all(isinstance(schema, ModelSchema) for schema in schemas):
        raise InvalidModel(f'{spec} must name a ModelSchema or a list of them')
    return schemas


KEY_ENV = 'STREAMING_DB_KEY'


def _model_key(args) -> bytes | None:
    """Key from --key-file or $STREAMING_DB_KEY; plaintext only with --no-encryption."""
    from .crypto import parse_key

    sources = [args.key_file is not None, KEY_ENV in os.environ, args.no_encryption]
    if sum(sources) != 1:
        raise ValueError(f'Give exactly one of --key-file, ${KEY_ENV} or --no-encryption')
    if args.no_encryption:
        return None
    if args.key_file is not None:
        return parse_key(Path(args.key_file).read_text(encoding='ascii'))
    return parse_key(os.environ[KEY_ENV])


def _write_key(path: str, key: bytes) -> None:
    # 0600 and never overwritten: a lost or clobbered key cannot be made again.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as output:
        output.write(base64.b64encode(key).decode() + '\n')


def _clock(seconds: float) -> str:
    return f'{int(seconds // 60)}:{seconds % 60:04.1f}'


def _check(video: str, key: str) -> int:
    """Print what the signature fits; 0 only when that is the whole file."""
    result = check_signature(video, parse_key(key))
    for part in result.matched:
        length = part.end - part.start
        print(f'{_clock(part.start)}-{_clock(part.end)} signature fits: '
              f'{_clock(part.original)}-{_clock(part.original + length)} of "{part.text}"')
    for at in result.changed:
        print(f'{_clock(at)} signed by this key, but for a different picture')
    if result.other_key:
        print('Some of this video is signed with another key')
    if not result.unbroken:
        print('Not one unbroken signed piece: the signature says nothing about the rest')
    if result.matched:
        print('Only the text, the time and the coarse picture are signed. Small details, colours '
              'and sound can still be faked: check with streaming-db compare FILE ORIGINAL')
    return 0 if result.unbroken else 1


def _compare(video: str, original: str) -> int:
    """Print where the video follows the original and where not; 0 only for one unbroken piece."""
    result = compare(video, original)
    for part in result.parts:
        length = part.end - part.start
        print(f'{_clock(part.start)}-{_clock(part.end)} shows '
              f'{_clock(part.original)}-{_clock(part.original + length)} of the original')
    for start, end in result.missing:
        print(f'{_clock(start)}-{_clock(end)} is not in the original')
    for change in result.different:
        left, top, right, bottom = (round(100 * side) for side in change.area)
        print(f'{_clock(change.start)}-{_clock(change.end)} different picture, '
              f'{left}-{right}% from the left, {top}-{bottom}% from the top')
    for start, end in result.sound:
        print(f'{_clock(start)}-{_clock(end)} different sound')
    if result.same:
        print('One unbroken piece of the original. Changes to very small or faint details and '
              'to very short moments can go unnoticed')
    return 0 if result.same else 1


def _model_command(args) -> int:
    from .crypto import parse_key
    from .model import ModelDatabase

    key = _model_key(args)
    schemas = load_schemas(args.schema)
    if args.model_command == 'rotate-key':
        new_key = parse_key(Path(args.new_key_file).read_text(encoding='ascii'))
        database = ModelDatabase.open(args.dataset, schemas, key=key, hide_keys=args.hide_keys)
        print(json.dumps({'version': database.rotate_key(new_key, hide_keys=args.new_hide_keys)}))
        return 0
    if args.model is not None:
        schemas = [schema for schema in schemas if schema.name == args.model]
        if not schemas:
            raise ValueError(f'No schema named {args.model!r}')
    elif len(schemas) > 1:
        raise ValueError('Several schemas found; choose one with --model NAME')
    schema = schemas[0]
    database = ModelDatabase.open(args.dataset, [schema], key=key, hide_keys=args.hide_keys)
    store = database.store(schema.model_type)
    if args.model_command == 'get':
        primary_key = int(args.key) if schema._key_type is int else args.key
        record = store.get(primary_key, version=args.version)
        print(json.dumps(schema.to_json(record), ensure_ascii=False))
    elif args.model_command == 'list':
        print(json.dumps(store.keys(version=args.version), ensure_ascii=False))
    elif args.model_command == 'query':
        filters = {}
        for item in args.where:
            name, equals, text = item.partition('=')
            if not equals or name in filters:
                raise ValueError('--where must look like FIELD=VALUE, once per field')
            filters[name] = schema.parse_field(name, text)
        found = store.query(
            lambda record: all(getattr(record, name) == value for name, value in filters.items()),
            version=args.version)
        print(json.dumps([schema.to_json(record) for record in found], ensure_ascii=False))
    else:
        with Path(args.records).open('rb') as source:
            raw = source.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError('Records JSON exceeds 1 MiB')
        loaded = json.loads(raw, object_pairs_hook=_unique)
        records = [schema.from_json(item)
                   for item in (loaded if isinstance(loaded, list) else [loaded])]
        with database.session() as session:
            for record in records:
                session.put(record)
        print(json.dumps({'version': session.version, 'records': len(records)}))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Experimental seekable video key/value storage')
    sub = parser.add_subparsers(dest='command', required=True)
    writer = sub.add_parser('encode', help='Embed a snapshot into a 720p cover video')
    writer.add_argument('--cover', required=True)
    writer.add_argument('--records', required=True, help='JSON object of key: base64(value)')
    writer.add_argument('--output', required=True, help='New output directory; never overwritten')
    writer.add_argument('--index-mode', choices=MODES, default='hybrid')
    writer.add_argument('--renditions',
                        help='Comma-separated stream heights that must stay readable, '
                             'e.g. 360,480,720; picks the profile (below 720: dct-rend-v1)')
    writer.add_argument('--profile', choices=sorted(PROFILES),
                        help='Codec profile (default dct-v1); dct-v2 carries 7 codewords '
                             'per second')
    writer.add_argument('--robust', action='store_true',
                        help='Rehearse a platform re-encode; soften and mark harder the '
                             'seconds that would lose data (slower)')
    writer.add_argument('--origin', metavar='TEXT',
                        help='Public text marked into every frame, e.g. a title and URL, so '
                             'that any clip still says where it came from')
    writer.add_argument('--signing-key-file',
                        help='Key file from signing-key; signs the --origin text into the video')
    origin = sub.add_parser('origin', help='Print the origin text of a video or a clip of it')
    origin.add_argument('video', help='Local video file, in any format FFmpeg reads')
    origin.add_argument('--public-key', metavar='BASE64',
                        help='Also check the signature against the creator\'s public key')
    against = sub.add_parser('compare', help='Compare a copy or a clip with the original video')
    against.add_argument('video', help='Local copy or clip, in any format FFmpeg reads')
    against.add_argument('original', help='Local original, from a source you trust')
    for command in ('get', 'verify'):
        reader = sub.add_parser(command)
        reader.add_argument(
            'manifest',
            help='Local path or HTTP(S) URL of video.m3u8, or HTTP(S) URL of an .mp4',
        )
        reader.add_argument('--mode', choices=MODES, default='hybrid')
        reader.add_argument('--sidecar', help='Explicit sidecar file (or same-origin URL)')
        reader.add_argument('--rendition', type=int,
                            help='Height to read from a master playlist or MPD (default 720)')
        if command == 'get':
            reader.add_argument('key')
            reader.add_argument('--output', default='-', help='New file, or - for binary stdout')
        else:
            reader.add_argument('--records', required=True, help='Expected key/base64-value pairs')
    keygen = sub.add_parser('keygen', help='Write a new AES-256 key (base64) to a new file')
    keygen.add_argument('path', help='New file, created with mode 0600; never overwritten')
    signing = sub.add_parser('signing-key', help='Write a new private signing key to a new file '
                                                  'and print its public key')
    signing.add_argument('path', help='New file, created with mode 0600; never overwritten')
    model = sub.add_parser('model', help='Typed records through a ModelSchema (docs/models.md)')
    model_sub = model.add_subparsers(dest='model_command', required=True)
    for command in ('get', 'put', 'list', 'query', 'rotate-key'):
        action = model_sub.add_parser(command)
        action.add_argument('--schema', required=True,
                            help='package.module:ATTRIBUTE naming a ModelSchema or a list')
        if command != 'rotate-key':
            action.add_argument('--model', help='Schema name when the attribute lists several')
        action.add_argument('--key-file', help=f'Key file from keygen (or set ${KEY_ENV})')
        action.add_argument('--no-encryption', action='store_true',
                            help='Store or read records in the clear, readable by anyone')
        action.add_argument('--hide-keys', action='store_true',
                            help='The dataset hides its primary keys (always pass it, or never)')
        action.add_argument('dataset', help='Dataset directory, or HTTP(S) URL for get/list/query')
        if command == 'get':
            action.add_argument('key', help='Primary key; parsed as int for int keys')
        if command == 'query':
            action.add_argument('--where', action='append', default=[], metavar='FIELD=VALUE',
                                help='Keep records whose field equals VALUE: plain text for '
                                     'text and dates, JSON otherwise; repeat to combine')
        if command == 'rotate-key':
            action.add_argument('--new-key-file', required=True,
                                help='Key file from keygen that replaces the current key')
            action.add_argument('--new-hide-keys', action=argparse.BooleanOptionalAction,
                                help='Start or stop hiding primary keys (default: no change)')
        elif command == 'put':
            action.add_argument('records', help='JSON file: one record object or an array')
        else:
            action.add_argument('--version', type=int, help='Pinned dataset version')
    args = parser.parse_args(argv)
    try:
        if args.command == 'model':
            return _model_command(args)
        if args.command == 'keygen':
            from .crypto import generate_key

            _write_key(args.path, generate_key())
            print(json.dumps({'key_file': args.path}))
            return 0
        if args.command == 'origin':
            if args.public_key:
                return _check(args.video, args.public_key)
            print(read_origin(args.video))
            return 0
        if args.command == 'compare':
            return _compare(args.video, args.original)
        if args.command == 'signing-key':
            key = generate_signing_key()
            _write_key(args.path, key)
            print(json.dumps({'signing_key_file': args.path,
                              'public_key': base64.b64encode(public_key(key)).decode()}))
            return 0
        if args.command == 'encode':
            renditions = ([int(h) for h in args.renditions.split(',')]
                          if args.renditions else None)
            profile = profile_for(args.profile, renditions)
            origin = args.origin
            if args.signing_key_file:
                origin = SignedOrigin(origin, parse_key(
                    Path(args.signing_key_file).read_text(encoding='ascii')))
            manifest = encode(args.cover, load_records(args.records), args.output,
                              args.index_mode, profile, robust=args.robust, origin=origin)
            print(json.dumps({'manifest': str(manifest), 'index_mode': args.index_mode,
                              'profile': profile}))
            return 0
        store = VideoStore(args.manifest, args.sidecar, args.mode, rendition=args.rendition)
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
    except (ValueError, OSError, KeyError, NotImplementedError, ImportError,
            AttributeError, TypeError) as exc:
        print(f'streaming-db: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
