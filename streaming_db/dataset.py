import hashlib
import hmac
import json
import os
import re
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Protocol
from urllib.parse import urljoin, urlsplit

from .codec import PROFILES, profile_for
from .index import (
    MAX_SLOTS, MODES, CapacityExceeded, Entry, _chunk_count, check_room, key_bytes,
    largest_value, moment_extras, put_extras,
)
from .media import _BoundedSource, cover_profile
from .origin import origin_codeword
from .packet import IntegrityError
from .signature import SignedOrigin
from .store import ExpectedIdentityMismatch, VideoStore, _encode, _update

MAX_CATALOG_BYTES = 1024 * 1024
MAX_VERSIONS = 10_000
_DATASET_ID = re.compile(r'[0-9a-f]{32}\Z')
_SHA256 = re.compile(r'[0-9a-f]{64}\Z')
_SNAPSHOT_PATH = re.compile(r'snapshots/v\d{6}-[0-9a-f]{32}\Z')


class CatalogError(IntegrityError):
    """A dataset catalog is missing, invalid or inconsistent with its snapshot."""


class WriterBusy(CatalogError):
    """Another writer holds the dataset lock."""


class StaleHead(CatalogError):
    """The catalog head changed since the caller's expected version."""


class UnknownDatasetVersion(KeyError):
    """The requested version is absent from the opened catalog."""


class DuplicateRecord(ValueError):
    """The key already exists in the current snapshot."""


class CatalogCapacityExceeded(CatalogError, CapacityExceeded):
    """The immutable catalog has reached a profile limit."""


class VersionedStore(Protocol):
    @property
    def head(self) -> int: ...

    def versions(self) -> list[dict]: ...

    def get(self, key: str, version: int | None = None) -> bytes: ...

    def keys(self, version: int | None = None) -> list[str]: ...

    def apply(self, puts: dict[str, bytes] = {},
              deletes: Iterable[str] = (), expected_head: int | None = None) -> int: ...

    def create_record(self, key: str, value: bytes) -> int: ...

    def update(self, key: str, value: bytes) -> int: ...

    def delete(self, key: str) -> int: ...

    def rollback(self, version: int) -> int: ...


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def _catalog_with_checksum(value):
    catalog = dict(value)
    catalog.pop('checksum', None)
    catalog['checksum'] = hashlib.sha256(_canonical(catalog)).hexdigest()
    raw = _canonical(catalog)
    if len(raw) > MAX_CATALOG_BYTES:
        raise CatalogCapacityExceeded('Catalog exceeds 1 MiB')
    _parse_catalog(raw)
    return catalog


def _parse_catalog(raw):
    if len(raw) > MAX_CATALOG_BYTES:
        raise CatalogError('Catalog exceeds 1 MiB')
    try:
        catalog = json.loads(raw)
    except (UnicodeError, ValueError, TypeError) as exc:
        raise CatalogError('Invalid catalog JSON') from exc
    if not isinstance(catalog, dict):
        raise CatalogError('Catalog must be an object')
    if catalog.get('format') != 'streaming-db-catalog':
        raise CatalogError('Unsupported catalog format')
    version = catalog.get('version')
    if type(version) is not int or version != 1:
        raise CatalogError(f'Unsupported catalog version {version!r}')
    fields = {'format', 'version', 'dataset', 'index_mode', 'cover', 'head',
              'versions', 'checksum'}
    if set(catalog) - {'codec', 'robust', 'origin'} != fields:
        raise CatalogError('Invalid catalog fields')
    if 'codec' in catalog and (catalog['codec'] not in PROFILES or catalog['codec'] == 'dct-v1'):
        raise CatalogError('Invalid codec profile')
    if catalog.get('robust', True) is not True:
        raise CatalogError('Invalid robust flag')
    if 'origin' in catalog:
        try:
            origin_codeword(catalog['origin'])
        except ValueError as exc:
            raise CatalogError('Invalid origin') from exc
    checksum = catalog['checksum']
    if not isinstance(checksum, str) or not _SHA256.fullmatch(checksum):
        raise CatalogError('Invalid catalog checksum')
    body = dict(catalog)
    del body['checksum']
    expected = hashlib.sha256(_canonical(body)).hexdigest()
    if not hmac.compare_digest(checksum, expected):
        raise CatalogError('Catalog checksum mismatch')
    if raw != _canonical(catalog):
        raise CatalogError('Catalog JSON is not canonical')
    if not isinstance(catalog['dataset'], str) or not _DATASET_ID.fullmatch(
            catalog['dataset']):
        raise CatalogError('Invalid dataset ID')
    if catalog['index_mode'] not in MODES:
        raise CatalogError('Invalid index mode')

    cover = catalog['cover']
    if not isinstance(cover, dict) or set(cover) != {'path', 'sha256'}:
        raise CatalogError('Invalid cover entry')
    cover_digest = cover['sha256']
    if (not isinstance(cover_digest, str) or not _SHA256.fullmatch(cover_digest)
            or cover['path'] != f'cover/{cover_digest}.mp4'):
        raise CatalogError('Invalid cover path or SHA-256')

    versions = catalog['versions']
    if not isinstance(versions, list) or not 1 <= len(versions) <= MAX_VERSIONS:
        raise CatalogError('Invalid version count')
    if type(catalog['head']) is not int or catalog['head'] != len(versions):
        raise CatalogError('Catalog head is not the latest listed version')
    row_fields = {'version', 'parent', 'operation', 'path', 'snapshot',
                  'root_digest', 'records'}
    previous_rows = []
    for number, row in enumerate(versions, 1):
        if not isinstance(row, dict) or set(row) != row_fields:
            raise CatalogError('Invalid version entry')
        if type(row['version']) is not int or row['version'] != number:
            raise CatalogError('Version numbers must be contiguous')
        if row['operation'] not in ('create', 'apply', 'rollback'):
            raise CatalogError('Invalid version operation')
        if number == 1:
            if row['parent'] is not None or row['operation'] != 'create':
                raise CatalogError('Version 1 must be the create operation')
        elif (type(row['parent']) is not int or not 1 <= row['parent'] < number
              or row['operation'] == 'create'):
            raise CatalogError('Invalid version parent')
        if type(row['records']) is not int or not 0 <= row['records'] <= MAX_SLOTS:
            raise CatalogError('Invalid record count')
        if row['records'] == 0:
            if any(row[field] is not None for field in ('path', 'snapshot', 'root_digest')):
                raise CatalogError('Empty versions cannot reference media')
        elif (not isinstance(row['path'], str) or not _SNAPSHOT_PATH.fullmatch(row['path'])
              or not isinstance(row['snapshot'], str)
              or not _DATASET_ID.fullmatch(row['snapshot'])
              or not isinstance(row['root_digest'], str)
              or not _SHA256.fullmatch(row['root_digest'])):
            raise CatalogError('Invalid snapshot reference')
        if row['operation'] == 'rollback':
            identity = (row['path'], row['snapshot'], row['root_digest'], row['records'])
            if not any((previous['path'], previous['snapshot'], previous['root_digest'],
                        previous['records']) == identity for previous in previous_rows):
                raise CatalogError('Rollback must reuse an earlier snapshot')
        previous_rows.append(row)
    return catalog


def _read_catalog(location):
    source = _BoundedSource(location)
    try:
        raw = source.fetch(source.manifest, MAX_CATALOG_BYTES)
    except IntegrityError as exc:
        raise CatalogError(f'Cannot read catalog: {exc}') from exc
    return _parse_catalog(raw)


def _sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


@contextmanager
def _writer_lock(folder):
    lock = Path(folder) / '.writer.lock'
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise WriterBusy(f'Writer lock already exists: {lock}') from exc
    try:
        os.write(descriptor, f'{os.getpid()}\n'.encode())
        os.fsync(descriptor)
        yield
    finally:
        os.close(descriptor)
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


def _publish_catalog(folder, catalog):
    raw = _canonical(catalog)
    if len(raw) > MAX_CATALOG_BYTES:
        raise CatalogCapacityExceeded('Catalog exceeds 1 MiB')
    temporary = Path(folder) / f'catalog.json.tmp-{uuid.uuid4().hex}'
    try:
        with temporary.open('xb') as target:
            target.write(raw)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, Path(folder) / 'catalog.json')
        descriptor = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _new_catalog(dataset_id, mode, cover, versions, codec='dct-v1', robust=False,
                 origin=None):
    value = {
        'format': 'streaming-db-catalog',
        'version': 1,
        'dataset': dataset_id,
        'index_mode': mode,
        'cover': cover,
        'head': len(versions),
        'versions': versions,
    }
    if codec != 'dct-v1':  # dct-v1 catalogs stay byte-identical to older releases
        value['codec'] = codec
    if robust:
        value['robust'] = True
    if origin is not None:
        value['origin'] = origin
    return _catalog_with_checksum(value)


def _verify_snapshot(manifest, layout, records, mode):
    read_mode = 'external' if mode == 'external' else 'hybrid'
    expected = (layout.directory.snapshot, layout.directory.root_digest)
    reader = VideoStore(manifest, mode=read_mode, expected=expected)
    for key, value in records.items():
        try:
            actual = reader.get(key)
        except ExpectedIdentityMismatch as exc:
            raise CatalogError(f'Snapshot readback identity mismatch: {exc}') from exc
        except KeyError as exc:
            raise CatalogError('Snapshot readback is missing a record') from exc
        if actual != value:
            raise CatalogError('Snapshot readback mismatch')


class Dataset:
    def __init__(self, location, catalog, remote_base=None):
        self._catalog = catalog
        self._remote_base = remote_base
        self._root = None if remote_base is not None else Path(location).absolute()

    @classmethod
    def create(cls, path, cover, records: dict[str, bytes] = {}, mode='hybrid',
               profile=None, renditions=None, robust=False, moments: dict[str, float] = {},
               origin=None):
        """`renditions`: stream heights that must stay readable; they pick the profile.
        `robust`: every version is written to survive a detailed cover (see `encode`).
        `moments`: seconds of the video that keys belong to (see docs/moments.md).
        `origin`: public text marked into every frame of every version (see `encode`)."""
        folder = Path(path).absolute()
        if folder.exists() or folder.is_symlink():
            raise FileExistsError(folder)
        if mode not in MODES:
            raise ValueError('Unknown index mode')
        profile = profile_for(profile, renditions)
        if isinstance(origin, SignedOrigin):
            raise ValueError('A dataset cannot sign its origin yet; use encode')
        if origin is not None:
            origin_codeword(origin)
        folder.mkdir()
        with _writer_lock(folder):
            source_cover = Path(cover).resolve(strict=True)
            cover_profile(source_cover)
            (folder / 'cover').mkdir()
            source_digest = _sha256_file(source_cover)
            cover_target = folder / 'cover' / f'{source_digest}.mp4'
            shutil.copyfile(source_cover, cover_target)
            cover_digest = _sha256_file(cover_target)
            if cover_digest != source_digest:
                raise CatalogError('Cover changed while copying')
            versions = []
            path_value = snapshot = root_digest = None
            if records:
                snapshots = folder / 'snapshots'
                snapshots.mkdir()
                version_path = f'snapshots/v000001-{uuid.uuid4().hex}'
                manifest, layout = _encode(cover_target, records, folder / version_path, mode,
                                           profile, version=4, robust=robust,
                                           moments=moments, origin=origin)
                _verify_snapshot(manifest, layout, records, mode)
                path_value = version_path
                snapshot = layout.directory.snapshot.hex()
                root_digest = layout.directory.root_digest.hex()
            versions.append({
                'version': 1,
                'parent': None,
                'operation': 'create',
                'path': path_value,
                'snapshot': snapshot,
                'root_digest': root_digest,
                'records': len(records),
            })
            catalog = _new_catalog(uuid.uuid4().hex, mode, {
                'path': f'cover/{cover_digest}.mp4',
                'sha256': cover_digest,
            }, versions, profile, robust, origin)
            _publish_catalog(folder, catalog)
        return cls(folder, catalog)

    @classmethod
    def open(cls, path_or_http_url):
        location = str(path_or_http_url)
        parsed = urlsplit(location)
        if parsed.scheme in ('http', 'https'):
            if (not parsed.hostname or parsed.username or parsed.password or parsed.query
                    or parsed.fragment):
                raise CatalogError('Invalid dataset URL')
            if parsed.path.endswith('/catalog.json'):
                base = location[:-len('catalog.json')]
                catalog_url = location
            else:
                base = location.rstrip('/') + '/'
                catalog_url = urljoin(base, 'catalog.json')
            catalog = _read_catalog(catalog_url)
            return cls(base, catalog, remote_base=base)
        if len(parsed.scheme) > 1:  # one letter: a Windows drive
            raise CatalogError('Dataset path must be local or HTTP(S)')
        folder = Path(location).absolute()
        if not folder.is_dir():
            raise CatalogError('Dataset directory does not exist')
        catalog = _read_catalog(folder / 'catalog.json')
        return cls(folder, catalog)

    @property
    def head(self):
        return self._catalog['head']

    @property
    def dataset_id(self):
        return self._catalog['dataset']

    def versions(self):
        return [dict(row) for row in self._catalog['versions']]

    def _resolve_version(self, version):
        if version is None:
            version = self.head
        if type(version) is not int or not 1 <= version <= len(self._catalog['versions']):
            raise UnknownDatasetVersion(version)
        return self._catalog['versions'][version - 1]

    def _store(self, row):
        if self._remote_base is not None:
            manifest = urljoin(self._remote_base, f'{row["path"]}/video.m3u8')
        else:
            manifest = self._root / row['path'] / 'video.m3u8'
        mode = 'external' if self._catalog['index_mode'] == 'external' else 'hybrid'
        expected = (bytes.fromhex(row['snapshot']), bytes.fromhex(row['root_digest']))
        return VideoStore(manifest, mode=mode, expected=expected)

    def get(self, key, version=None):
        key_bytes(key)
        row = self._resolve_version(version)
        if row['records'] == 0:
            raise KeyError(key)
        try:
            return self._store(row).get(key)
        except ExpectedIdentityMismatch as exc:
            raise CatalogError(f'stale catalog: {exc}') from exc

    def keys(self, version=None):
        return [entry.key for entry in self._entries(version)]

    def moments(self, version=None) -> dict[str, float]:
        """The second each key belongs to, for the keys that were given a moment."""
        return {entry.key: entry.moment for entry in self._entries(version)
                if entry.moment is not None}

    def free_bytes(self, key: str, moments: dict[str, float | None] = {},
                   tokens: dict[str, bytes] = {}) -> int:
        """The longest value that `key` could hold in the next version, in bytes.

        Counts the index too, and for a key that exists, the room its old value gives up.
        ``moments`` and ``tokens`` are those the write would pass to ``apply``.
        """
        self.check_writable()
        key_bytes(key)
        directory = self._directory(None)
        entries = directory.entries if directory else []
        old = next((entry for entry in entries if entry.key == key), None)
        return largest_value(entries, key, put_extras(key, old, moments, tokens),
                             *self._space(self._catalog, directory))

    def _space(self, catalog, directory):
        """Slots in the video, and slots per second."""
        lanes = PROFILES[catalog.get('codec', 'dct-v1')].lanes
        if directory is not None:
            return directory.slots, lanes
        return cover_profile(self._root / catalog['cover']['path'])[1] * lanes, lanes

    def _entries(self, version):
        directory = self._directory(version)
        return [] if directory is None else directory.entries

    def _directory(self, version):
        row = self._resolve_version(version)
        if row['records'] == 0:
            return None
        try:
            return self._store(row).directory()
        except ExpectedIdentityMismatch as exc:
            raise CatalogError(f'stale catalog: {exc}') from exc

    def check_writable(self):
        """Raise ``PermissionError`` for a dataset opened by URL."""
        if self._remote_base is not None:
            raise PermissionError('URL datasets are read-only')

    def _verified_cover(self, catalog):
        cover = self._root / catalog['cover']['path']
        try:
            digest = _sha256_file(cover)
        except OSError as exc:
            raise CatalogError('Cannot read dataset cover') from exc
        if digest != catalog['cover']['sha256']:
            raise CatalogError('Dataset cover SHA-256 mismatch')
        return cover

    def records(self, version=None, match=None, where=None) -> dict[str, bytes]:
        """Read every record, or those whose key passes `match` and index entry `where`, in one
        pass."""
        row = self._resolve_version(version)
        if row['records'] == 0:
            return {}
        try:
            return self._store(row).scan(match, where)
        except ExpectedIdentityMismatch as exc:
            raise CatalogError(f'stale catalog: {exc}') from exc

    def apply(self, puts: dict[str, bytes] = {},
              deletes: Iterable[str] = (), expected_head: int | None = None, *,
              absent: Iterable[str] = (), present: Iterable[str] = (),
              moments: dict[str, float | None] = {},
              tokens: dict[str, bytes] = {}) -> int:
        """Publish one version; keys in ``absent``/``present`` are checked under the lock.

        ``moments`` ties put keys to a second of the video, or unties them with None. A put
        key it does not name keeps the moment it had. ``tokens`` are the field-filter tokens of
        put keys, made by ``ModelStore``.
        """
        return self._apply(puts, deletes, expected_head, absent, present, moments,
                           tokens)

    def _apply(self, puts, deletes, expected_head, must_absent=(), must_present=(),
               moments={}, tokens={}):
        self.check_writable()
        puts = dict(puts)
        deletes = tuple(deletes)
        must_absent, must_present = tuple(must_absent), tuple(must_present)
        if not puts and not deletes:
            raise ValueError('At least one record change is required')
        for key, value in puts.items():
            key_bytes(key)
            _chunk_count(value)
        for key in deletes + must_absent + must_present:
            key_bytes(key)
        for seconds in moments.values():
            moment_extras(seconds)
        if not set(moments) | set(tokens) <= set(puts):
            raise ValueError('Every moment and token needs a put with its key')
        if set(puts).intersection(deletes):
            raise ValueError('A key cannot be both put and deleted')
        with _writer_lock(self._root):
            catalog = _read_catalog(self._root / 'catalog.json')
            if (expected_head is not None
                    and (type(expected_head) is not int or expected_head != catalog['head'])):
                raise StaleHead(
                    f'Expected head {expected_head}, current head is {catalog["head"]}')
            version = len(catalog['versions']) + 1
            if version > MAX_VERSIONS:
                raise CatalogCapacityExceeded('Catalog version limit reached')
            cover = self._verified_cover(catalog)
            current = Dataset(self._root, catalog)
            directory = current._directory(None)
            entries = {entry.key: entry for entry in (directory.entries if directory else [])}
            keys = set(entries)
            for key in must_absent:
                if key in keys:
                    raise DuplicateRecord(key)
            for key in must_present:
                if key not in keys:
                    raise KeyError(key)
            count = len(keys.difference(deletes).union(puts))
            if count:  # refuse what cannot fit before minutes of reading and encoding
                after = {key: entry for key, entry in entries.items() if key not in deletes}
                for key, value in puts.items():
                    after[key] = Entry(key, 0, _chunk_count(value), len(value), bytes(32),
                                       put_extras(key, entries.get(key), moments, tokens))
                check_room([after[key] for key in sorted(after)],
                           *current._space(catalog, directory))

            path_value = snapshot = root_digest = None
            if count:
                (self._root / 'snapshots').mkdir(exist_ok=True)
                path_value = f'snapshots/v{version:06d}-{uuid.uuid4().hex}'
                output, mode = self._root / path_value, catalog['index_mode']
                codec = catalog.get('codec', 'dct-v1')
                written = None
                robust, origin = catalog.get('robust', False), catalog.get('origin')
                if keys and not robust:  # robust rehearses, and may soften, the whole video
                    written = _update(current._store(current._resolve_version(None)), cover,
                                      puts, deletes, output, mode, codec, moments, tokens,
                                      origin)
                if written is None:
                    records = current.records(match=lambda key: key not in deletes
                                              and key not in puts)
                    records.update(puts)
                    kept = {key: entries[key].moment for key in records if key in entries}
                    kept_tokens = {key: entries[key].tokens for key in records
                                   if key in entries and key not in puts}
                    written = *_encode(cover, records, output, mode, codec, version=4,
                                       robust=robust, moments=kept | moments,
                                       tokens=kept_tokens | tokens, origin=origin), records
                manifest, layout, records = written
                _verify_snapshot(manifest, layout, records, mode)
                snapshot = layout.directory.snapshot.hex()
                root_digest = layout.directory.root_digest.hex()
            row = {
                'version': version,
                'parent': catalog['head'],
                'operation': 'apply',
                'path': path_value,
                'snapshot': snapshot,
                'root_digest': root_digest,
                'records': count,
            }
            updated = _new_catalog(
                catalog['dataset'], catalog['index_mode'], catalog['cover'],
                catalog['versions'] + [row], catalog.get('codec', 'dct-v1'),
                catalog.get('robust', False), catalog.get('origin'))
            _publish_catalog(self._root, updated)
        self._catalog = updated
        return version

    def create_record(self, key: str, value: bytes) -> int:
        self.check_writable()
        key_bytes(key)
        return self._apply({key: value}, (), None, must_absent=(key,))

    def update(self, key: str, value: bytes) -> int:
        self.check_writable()
        key_bytes(key)
        return self._apply({key: value}, (), None, must_present=(key,))

    def delete(self, key: str) -> int:
        self.check_writable()
        key_bytes(key)
        return self._apply({}, (key,), None, must_present=(key,))

    def rollback(self, version: int) -> int:
        self.check_writable()
        with _writer_lock(self._root):
            catalog = _read_catalog(self._root / 'catalog.json')
            if type(version) is not int or not 1 <= version <= len(catalog['versions']):
                raise KeyError(version)
            if len(catalog['versions']) >= MAX_VERSIONS:
                raise CatalogCapacityExceeded('Catalog version limit reached')
            self._verified_cover(catalog)
            target = catalog['versions'][version - 1]
            next_version = len(catalog['versions']) + 1
            row = dict(target)
            row.update(version=next_version, parent=catalog['head'], operation='rollback')
            updated = _new_catalog(
                catalog['dataset'], catalog['index_mode'], catalog['cover'],
                catalog['versions'] + [row], catalog.get('codec', 'dct-v1'),
                catalog.get('robust', False), catalog.get('origin'))
            _publish_catalog(self._root, updated)
        self._catalog = updated
        return next_version

    def orphans(self) -> list[str]:
        self.check_writable()
        catalog = _read_catalog(self._root / 'catalog.json')
        referenced = {row['path'] for row in catalog['versions'] if row['path'] is not None}
        snapshots = self._root / 'snapshots'
        if not snapshots.exists():
            return []
        return sorted(
            path.relative_to(self._root).as_posix()
            for path in snapshots.iterdir()
            if path.is_dir() and path.relative_to(self._root).as_posix() not in referenced
        )
