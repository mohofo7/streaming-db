import hashlib
import json
import struct
import uuid
from collections import deque
from dataclasses import dataclass, replace

from .codec import PROFILES
from .packet import MAX_PAYLOAD, IntegrityError, Packet, UnsupportedVersion

MAX_RECORDS = 6
MAX_VALUE = 4096
MAX_KEY = 32
MAX_WINDOWS = 600  # whole one-second windows per cover
MAX_LANES = 16  # codewords per window in any codec profile
MAX_SLOTS = MAX_WINDOWS * MAX_LANES
MAX_RECORDS_V2 = 600
LEAF_ENTRIES = 2
DATA_HEADER = struct.Struct('>16s8sHH')
CHUNK_SIZE = MAX_PAYLOAD - DATA_HEADER.size
BOOTSTRAP = struct.Struct('>BBHH32s')
BOOTSTRAP2 = struct.Struct('>BBHHB32s')
MODES = ('external', 'embedded', 'hybrid')
MAX_SIDECAR = 32768
MAX_SIDECAR_V2 = 262144
MAX_HEIGHT = 8


class CapacityExceeded(ValueError):
    """The snapshot exceeds the bounded index and media profile."""


def key_bytes(key: str) -> bytes:
    if not isinstance(key, str):
        raise ValueError('Keys must be strings')
    raw = key.encode('utf-8')
    if not 1 <= len(raw) <= MAX_KEY:
        raise CapacityExceeded('Keys must contain 1..32 UTF-8 bytes')
    return raw


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise IntegrityError('Integer outside profile bounds')
    return value


@dataclass(frozen=True)
class Entry:
    key: str
    start: int
    count: int
    length: int
    digest: bytes


def value_digest(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


def record_binding(entry: Entry, snapshot: bytes, root_digest: bytes,
                   version: int) -> tuple[bytes, bytes]:
    """The (packet snapshot, index ID) pair carried by a record's data packets.

    v1 and v2 bind them to the whole snapshot. v3 binds them to the record's own SHA-256,
    so an unchanged record keeps the same packets, and the same video, in later snapshots.
    """
    return (entry.digest[:16], entry.digest[16:]) if version == 3 else (snapshot, root_digest)


def _entry_bytes(entry: Entry) -> bytes:
    key = key_bytes(entry.key)
    return (bytes([len(key)]) + key
            + struct.pack('>HBH', entry.start, entry.count, entry.length) + entry.digest)


def encode_leaf(entries: list[Entry]) -> bytes:
    if not 1 <= len(entries) <= LEAF_ENTRIES:
        raise CapacityExceeded('Leaf capacity exceeded')
    return bytes([len(entries)]) + b''.join(_entry_bytes(e) for e in entries)


class _Cursor:
    def __init__(self, raw):
        self.raw, self.pos = raw, 0

    def read(self, size):
        end = self.pos + size
        if size < 0 or end > len(self.raw):
            raise IntegrityError('Truncated index page')
        result, self.pos = self.raw[self.pos:end], end
        return result

    def key(self):
        size = self.read(1)[0]
        if not 1 <= size <= MAX_KEY:
            raise IntegrityError('Invalid key length')
        try:
            return self.read(size).decode('utf-8')
        except UnicodeError as exc:
            raise IntegrityError('Invalid UTF-8 key') from exc

    def finish(self):
        if self.pos != len(self.raw):
            raise IntegrityError('Unexpected bytes in index page')


def decode_leaf(raw: bytes) -> list[Entry]:
    cursor = _Cursor(raw)
    count = cursor.read(1)[0]
    if not 1 <= count <= LEAF_ENTRIES:
        raise IntegrityError('Invalid leaf count')
    entries = []
    for _ in range(count):
        key = cursor.key()
        start, chunks, length = struct.unpack('>HBH', cursor.read(5))
        entries.append(Entry(key, start, chunks, length, cursor.read(32)))
    cursor.finish()
    _validate_entries(entries, MAX_SLOTS, 0)
    return entries


@dataclass(frozen=True)
class Child:
    last_key: str
    slot: int
    digest: bytes


@dataclass(frozen=True)
class DecodedPage:
    level: int
    entries: list[Entry] | None = None
    children: list[Child] | None = None

    @property
    def first_key(self):
        if self.level == 0:
            return self.entries[0].key
        return None

    @property
    def last_key(self):
        if self.level == 0:
            return self.entries[-1].key
        return self.children[-1].last_key


def decode_v2_page(kind: int, raw: bytes, expected_level: int,
                   slots: int, minimum: int, ordered: bool = True) -> DecodedPage:
    if len(raw) > MAX_PAYLOAD:
        raise IntegrityError('Index page exceeds packet payload')
    cursor = _Cursor(raw)
    level, count = cursor.read(2)
    if level != expected_level or not 1 <= count <= MAX_PAYLOAD:
        raise IntegrityError('Invalid page level or count')
    if kind != (3 if level == 0 else 2):
        raise IntegrityError('Page kind does not match its level')
    if level == 0:
        entries = []
        for _ in range(count):
            key = cursor.key()
            start, chunks, length = struct.unpack('>HBH', cursor.read(5))
            entries.append(Entry(key, start, chunks, length, cursor.read(32)))
        cursor.finish()
        _validate_entries(entries, slots, minimum, ordered)
        return DecodedPage(level, entries=entries)
    children = []
    for _ in range(count):
        key = cursor.key()
        slot = struct.unpack('>H', cursor.read(2))[0]
        digest = cursor.read(16)
        if children and key <= children[-1].last_key:
            raise IntegrityError('Internal-page separators are not increasing')
        children.append(Child(key, slot, digest))
    cursor.finish()
    return DecodedPage(level, children=children)


def encode_root(entries: list[Entry]) -> bytes:
    leaves = [entries[i:i + LEAF_ENTRIES] for i in range(0, len(entries), LEAF_ENTRIES)]
    if not 1 <= len(leaves) <= MAX_RECORDS // LEAF_ENTRIES:
        raise CapacityExceeded('Root capacity exceeded')
    result = bytes([len(leaves)])
    for i, leaf in enumerate(leaves):
        key = key_bytes(leaf[-1].key)
        result += (bytes([len(key)]) + key + struct.pack('>H', 3 + i)
                   + hashlib.sha256(encode_leaf(leaf)).digest()[:16])
    return result


def decode_root(raw: bytes) -> list[tuple[str, int, bytes]]:
    cursor = _Cursor(raw)
    count = cursor.read(1)[0]
    if not 1 <= count <= MAX_RECORDS // LEAF_ENTRIES:
        raise IntegrityError('Invalid root count')
    entries = []
    for i in range(count):
        key = cursor.key()
        slot = struct.unpack('>H', cursor.read(2))[0]
        digest = cursor.read(16)
        if slot != 3 + i or (entries and key <= entries[-1][0]):
            raise IntegrityError('Invalid root ordering or page location')
        entries.append((key, slot, digest))
    cursor.finish()
    return entries


def _validate_entries(entries, slots, minimum, ordered=True):
    """`ordered`: v1 and v2 place records in key order; v3 only forbids overlaps."""
    if not ordered:
        if any(a.key >= b.key for a, b in zip(entries, entries[1:])):
            raise IntegrityError('Invalid record bounds, ordering or digest')
        for entry in entries:
            _integer(entry.start, minimum, slots - 1)
        entries = sorted(entries, key=lambda entry: entry.start)
    previous_key, previous_end = None, minimum
    for entry in entries:
        key_bytes(entry.key)
        _integer(entry.length, 0, MAX_VALUE)
        _integer(entry.start, minimum, slots - 1)
        expected = max(1, (entry.length + CHUNK_SIZE - 1) // CHUNK_SIZE)
        if (type(entry.count) is not int or entry.count != expected
                or entry.start < previous_end or entry.start + entry.count > slots
                or len(entry.digest) != 32
                or (ordered and previous_key is not None and entry.key <= previous_key)):
            raise IntegrityError('Invalid record bounds, ordering or digest')
        previous_key, previous_end = entry.key, entry.start + entry.count


@dataclass(frozen=True)
class Directory:
    snapshot: bytes
    slots: int
    mode: str
    entries: list[Entry]
    root_digest: bytes
    version: int = 1
    profile: str = 'dct-v1'

    def binding(self, entry: Entry) -> tuple[bytes, bytes]:
        return record_binding(entry, self.snapshot, self.root_digest, self.version)

    def to_bytes(self) -> bytes:
        obj = dict(version=self.version, profile=self.profile, snapshot=self.snapshot.hex(),
                   slots=self.slots,
                   mode=self.mode, root_digest=self.root_digest.hex(), entries=[
                       dict(key=e.key, start=e.start, count=e.count, length=e.length,
                            sha256=e.digest.hex()) for e in self.entries])
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()

    @classmethod
    def from_bytes(cls, raw: bytes) -> 'Directory':
        if len(raw) > MAX_SIDECAR_V2:
            raise IntegrityError('Sidecar is too large')
        try:
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise IntegrityError('Invalid sidecar directory')
            version = obj.get('version')
            if type(version) is int and version not in (1, 2, 3):
                raise UnsupportedVersion(f'Unsupported sidecar version {version}')
            if type(version) is not int:
                raise IntegrityError('Invalid sidecar version')
            if version == 1 and len(raw) > MAX_SIDECAR:
                raise IntegrityError('Sidecar is too large')
            max_entries = MAX_RECORDS if version == 1 else MAX_RECORDS_V2
            profile = obj['profile']
            if not isinstance(profile, str) or not profile.startswith('dct-'):
                raise IntegrityError('Unsupported directory profile')
            if profile not in PROFILES:
                raise UnsupportedVersion(f'Unsupported codec profile {profile}')
            if (obj['mode'] not in MODES
                    or not isinstance(obj['entries'], list)
                    or not 1 <= len(obj['entries']) <= max_entries):
                raise IntegrityError('Unsupported directory profile')
            snapshot = bytes.fromhex(obj['snapshot'])
            digest = bytes.fromhex(obj['root_digest'])
            if len(snapshot) != 16 or len(digest) != 32:
                raise IntegrityError('Invalid directory identity')
            slots = _integer(obj['slots'], 1, MAX_SLOTS)
            entries = [Entry(e['key'], e['start'], e['count'], e['length'],
                             bytes.fromhex(e['sha256'])) for e in obj['entries']]
            if version == 1:
                minimum = 0 if obj['mode'] == 'external' else 3 + (len(entries) + 1) // 2
                _validate_entries(entries, slots, minimum)
                if hashlib.sha256(encode_root(entries)).digest() != digest:
                    raise IntegrityError('Sidecar directory digest mismatch')
                return cls(snapshot, slots, obj['mode'], entries, digest, version=1,
                           profile=profile)
            _validate_entries(entries, slots, 0, version == 2)
            tree = _build_v2_tree(entries)
            if tree.height > MAX_HEIGHT:
                raise IntegrityError('Directory tree exceeds maximum height')
            _validate_entries(entries, slots, 2 + len(tree.pages), version == 2)
            if tree.root.digest != digest:
                raise IntegrityError('Sidecar directory digest mismatch')
            return cls(snapshot, slots, obj['mode'], entries, digest, version=version,
                       profile=profile)
        except UnsupportedVersion:
            raise
        except IntegrityError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
            raise IntegrityError('Invalid sidecar directory') from exc


@dataclass
class _Page:
    level: int
    entries: list[Entry] | None = None
    children: list['_Page'] | None = None
    slot: int = 0
    payload: bytes = b''
    digest: bytes = b''

    @property
    def last_key(self):
        if self.level == 0:
            return self.entries[-1].key
        return self.children[-1].last_key


@dataclass(frozen=True)
class _Tree:
    root: _Page
    pages: list[_Page]
    height: int


def _groups(items, entry_size):
    groups, group, size = [], [], 2
    for item in items:
        item_size = entry_size(item)
        if group and size + item_size > MAX_PAYLOAD:
            groups.append(group)
            group, size = [], 2
        if size + item_size > MAX_PAYLOAD:
            raise CapacityExceeded('An index entry exceeds the page size')
        group.append(item)
        size += item_size
    if group:
        groups.append(group)
    return groups


def _build_v2_tree(entries: list[Entry]) -> _Tree:
    leaves = [_Page(0, entries=group)
              for group in _groups(entries, lambda e: len(key_bytes(e.key)) + 38)]
    level, current = 1, leaves
    while len(current) > 1:
        groups = _groups(current, lambda page: len(key_bytes(page.last_key)) + 19)
        current = [_Page(level, children=group) for group in groups]
        level += 1
    root = current[0]
    pages, queue = [], deque([root])
    while queue:
        page = queue.popleft()
        page.slot = 2 + len(pages)
        pages.append(page)
        if page.children:
            queue.extend(page.children)

    def serialize(page):
        if page.level == 0:
            page.payload = (bytes((0, len(page.entries)))
                            + b''.join(_entry_bytes(entry) for entry in page.entries))
        else:
            children = []
            for child in page.children:
                serialize(child)
                key = key_bytes(child.last_key)
                children.append(bytes((len(key),)) + key + struct.pack('>H', child.slot)
                                + child.digest[:16])
            page.payload = bytes((page.level, len(page.children))) + b''.join(children)
        if len(page.payload) > MAX_PAYLOAD:
            raise CapacityExceeded('Index page exceeds packet payload')
        page.digest = hashlib.sha256(page.payload).digest()

    serialize(root)
    return _Tree(root, pages, root.level + 1)


@dataclass(frozen=True)
class Layout:
    directory: Directory
    packets: dict[int, Packet]
    pages: int = 0
    height: int = 0


def _build_v1_snapshot(records: dict[str, bytes], slots: int, mode: str) -> Layout:
    if mode not in MODES:
        raise ValueError('Unknown index mode')
    if type(slots) is not int or not 1 <= slots <= MAX_SLOTS:
        raise CapacityExceeded(f'Cover must provide 1..{MAX_SLOTS} slots')
    if not 1 <= len(records) <= MAX_RECORDS:
        raise CapacityExceeded('v1 supports 1..6 records')
    for key, value in records.items():
        key_bytes(key)
        if not isinstance(value, bytes) or len(value) > MAX_VALUE:
            raise CapacityExceeded('Values must be bytes, at most 4096 per record')
    keys = sorted(records)
    reserved = 0 if mode == 'external' else 3 + (len(keys) + 1) // 2
    counts = [max(1, (len(records[k]) + CHUNK_SIZE - 1) // CHUNK_SIZE) for k in keys]
    slack = slots - reserved - sum(counts)
    if slack < 0:
        raise CapacityExceeded('Cover is too short for payload and indexes')
    entries, consumed = [], reserved
    for i, key in enumerate(keys):
        start = consumed + (slack * i // (len(keys) - 1) if len(keys) > 1 else 0)
        entries.append(Entry(key, start, counts[i], len(records[key]),
                             hashlib.sha256(records[key]).digest()))
        consumed += counts[i]
    root = encode_root(entries)
    digest = hashlib.sha256(root).digest()
    snapshot = uuid.uuid4().bytes
    directory = Directory(snapshot, slots, mode, entries, digest, version=1)
    packets = {}
    if mode != 'external':
        bootstrap = BOOTSTRAP.pack(1, MODES.index(mode), slots, 2, digest)
        packets[0] = packets[1] = Packet(1, snapshot, bootstrap)
        packets[2] = Packet(2, snapshot, root)
        for i in range(0, len(entries), LEAF_ENTRIES):
            packets[3 + i // LEAF_ENTRIES] = Packet(3, snapshot, encode_leaf(entries[i:i + 2]))
    for entry in entries:
        key_id = hashlib.sha256(key_bytes(entry.key)).digest()[:8]
        for i in range(entry.count):
            chunk = records[entry.key][i * CHUNK_SIZE:(i + 1) * CHUNK_SIZE]
            payload = DATA_HEADER.pack(digest[:16], key_id, i, entry.count) + chunk
            packets[entry.start + i] = Packet(4, snapshot, payload)
    return Layout(directory, packets)


def _chunk_count(value: bytes) -> int:
    if not isinstance(value, bytes) or len(value) > MAX_VALUE:
        raise CapacityExceeded('Values must be bytes, at most 4096 per record')
    return max(1, (len(value) + CHUNK_SIZE - 1) // CHUNK_SIZE)


def _build_tree_snapshot(records: dict[str, bytes], slots: int, mode: str,
                         version: int) -> Layout:
    if mode not in MODES:
        raise ValueError('Unknown index mode')
    if type(slots) is not int or not 1 <= slots <= MAX_SLOTS:
        raise CapacityExceeded(f'Cover must provide 1..{MAX_SLOTS} slots')
    if not 1 <= len(records) <= MAX_RECORDS_V2:
        raise CapacityExceeded(f'V{version} requires 1..600 records')
    keys = sorted(records)
    counts = [_chunk_count(records[key]) for key in keys]
    digests = [value_digest(records[key]) for key in keys]
    placeholders = [Entry(key, 0, counts[i], len(records[key]), digests[i])
                    for i, key in enumerate(keys)]
    shape = _build_v2_tree(placeholders)
    if shape.height > MAX_HEIGHT:
        raise CapacityExceeded('Index tree exceeds maximum height')
    reserved = 2 + len(shape.pages)
    slack = slots - reserved - sum(counts)
    if slack < 0:
        raise CapacityExceeded('Cover is too short for payload and indexes')
    entries, consumed = [], reserved
    for i, key in enumerate(keys):
        if version == 3:
            gap = slack  # one free run between index and data, for later records and pages
        else:
            gap = slack * i // (len(keys) - 1) if len(keys) > 1 else 0
        entries.append(Entry(key, consumed + gap, counts[i], len(records[key]), digests[i]))
        consumed += counts[i]
    return seal_layout(entries, records, slots, mode, version)


def seal_layout(entries: list[Entry], values: dict[str, bytes], slots: int, mode: str,
                version: int) -> Layout:
    """Index and data packets for placed `entries`; `values` may hold only some records."""
    tree = _build_v2_tree(entries)
    snapshot = uuid.uuid4().bytes
    digest = tree.root.digest
    directory = Directory(snapshot, slots, mode, entries, digest, version=version)
    packets = {}
    if mode != 'external':
        bootstrap = BOOTSTRAP2.pack(version, MODES.index(mode), slots, len(tree.pages),
                                    tree.height, digest)
        packets[0] = packets[1] = Packet(1, snapshot, bootstrap)
        for page in tree.pages:
            packets[page.slot] = Packet(3 if page.level == 0 else 2, snapshot, page.payload)
    for entry in entries:
        if entry.key not in values:
            continue
        value = values[entry.key]
        key_id = hashlib.sha256(key_bytes(entry.key)).digest()[:8]
        identity, index_id = record_binding(entry, snapshot, digest, version)
        for i in range(entry.count):
            chunk = value[i * CHUNK_SIZE:(i + 1) * CHUNK_SIZE]
            payload = DATA_HEADER.pack(index_id[:16], key_id, i, entry.count) + chunk
            packets[entry.start + i] = Packet(4, identity, payload)
    return Layout(directory, packets, len(tree.pages), tree.height)


def place_changes(previous: Directory, puts: dict[str, bytes],
                  deletes) -> tuple[list[Entry], set[int]] | None:
    """Fit changes around a v3 snapshot's unchanged records.

    Returns the new entries and every slot whose content differs, including slots that
    held deleted data, or None when the free space is too fragmented for a new record.
    """
    before = {entry.key: entry for entry in previous.entries}
    after = {key: entry for key, entry in before.items() if key not in deletes}
    for key, value in puts.items():
        count, old = _chunk_count(value), before.get(key)
        # Start 0 is inside the index region, so it marks a record without a place yet.
        start = old.start if old is not None and old.count == count else 0
        after[key] = Entry(key, start, count, len(value), value_digest(value))
    if not 1 <= len(after) <= MAX_RECORDS_V2:
        return None
    tree = _build_v2_tree([after[key] for key in sorted(after)])
    if tree.height > MAX_HEIGHT:
        return None
    reserved = 2 + len(tree.pages)
    placed = sorted((e for e in after.values() if e.start >= reserved), key=lambda e: e.start)
    waiting = sorted((e for e in after.values() if e.start < reserved),
                     key=lambda e: (-e.count, e.key))
    for entry in waiting:  # the last gap that fits, away from the growing index
        end = previous.slots
        for position in range(len(placed), -1, -1):
            begin = (placed[position - 1].start + placed[position - 1].count if position
                     else reserved)
            if end - begin >= entry.count:
                break
            if position:
                end = placed[position - 1].start
        else:
            return None
        moved = replace(entry, start=end - entry.count)
        placed.insert(position, moved)
        after[entry.key] = moved
    changed = set()
    if previous.mode != 'external':
        old_pages = len(_build_v2_tree(previous.entries).pages)
        changed.update(range(max(reserved, 2 + old_pages)))
    for entry in set(before.values()) ^ set(after.values()):
        changed.update(range(entry.start, entry.start + entry.count))
    return [after[key] for key in sorted(after)], changed


def build_snapshot(records: dict[str, bytes], slots: int, mode: str,
                   version: int = 2) -> Layout:
    if type(version) is not int:
        raise ValueError('Index version must be an integer')
    if version == 1:
        return _build_v1_snapshot(records, slots, mode)
    if version in (2, 3):
        return _build_tree_snapshot(records, slots, mode, version)
    raise UnsupportedVersion(f'Unsupported index version {version}')
