import hashlib
import os
import shutil
import tempfile
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from .codec import PROFILES, profile_for
from .index import (
    BOOTSTRAP, BOOTSTRAP2, DATA_HEADER, MAX_HEIGHT, MAX_SIDECAR_V2, MAX_VALUE_V3, MODES,
    TREE_VERSIONS, Directory,
    _validate_entries, build_snapshot, decode_leaf, decode_root, decode_v2_page, key_bytes,
    place_changes, record_binding, seal_layout,
)
from .media import (
    MAX_MANIFEST_BYTES,
    HLSSource,
    ProfiledSource,
    SpliceUnsupported,
    UnsupportedRandomAccess,
    _BoundedSource,
    cover_profile,
    encode_media,
    encode_robust,
    locate,
    splice_media,
)
from .mp4 import MP4Source
from .packet import IntegrityError, UnsupportedVersion
from .signature import SignedOrigin
from .segmented import DASHSource, HLSPlaylistSource


def encode(cover: str | Path, records: dict[str, bytes], output: str | Path,
           mode: str = 'hybrid', profile: str | None = None, renditions=None,
           robust: bool = False, moments: dict[str, float] | None = None,
           origin: str | SignedOrigin | None = None) -> Path:
    """Embed `records`. `renditions` are stream heights (e.g. 360, 480, 720) that must stay
    readable; without `profile` they pick it (below 720 selects dct-rend-v1). Default dct-v1.
    `robust` rehearses a platform's 720p re-encode and softens and marks harder the
    seconds that lose data (visible there, slower to write); MediaError if that cannot help.
    `moments` maps keys to seconds: such a record is readable once playback reaches it.
    `origin` is a short text marked into every frame, readable by anyone and from any clip
    (`read_origin`); it costs picture quality. A `SignedOrigin` also signs it (docs/signing.md)."""
    long = any(isinstance(value, bytes) and len(value) > MAX_VALUE_V3
               for value in records.values())
    return _encode(cover, records, output, mode, profile, renditions, robust=robust,
                   version=4 if moments or long else 2, moments=moments, origin=origin)[0]


def _encode(cover: str | Path, records: dict[str, bytes], output: str | Path,
            mode: str = 'hybrid', profile: str | None = None, renditions=None,
            version: int = 2, robust: bool = False, moments=None, tokens=None,
            origin: str | SignedOrigin | None = None):
    profile = profile_for(profile, renditions)
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    cover = Path(cover).resolve(strict=True)
    fps, windows = cover_profile(cover)
    lanes = PROFILES[profile].lanes
    layout = build_snapshot(records, windows * lanes, mode, version, moments or {}, lanes,
                            tokens or {})
    layout = replace(layout, directory=replace(layout.directory, profile=profile))
    with _staged(output, layout, mode) as stage:
        write = encode_robust if robust else encode_media
        write(cover, stage, layout.packets, fps, windows, profile=profile, origin=origin)
    return output / 'video.m3u8', layout


@contextmanager
def _staged(output: Path, layout, mode: str):
    """A scratch folder that becomes `output`, with its sidecar, on a clean exit."""
    with tempfile.TemporaryDirectory(prefix='.video-db-', dir=output.parent) as scratch:
        stage = Path(scratch)
        yield stage
        if mode != 'embedded':
            (stage / 'index.json').write_bytes(layout.directory.to_bytes())
        output.mkdir()
        try:
            for path in stage.iterdir():
                os.replace(path, output / path.name)
        except OSError:
            shutil.rmtree(output)
            raise


def _update(previous: 'VideoStore', cover: Path, puts: dict[str, bytes], deletes,
            output: Path, mode: str, profile: str, moments: dict[str, float | None],
            tokens: dict[str, bytes], origin: str | None = None):
    """Write `previous` plus changes by re-encoding only the seconds that differ.

    Returns (manifest, layout, records in the re-encoded seconds), or None when a full
    encode is needed: an older snapshot format, no room in place, or most seconds differ.
    """
    directory = previous.directory()
    if directory.version < 3:
        return None
    lanes = PROFILES[profile].lanes
    placed = place_changes(replace(directory, mode=mode), puts, deletes, moments, lanes,
                           tokens)
    if placed is None:
        return None
    entries, slots = placed
    fps, windows = cover_profile(cover)
    dirty = {locate(slot, lanes, windows)[0] for slot in slots}
    if directory.slots != windows * lanes or len(dirty) * 2 > windows:
        return None
    shared = {entry.key for entry in entries
              if any(locate(slot, lanes, windows)[0] in dirty
                     for slot in range(entry.start, entry.start + entry.count))}
    values = previous.scan(lambda key: key in shared and key not in puts)
    values.update((key, value) for key, value in puts.items() if key in shared)
    layout = seal_layout(entries, values, directory.slots, mode, 4)
    layout = replace(layout, directory=replace(layout.directory, profile=profile))
    try:
        with _staged(output, layout, mode) as stage:
            splice_media(cover, Path(previous.source.manifest).parent, stage, layout.packets,
                         fps, windows, sorted(dirty), profile, origin)
    except SpliceUnsupported:
        return None
    return output / 'video.m3u8', layout, values


def open_source(manifest: str | Path, profile: str | None = None,
                rendition: int | None = None, hosts: tuple[str, ...] = ()):
    """Pick the transport by manifest kind; v1 one-second TS HLS keeps its exact reader.

    `rendition` is the height to pick from a master playlist or MPD (default 720);
    `profile` fixes the codec profile, None detects it from the first decodable window;
    `hosts` are extra HTTPS hosts a platform serves playlists and segments from.
    """
    path = urlsplit(str(manifest)).path
    if path.endswith('.mp4'):
        return ProfiledSource(MP4Source(manifest), profile)
    if path.endswith('.mpd'):
        return ProfiledSource(DASHSource(manifest, rendition=rendition, hosts=hosts), profile)
    reader = _BoundedSource(manifest)
    raw = reader.fetch(reader.manifest, MAX_MANIFEST_BYTES)
    try:
        source = HLSSource(manifest, raw)
    except UnsupportedRandomAccess:
        if not raw.startswith(b'#EXTM3U'):
            raise
        source = HLSPlaylistSource(manifest, raw, rendition=rendition, hosts=hosts)
    source.stats = reader.stats  # keeps the single manifest request in the accounting
    return ProfiledSource(source, profile)


class ExpectedIdentityMismatch(IntegrityError):
    """The snapshot does not match the identity pinned by its catalog."""


class VideoStore:
    def __init__(self, manifest: str | Path, sidecar: str | Path | None = None,
                 mode: str = 'hybrid', expected: tuple[bytes, bytes] | None = None,
                 rendition: int | None = None, profile: str | None = None,
                 hosts: tuple[str, ...] = ()):
        if mode not in MODES:
            raise ValueError('Unknown read mode')
        self.source = open_source(manifest, profile, rendition, hosts)
        self.sidecar, self.mode = sidecar, mode
        self.expected = expected

    @property
    def stats(self):
        return self.source.stats

    def get(self, key: str) -> bytes:
        key_bytes(key)
        self.source.begin_read()
        start = time.monotonic()
        try:
            if self.mode != 'embedded':
                try:
                    directory = self._external()
                    entry = next((e for e in directory.entries if e.key == key), None)
                    if entry is None:
                        # An absent key needs media identity validation too.
                        self._check_media(directory)
                        raise KeyError(key)
                    return self._record(entry, *directory.binding(entry))
                except UnsupportedVersion:
                    raise
                except IntegrityError:
                    if self.mode == 'external':
                        raise
                    self.source.set_profile(None)  # a bad sidecar must not pin the codec
            entry, snapshot, digest = self._embedded(key)
            return self._record(entry, snapshot, digest)
        finally:
            self.stats.elapsed_seconds += time.monotonic() - start

    def _external(self):
        if self.sidecar is None:
            location = self.source.sibling('index.json')
            raw = self.source.fetch(location, MAX_SIDECAR_V2)
        elif str(self.sidecar).startswith(('http://', 'https://')):
            raw = self.source.fetch(str(self.sidecar), MAX_SIDECAR_V2)
        else:
            self.stats.requests.append(Path(self.sidecar).name)
            try:
                with Path(self.sidecar).open('rb') as source:
                    raw = source.read(MAX_SIDECAR_V2 + 1)
            except OSError as exc:
                raise IntegrityError('Cannot read sidecar') from exc
            self.stats.bytes_received += len(raw)
        directory = Directory.from_bytes(raw)
        self.source.set_profile(directory.profile)
        if directory.slots != self.source.slots:
            raise IntegrityError('Directory and media duration disagree')
        self._check_expected(directory.snapshot, directory.root_digest)
        return directory

    def _check_media(self, directory):
        """Reject a sidecar that belongs to another video."""
        if directory.version >= 3 and directory.mode != 'external':
            # Since v3 records can be shared between snapshots; only index packets name one.
            for slot in (0, 1):
                try:
                    if self.source.packet(slot).snapshot == directory.snapshot:
                        return
                except IntegrityError:
                    continue
            raise IntegrityError('Sidecar and media belong to different snapshots')
        entry = directory.entries[0]
        self._record(entry, *directory.binding(entry))

    def _check_expected(self, snapshot, root_digest):
        if self.expected is not None and self.expected != (snapshot, root_digest):
            raise ExpectedIdentityMismatch('Snapshot does not match expected identity')

    def _embedded(self, key):
        try:
            first = self.source.packet(0)
        except IntegrityError:
            first = None
        if first is not None and first.kind == 1 and first.payload:
            profile = first.payload[0]
            if profile == 1:
                return self._embedded_v1(key, first, 0)
            if profile in TREE_VERSIONS:
                return self._embedded_v2(key, first, 0)
            raise UnsupportedVersion(f'Unsupported bootstrap version {profile}')
        try:
            second = self.source.packet(1)
        except IntegrityError as exc:
            raise IntegrityError('Both bootstrap copies are unavailable or corrupt') from exc
        if second.kind != 1 or not second.payload:
            raise IntegrityError('Both bootstrap copies are unavailable or corrupt')
        profile = second.payload[0]
        if profile == 1:
            return self._embedded_v1(key, second, 1)
        if profile in TREE_VERSIONS:
            return self._embedded_v2(key, second, 1)
        raise UnsupportedVersion(f'Unsupported bootstrap version {profile}')

    def _embedded_v1(self, key, first, first_slot):
        bootstrap, root, digest, slots = None, None, None, None
        expected_mismatch = False
        for slot in range(first_slot, 2):
            try:
                packet = first if slot == first_slot else self.source.packet(slot)
                if packet.kind != 1 or len(packet.payload) != BOOTSTRAP.size:
                    raise IntegrityError('Not a bootstrap packet')
                profile, mode, slots, root_slot, digest = BOOTSTRAP.unpack(packet.payload)
                if profile not in (1, *TREE_VERSIONS):
                    raise UnsupportedVersion(f'Unsupported bootstrap version {profile}')
                if (profile != 1 or mode not in (1, 2) or slots != self.source.slots
                        or root_slot != 2):
                    raise IntegrityError('Unsupported bootstrap or duration mismatch')
                root = self.source.packet(root_slot)
                if (root.kind != 2 or root.snapshot != packet.snapshot
                        or hashlib.sha256(root.payload).digest() != digest):
                    raise IntegrityError('Root identity or digest mismatch')
                try:
                    self._check_expected(packet.snapshot, digest)
                except ExpectedIdentityMismatch:
                    expected_mismatch = True
                    continue
                bootstrap = packet
                break
            except UnsupportedVersion:
                raise
            except IntegrityError:
                continue
        if bootstrap is None:
            if expected_mismatch:
                raise ExpectedIdentityMismatch('Snapshot does not match expected identity')
            raise IntegrityError('Both bootstrap copies are unavailable or corrupt')
        bounds = decode_root(root.payload)
        previous = None
        for last_key, leaf_slot, leaf_digest in bounds:
            if key <= last_key:
                leaf = self.source.packet(leaf_slot)
                if (leaf.kind != 3 or leaf.snapshot != bootstrap.snapshot
                        or hashlib.sha256(leaf.payload).digest()[:16] != leaf_digest):
                    raise IntegrityError('Leaf identity or digest mismatch')
                entries = decode_leaf(leaf.payload)
                _validate_entries(entries, slots, 3 + len(bounds), 1)
                if entries[-1].key != last_key or (previous and entries[0].key <= previous):
                    raise IntegrityError('Leaf does not match root key range')
                entry = next((e for e in entries if e.key == key), None)
                if entry is None:
                    raise KeyError(key)
                return entry, bootstrap.snapshot, digest
            previous = last_key
        raise KeyError(key)

    def _embedded_v2(self, key, first, first_slot):
        bootstrap = root_page = root = digest = None
        slots = pages = height = 0
        expected_mismatch = False
        for slot in range(first_slot, 2):
            try:
                packet = first if slot == first_slot else self.source.packet(slot)
                if packet.kind != 1 or len(packet.payload) != BOOTSTRAP2.size:
                    raise IntegrityError('Not a v2 bootstrap packet')
                profile, mode, slots, pages, height, digest = BOOTSTRAP2.unpack(packet.payload)
                if profile not in (1, *TREE_VERSIONS):
                    raise UnsupportedVersion(f'Unsupported bootstrap version {profile}')
                if (profile not in TREE_VERSIONS or mode not in (1, 2) or slots != self.source.slots
                        or not 1 <= height <= MAX_HEIGHT
                        or not 1 <= pages <= slots - 2):
                    raise IntegrityError('Invalid v2 bootstrap or duration mismatch')
                root = self.source.packet(2)
                if (root.snapshot != packet.snapshot
                        or hashlib.sha256(root.payload).digest() != digest):
                    raise IntegrityError('Root identity or digest mismatch')
                try:
                    self._check_expected(packet.snapshot, digest)
                except ExpectedIdentityMismatch:
                    expected_mismatch = True
                    continue
                root_page = decode_v2_page(root.kind, root.payload, height - 1, slots,
                                           2 + pages, profile)
                bootstrap = packet
                break
            except UnsupportedVersion:
                raise
            except IntegrityError:
                continue
        if bootstrap is None:
            if expected_mismatch:
                raise ExpectedIdentityMismatch('Snapshot does not match expected identity')
            raise IntegrityError('Both bootstrap copies are unavailable or corrupt')

        page, parent_slot, lower_bound = root_page, 2, None
        if key > page.last_key:
            raise KeyError(key)
        while page.level > 0:
            if any(child.slot <= parent_slot or child.slot >= 2 + pages
                   for child in page.children):
                raise IntegrityError('Child page slot is outside canonical tree region')
            child_index = next((i for i, child in enumerate(page.children)
                                if key <= child.last_key), None)
            if child_index is None:
                raise KeyError(key)
            child = page.children[child_index]
            if child_index:
                previous_key = page.children[child_index - 1].last_key
                if lower_bound is None or previous_key > lower_bound:
                    lower_bound = previous_key
            packet = self.source.packet(child.slot)
            if (packet.snapshot != bootstrap.snapshot
                    or hashlib.sha256(packet.payload).digest()[:16] != child.digest):
                raise IntegrityError('Child page identity or digest mismatch')
            page = decode_v2_page(packet.kind, packet.payload, page.level - 1, slots,
                                  2 + pages, profile)
            if page.last_key != child.last_key:
                raise IntegrityError('Child last key does not match its separator')
            if (lower_bound is not None
                    and (page.first_key if page.level == 0 else page.children[0].last_key)
                    <= lower_bound):
                raise IntegrityError('Child key range crosses previous separator')
            parent_slot = child.slot
        if key > page.last_key:
            raise KeyError(key)
        entry = next((candidate for candidate in page.entries if candidate.key == key), None)
        if entry is None:
            raise KeyError(key)
        return entry, *record_binding(entry, bootstrap.snapshot, digest, profile)

    def entries(self) -> list[str]:
        return [entry.key for entry in self.directory().entries]

    def scan(self, match=None, where=None) -> dict[str, bytes]:
        """Read every record, or those whose key passes `match` and index entry `where`, with one
        index lookup."""
        directory = self.directory()
        found = {}
        for entry in sorted(directory.entries, key=lambda entry: entry.start):
            if match is not None and not match(entry.key):
                continue
            if where is not None and not where(entry):
                continue
            self.source.next_record()
            try:
                found[entry.key] = self._record(entry, *directory.binding(entry))
            except IntegrityError:
                if self.mode != 'hybrid':
                    raise
                found[entry.key] = self.get(entry.key)  # hybrid falls back to the video's index
        return found

    def directory(self) -> Directory:
        self.source.begin_read()
        start = time.monotonic()
        try:
            if self.mode != 'embedded':
                try:
                    return self._external()
                except UnsupportedVersion:
                    raise
                except IntegrityError:
                    if self.mode == 'external':
                        raise
                    self.source.set_profile(None)  # a bad sidecar must not pin the codec
            return self._embedded_directory()
        finally:
            self.stats.elapsed_seconds += time.monotonic() - start

    def _embedded_directory(self):
        try:
            first = self.source.packet(0)
        except IntegrityError:
            first = None
        if first is not None and first.kind == 1 and first.payload:
            profile = first.payload[0]
            if profile == 1:
                return self._embedded_directory_v1(first, 0)
            if profile in TREE_VERSIONS:
                return self._embedded_directory_v2(first, 0)
            raise UnsupportedVersion(f'Unsupported bootstrap version {profile}')
        try:
            second = self.source.packet(1)
        except IntegrityError as exc:
            raise IntegrityError('Both bootstrap copies are unavailable or corrupt') from exc
        if second.kind != 1 or not second.payload:
            raise IntegrityError('Both bootstrap copies are unavailable or corrupt')
        profile = second.payload[0]
        if profile == 1:
            return self._embedded_directory_v1(second, 1)
        if profile in TREE_VERSIONS:
            return self._embedded_directory_v2(second, 1)
        raise UnsupportedVersion(f'Unsupported bootstrap version {profile}')

    def _embedded_directory_v1(self, first, first_slot):
        bootstrap = root = digest = slots = None
        expected_mismatch = False
        for slot in range(first_slot, 2):
            try:
                packet = first if slot == first_slot else self.source.packet(slot)
                if packet.kind != 1 or len(packet.payload) != BOOTSTRAP.size:
                    raise IntegrityError('Not a bootstrap packet')
                profile, mode, slots, root_slot, digest = BOOTSTRAP.unpack(packet.payload)
                if profile not in (1, *TREE_VERSIONS):
                    raise UnsupportedVersion(f'Unsupported bootstrap version {profile}')
                if (profile != 1 or mode not in (1, 2) or slots != self.source.slots
                        or root_slot != 2):
                    raise IntegrityError('Unsupported bootstrap or duration mismatch')
                root = self.source.packet(root_slot)
                if (root.kind != 2 or root.snapshot != packet.snapshot
                        or hashlib.sha256(root.payload).digest() != digest):
                    raise IntegrityError('Root identity or digest mismatch')
                try:
                    self._check_expected(packet.snapshot, digest)
                except ExpectedIdentityMismatch:
                    expected_mismatch = True
                    continue
                bootstrap = packet
                break
            except UnsupportedVersion:
                raise
            except IntegrityError:
                continue
        if bootstrap is None:
            if expected_mismatch:
                raise ExpectedIdentityMismatch('Snapshot does not match expected identity')
            raise IntegrityError('Both bootstrap copies are unavailable or corrupt')
        bounds = decode_root(root.payload)
        entries = []
        previous = None
        minimum = 3 + len(bounds)
        for last_key, leaf_slot, leaf_digest in bounds:
            leaf = self.source.packet(leaf_slot)
            if (leaf.kind != 3 or leaf.snapshot != bootstrap.snapshot
                    or hashlib.sha256(leaf.payload).digest()[:16] != leaf_digest):
                raise IntegrityError('Leaf identity or digest mismatch')
            leaf_entries = decode_leaf(leaf.payload)
            _validate_entries(leaf_entries, slots, minimum, 1)
            if (leaf_entries[-1].key != last_key
                    or (previous is not None and leaf_entries[0].key <= previous)):
                raise IntegrityError('Leaf does not match root key range')
            entries.extend(leaf_entries)
            previous = last_key
        _validate_entries(entries, slots, minimum, 1)
        return Directory(bootstrap.snapshot, slots, MODES[mode], entries, digest)

    def _embedded_directory_v2(self, first, first_slot):
        bootstrap = root_page = root = digest = None
        slots = pages = height = 0
        expected_mismatch = False
        for slot in range(first_slot, 2):
            try:
                packet = first if slot == first_slot else self.source.packet(slot)
                if packet.kind != 1 or len(packet.payload) != BOOTSTRAP2.size:
                    raise IntegrityError('Not a v2 bootstrap packet')
                profile, mode, slots, pages, height, digest = BOOTSTRAP2.unpack(packet.payload)
                if profile not in (1, *TREE_VERSIONS):
                    raise UnsupportedVersion(f'Unsupported bootstrap version {profile}')
                if (profile not in TREE_VERSIONS or mode not in (1, 2) or slots != self.source.slots
                        or not 1 <= height <= MAX_HEIGHT
                        or not 1 <= pages <= slots - 2):
                    raise IntegrityError('Invalid v2 bootstrap or duration mismatch')
                root = self.source.packet(2)
                if (root.snapshot != packet.snapshot
                        or hashlib.sha256(root.payload).digest() != digest):
                    raise IntegrityError('Root identity or digest mismatch')
                try:
                    self._check_expected(packet.snapshot, digest)
                except ExpectedIdentityMismatch:
                    expected_mismatch = True
                    continue
                root_page = decode_v2_page(root.kind, root.payload, height - 1, slots,
                                           2 + pages, profile)
                bootstrap = packet
                break
            except UnsupportedVersion:
                raise
            except IntegrityError:
                continue
        if bootstrap is None:
            if expected_mismatch:
                raise ExpectedIdentityMismatch('Snapshot does not match expected identity')
            raise IntegrityError('Both bootstrap copies are unavailable or corrupt')

        visited = {2}

        def walk(page, parent_slot, lower_bound):
            if page.level == 0:
                entries = page.entries
                first_key, last_key = entries[0].key, entries[-1].key
                if lower_bound is not None and first_key <= lower_bound:
                    raise IntegrityError('Page key range crosses previous separator')
                return first_key, last_key, entries
            first_key = None
            previous = lower_bound
            entries = []
            for child in page.children:
                if (child.slot <= parent_slot or child.slot >= 2 + pages
                        or child.slot in visited):
                    raise IntegrityError('Child page slot is outside canonical tree region')
                visited.add(child.slot)
                packet = self.source.packet(child.slot)
                if (packet.snapshot != bootstrap.snapshot
                        or hashlib.sha256(packet.payload).digest()[:16] != child.digest):
                    raise IntegrityError('Child page identity or digest mismatch')
                child_page = decode_v2_page(packet.kind, packet.payload, page.level - 1, slots,
                                            2 + pages, profile)
                child_first, child_last, child_entries = walk(
                    child_page, child.slot, previous)
                if child_last != child.last_key:
                    raise IntegrityError('Child last key does not match its separator')
                if previous is not None and child_first <= previous:
                    raise IntegrityError('Child key range crosses previous separator')
                if first_key is None:
                    first_key = child_first
                previous = child_last
                entries.extend(child_entries)
            return first_key, previous, entries

        _, _, entries = walk(root_page, 2, None)
        if len(visited) != pages:
            raise IntegrityError('Canonical tree page count mismatch')
        _validate_entries(entries, slots, 2 + pages, profile)
        return Directory(bootstrap.snapshot, slots, MODES[mode], entries, digest,
                         version=profile)

    def _record(self, entry, snapshot, digest):
        chunks = []
        key_id = hashlib.sha256(key_bytes(entry.key)).digest()[:8]
        self.source.allow_windows(entry.count)
        for i in range(entry.count):
            packet = self.source.packet(entry.start + i)
            if (packet.kind != 4 or packet.snapshot != snapshot
                    or len(packet.payload) < DATA_HEADER.size):
                raise IntegrityError('Record identity mismatch')
            index_id, packet_key, sequence, count = DATA_HEADER.unpack_from(packet.payload)
            if (index_id != digest[:16] or packet_key != key_id
                    or sequence != i or count != entry.count):
                raise IntegrityError('Record index binding or fragment order mismatch')
            chunks.append(packet.payload[DATA_HEADER.size:])
        value = b''.join(chunks)
        if len(value) != entry.length or hashlib.sha256(value).digest() != entry.digest:
            raise IntegrityError('Record length or SHA-256 mismatch')
        return value
