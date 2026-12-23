import hashlib
import json
import struct
import uuid
from collections import deque
from dataclasses import dataclass, replace

from .codec import PROFILES
from .packet import MAX_PAYLOAD, IntegrityError, Packet, UnsupportedVersion

MAX_RECORDS = 6
MAX_VALUE_V3 = 4096  # per value in index v1 to v3
MAX_KEY = 32
MAX_WINDOWS = 600  # whole one-second windows per cover
MAX_LANES = 16  # codewords per window in any codec profile
MAX_SLOTS = MAX_WINDOWS * MAX_LANES
MAX_RECORDS_V2 = 600
LEAF_ENTRIES = 2
DATA_HEADER = struct.Struct('>16s8sHH')
CHUNK_SIZE = MAX_PAYLOAD - DATA_HEADER.size
MAX_VALUE = MAX_SLOTS * CHUNK_SIZE  # v4: the longest, densest video is the only limit
BOOTSTRAP = struct.Struct('>BBHH32s')
BOOTSTRAP2 = struct.Struct('>BBHHB32s')
MODES = ('external', 'embedded', 'hybrid')
TREE_VERSIONS = (2, 3, 4)  # paged indexes; v1 is the original fixed directory
MOMENT = 1  # extras tag: the record's moment, u32 milliseconds
TOKENS = 2  # extras tag: opaque field-filter tokens, see crypto.field_tokens
CRITICAL_TAG = 128  # readers skip unknown extras below this and refuse the rest
MAX_LENGTH_BYTES = 5  # LEB128 of a u32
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
    extras: bytes = b''  # v4: tagged per-record data, see docs/index-v2.md

    @property
    def moment(self) -> float | None:
        """Seconds into the video this record belongs to, if it was given a moment."""
        raw = _read_extras(self.extras).get(MOMENT)
        return None if raw is None else int.from_bytes(raw, 'big') / 1000

    @property
    def tokens(self) -> bytes:
        """Field-filter tokens of the record's schema, empty if it has none."""
        return _read_extras(self.extras).get(TOKENS, b'')


def moment_extras(seconds: float | None) -> bytes:
    if seconds is None:
        return b''
    if (type(seconds) not in (int, float) or not 0 <= seconds <= MAX_WINDOWS):
        raise ValueError(f'A moment is a number of seconds from 0 to {MAX_WINDOWS}')
    return bytes((MOMENT, 4)) + round(seconds * 1000).to_bytes(4, 'big')


def _token_extras(tokens: bytes) -> bytes:
    return bytes((TOKENS, len(tokens))) + tokens if tokens else b''


def put_extras(key: str, old: Entry | None, moments: dict[str, float | None],
               tokens: dict[str, bytes]) -> bytes:
    """Extras of a put record: it keeps an old moment `moments` does not name, never old tokens."""
    moment = moments[key] if key in moments else old.moment if old is not None else None
    return moment_extras(moment) + _token_extras(tokens.get(key, b''))


def _read_extras(raw: bytes) -> dict[int, bytes]:
    cursor, found, previous = _Cursor(raw), {}, -1
    while cursor.pos < len(raw):
        tag, size = cursor.read(2)
        if tag <= previous or (tag == MOMENT and size != 4):
            raise IntegrityError('Invalid index entry extras')
        if tag >= CRITICAL_TAG:
            raise UnsupportedVersion(f'Unsupported index entry extra {tag}')
        found[tag], previous = cursor.read(size), tag
    return found


def value_digest(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


def record_binding(entry: Entry, snapshot: bytes, root_digest: bytes,
                   version: int) -> tuple[bytes, bytes]:
    """The (packet snapshot, index ID) pair carried by a record's data packets.

    v1 and v2 bind them to the whole snapshot. v3 and v4 bind them to the record's own SHA-256,
    so an unchanged record keeps the same packets, and the same video, in later snapshots.
    """
    return (entry.digest[:16], entry.digest[16:]) if version >= 3 else (snapshot, root_digest)


def _varint(value: int) -> bytes:
    result = bytearray()
    while value > 127:
        result.append(value & 127 | 128)
        value >>= 7
    return bytes(result) + bytes([value])


def _entry_bytes(entry: Entry, version: int = 2) -> bytes:
    key = key_bytes(entry.key)
    if version == 4:
        return (bytes([len(key)]) + key + struct.pack('>H', entry.start) + _varint(entry.length)
                + bytes([len(entry.extras)]) + entry.extras + entry.digest)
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

    def varint(self):
        value = 0
        for i in range(MAX_LENGTH_BYTES):
            byte = self.read(1)[0]
            value |= (byte & 127) << 7 * i
            if byte < 128:
                if i and not byte:
                    raise IntegrityError('Overlong integer in index page')
                return value
        raise IntegrityError('Overlong integer in index page')

    def entry(self, version):
        key = self.key()
        if version == 4:
            start, = struct.unpack('>H', self.read(2))
            length = self.varint()
            extras = self.read(self.read(1)[0])
            _read_extras(extras)
            return Entry(key, start, _chunks(length), length, self.read(32), extras)
        start, chunks, length = struct.unpack('>HBH', self.read(5))
        return Entry(key, start, chunks, length, self.read(32))

    def finish(self):
        if self.pos != len(self.raw):
            raise IntegrityError('Unexpected bytes in index page')


def decode_leaf(raw: bytes) -> list[Entry]:
    cursor = _Cursor(raw)
    count = cursor.read(1)[0]
    if not 1 <= count <= LEAF_ENTRIES:
        raise IntegrityError('Invalid leaf count')
    entries = [cursor.entry(1) for _ in range(count)]
    cursor.finish()
    _validate_entries(entries, MAX_SLOTS, 0, 1)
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
                   slots: int, minimum: int, version: int = 2) -> DecodedPage:
    if len(raw) > MAX_PAYLOAD:
        raise IntegrityError('Index page exceeds packet payload')
    cursor = _Cursor(raw)
    level, count = cursor.read(2)
    if level != expected_level or not 1 <= count <= MAX_PAYLOAD:
        raise IntegrityError('Invalid page level or count')
    if kind != (3 if level == 0 else 2):
        raise IntegrityError('Page kind does not match its level')
    if level == 0:
        entries = [cursor.entry(version) for _ in range(count)]
        cursor.finish()
        _validate_entries(entries, slots, minimum, version)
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


def _chunks(length: int) -> int:
    return max(1, (length + CHUNK_SIZE - 1) // CHUNK_SIZE)


def _validate_entries(entries, slots, minimum, version):
    """v1 and v2 place records in key order; later versions only forbid overlaps."""
    ordered, limit = version <= 2, MAX_VALUE if version == 4 else MAX_VALUE_V3
    if not ordered:
        if any(a.key >= b.key for a, b in zip(entries, entries[1:])):
            raise IntegrityError('Invalid record bounds, ordering or digest')
        for entry in entries:
            _integer(entry.start, minimum, slots - 1)
        entries = sorted(entries, key=lambda entry: entry.start)
    previous_key, previous_end = None, minimum
    for entry in entries:
        key_bytes(entry.key)
        _integer(entry.length, 0, limit)
        _integer(entry.start, minimum, slots - 1)
        expected = _chunks(entry.length)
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
                            sha256=e.digest.hex(),
                            **({'extras': e.extras.hex()} if e.extras else {}))
                       for e in self.entries])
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
            if type(version) is int and version not in (1, *TREE_VERSIONS):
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
                             bytes.fromhex(e['sha256']),
                             bytes.fromhex(e.get('extras', '')) if version == 4 else b'')
                       for e in obj['entries']]
            if version == 1:
                minimum = 0 if obj['mode'] == 'external' else 3 + (len(entries) + 1) // 2
                _validate_entries(entries, slots, minimum, 1)
                if hashlib.sha256(encode_root(entries)).digest() != digest:
                    raise IntegrityError('Sidecar directory digest mismatch')
                return cls(snapshot, slots, obj['mode'], entries, digest, version=1,
                           profile=profile)
            _validate_entries(entries, slots, 0, version)
            for entry in entries:
                _read_extras(entry.extras)
            tree = _build_v2_tree(entries, version)
            if tree.height > MAX_HEIGHT:
                raise IntegrityError('Directory tree exceeds maximum height')
            _validate_entries(entries, slots, 2 + len(tree.pages), version)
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


def _build_v2_tree(entries: list[Entry], version: int = 2) -> _Tree:
    leaves = [_Page(0, entries=group)
              for group in _groups(entries, lambda e: len(_entry_bytes(e, version)))]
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
                            + b''.join(_entry_bytes(entry, version) for entry in page.entries))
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
        _chunk_count(value, MAX_VALUE_V3)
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


def _chunk_count(value: bytes, limit: int = MAX_VALUE) -> int:
    if not isinstance(value, bytes) or len(value) > limit:
        raise CapacityExceeded(f'Values must be bytes, at most {limit} per record')
    return _chunks(len(value))


def check_room(entries: list[Entry], slots: int, lanes: int, version: int = 4) -> int:
    """Slots the index of these key-sorted entries takes; CapacityExceeded if all need too many."""
    tree = _build_v2_tree(entries, version)
    if tree.height > MAX_HEIGHT:
        raise CapacityExceeded('Index tree exceeds maximum height')
    reserved = 2 + len(tree.pages)
    needed = reserved + sum(entry.count for entry in entries)
    if needed > slots:
        largest = max(entries, key=lambda entry: entry.count)
        raise CapacityExceeded(
            f'The records and their index need {-(-needed // lanes)} s of video, but this one has '
            f'{slots // lanes} s. The largest record, {largest.key!r}, has {largest.length} bytes '
            f'and takes {-(-largest.count // lanes)} s. Use a longer video'
            + (' or the dct-v2 codec profile, which holds seven times as much.' if lanes == 1
               else ' or store less.'))
    return reserved


def arrange(entries: list[Entry], slots: int, lanes: int, version: int = 4) -> list[Entry]:
    """Place these key-sorted entries in an empty video, or say why they do not fit."""
    placed = _place(entries, [], check_room(entries, slots, lanes, version), slots, lanes)
    if placed is None:
        raise CapacityExceeded('The free seconds are too scattered for the largest record')
    return sorted(placed, key=lambda e: e.key)


def largest_value(entries: list[Entry], key: str, extras: bytes, slots: int,
                  lanes: int) -> int:
    """The most bytes `key` could hold in one snapshot with the other `entries`."""
    others = [entry for entry in entries if entry.key != key]
    fits, too_many = 0, slots + 1
    while too_many - fits > 1:
        count = (fits + too_many) // 2
        entry = Entry(key, 0, count, count * CHUNK_SIZE, bytes(32), extras)
        try:
            arrange(sorted([*others, entry], key=lambda e: e.key), slots, lanes)
            fits = count
        except CapacityExceeded:
            too_many = count
    return fits * CHUNK_SIZE


def _build_tree_snapshot(records: dict[str, bytes], slots: int, mode: str,
                         version: int, moments: dict[str, float | None], lanes: int,
                         tokens: dict[str, bytes]) -> Layout:
    if mode not in MODES:
        raise ValueError('Unknown index mode')
    if type(slots) is not int or not 1 <= slots <= MAX_SLOTS:
        raise CapacityExceeded(f'Cover must provide 1..{MAX_SLOTS} slots')
    if not 1 <= len(records) <= MAX_RECORDS_V2:
        raise CapacityExceeded(f'V{version} requires 1..600 records')
    keys = sorted(records)
    limit = MAX_VALUE if version == 4 else MAX_VALUE_V3
    counts = [_chunk_count(records[key], limit) for key in keys]
    digests = [value_digest(records[key]) for key in keys]
    placeholders = [Entry(key, 0, counts[i], len(records[key]), digests[i],
                          moment_extras(moments.get(key)) + _token_extras(tokens.get(key, b'')))
                    for i, key in enumerate(keys)]
    if version > 2:
        entries = arrange(placeholders, slots, lanes, version)
        return seal_layout(entries, records, slots, mode, version)
    reserved = check_room(placeholders, slots, lanes, version)
    slack = slots - reserved - sum(counts)
    entries, consumed = [], reserved
    for i, key in enumerate(keys):
        gap = slack * i // (len(keys) - 1) if len(keys) > 1 else 0
        entries.append(Entry(key, consumed + gap, counts[i], len(records[key]), digests[i]))
        consumed += counts[i]
    return seal_layout(entries, records, slots, mode, version)


def seal_layout(entries: list[Entry], values: dict[str, bytes], slots: int, mode: str,
                version: int) -> Layout:
    """Index and data packets for placed `entries`; `values` may hold only some records."""
    tree = _build_v2_tree(entries, version)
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


def _deadline(entry: Entry, slots: int, lanes: int) -> int:
    """The slot a record must end at: its moment's second, else the end of the video."""
    return slots if entry.moment is None else (int(entry.moment) + 1) * lanes


def _place(waiting: list[Entry], placed: list[Entry], reserved: int, slots: int,
           lanes: int) -> list[Entry] | None:
    """Put each waiting record in the last gap before its deadline, away from the index.

    Records with a moment go first, latest moment first, so that several in one second
    each land as close to it as possible. None when a record without a moment fits nowhere.
    """
    placed = sorted(placed, key=lambda e: e.start)
    # Filled from the end, so ties go in reverse key order to read in key order.
    waiting = sorted(waiting, key=lambda e: e.key, reverse=True)
    for entry in sorted(waiting, key=lambda e: (e.moment is None, -(e.moment or 0), -e.count)):
        limit = _deadline(entry, slots, lanes)
        if limit > slots:
            raise CapacityExceeded(f'The moment of {entry.key!r} is after the end of the video')
        end = slots
        for position in range(len(placed), -1, -1):
            begin = (placed[position - 1].start + placed[position - 1].count if position
                     else reserved)
            if min(end, limit) - begin >= entry.count:
                break
            if position:
                end = placed[position - 1].start
        else:
            if entry.moment is None:
                return None
            raise CapacityExceeded(
                f'No free second for {entry.key!r} by {entry.moment:g} s: the index fills the '
                f'first {-(-reserved // lanes)} s, and other records may fill the rest')
        placed.insert(position, replace(entry, start=min(end, limit) - entry.count))
    return placed


def place_changes(previous: Directory, puts: dict[str, bytes], deletes,
                  moments: dict[str, float | None] = {},
                  lanes: int = 1, tokens: dict[str, bytes] = {}) -> tuple[list[Entry], set[int]] | None:
    """Fit changes around the unchanged records of a v3 or v4 snapshot, for a v4 one.

    A put record keeps its moment unless `moments` names it, and never its old tokens, which
    describe the replaced value. Returns the new entries and
    every slot whose content differs, including slots that held deleted data, or None when
    the free space is too fragmented or a moment has no room.
    """
    before = {entry.key: entry for entry in previous.entries}
    after = {key: entry for key, entry in before.items() if key not in deletes}
    for key, value in puts.items():
        count, old = _chunk_count(value), before.get(key)
        # Start 0 is inside the index region, so it marks a record without a place yet.
        entry = Entry(key, 0, count, len(value), value_digest(value),
                      put_extras(key, old, moments, tokens))
        keep = old is not None and (old.count, old.moment) == (count, entry.moment)
        after[key] = replace(entry, start=old.start) if keep else entry
    if not 1 <= len(after) <= MAX_RECORDS_V2:
        return None
    tree = _build_v2_tree([after[key] for key in sorted(after)], 4)
    if tree.height > MAX_HEIGHT:
        return None
    reserved = 2 + len(tree.pages)
    placed = [e for e in after.values() if e.start >= reserved]
    waiting = [e for e in after.values() if e.start < reserved]
    # A record without a moment gives up the seconds a new moment needs.
    wanted = [(end - e.count, end) for e in waiting if e.moment is not None
              for end in [_deadline(e, previous.slots, lanes)]]
    moving = [e for e in placed if e.moment is None
              and any(e.start < end and start < e.start + e.count for start, end in wanted)]
    try:
        placed = _place(waiting + moving, [e for e in placed if e not in moving], reserved,
                        previous.slots, lanes)
    except CapacityExceeded:
        return None  # a full encode may find room, or reports why not
    if placed is None:
        return None
    after = {entry.key: entry for entry in placed}
    changed = set()
    if previous.mode != 'external':
        old_pages = len(_build_v2_tree(previous.entries, previous.version).pages)
        changed.update(range(max(reserved, 2 + old_pages)))
    for entry in set(before.values()) ^ set(after.values()):
        changed.update(range(entry.start, entry.start + entry.count))
    return [after[key] for key in sorted(after)], changed


def build_snapshot(records: dict[str, bytes], slots: int, mode: str,
                   version: int = 2, moments: dict[str, float | None] = {},
                   lanes: int = 1, tokens: dict[str, bytes] = {}) -> Layout:
    """`moments` (v4) ties keys to a second of the video; `lanes` is the slots per second.
    `tokens` (v4) are the field-filter tokens of keys."""
    if type(version) is not int:
        raise ValueError('Index version must be an integer')
    if any(seconds is not None for seconds in moments.values()) and version != 4:
        raise ValueError('Only index v4 stores moments')
    if tokens and version != 4:
        raise ValueError('Only index v4 stores field-filter tokens')
    if not moments.keys() <= records.keys():
        raise ValueError('Every moment needs a record with its key')
    if version == 1:
        return _build_v1_snapshot(records, slots, mode)
    if version in TREE_VERSIONS:
        return _build_tree_snapshot(records, slots, mode, version, moments, lanes, tokens)
    raise UnsupportedVersion(f'Unsupported index version {version}')
