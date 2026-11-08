import hashlib
import json
import struct
import uuid
from dataclasses import dataclass

from .packet import MAX_PAYLOAD, IntegrityError, Packet

MAX_RECORDS = 6
MAX_VALUE = 4096
MAX_KEY = 32
MAX_SLOTS = 600
LEAF_ENTRIES = 2
DATA_HEADER = struct.Struct('>16s8sHH')
CHUNK_SIZE = MAX_PAYLOAD - DATA_HEADER.size
BOOTSTRAP = struct.Struct('>BBHH32s')
MODES = ('external', 'embedded', 'hybrid')
MAX_SIDECAR = 32768


class CapacityExceeded(ValueError):
    """The snapshot exceeds the explicitly bounded v1 profile."""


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


def _validate_entries(entries, slots, minimum):
    previous_key, previous_end = None, minimum
    for entry in entries:
        key_bytes(entry.key)
        _integer(entry.length, 0, MAX_VALUE)
        _integer(entry.start, minimum, slots - 1)
        expected = max(1, (entry.length + CHUNK_SIZE - 1) // CHUNK_SIZE)
        if (type(entry.count) is not int or entry.count != expected
                or entry.start < previous_end or entry.start + entry.count > slots
                or len(entry.digest) != 32
                or (previous_key is not None and entry.key <= previous_key)):
            raise IntegrityError('Invalid record bounds, ordering or digest')
        previous_key, previous_end = entry.key, entry.start + entry.count


@dataclass(frozen=True)
class Directory:
    snapshot: bytes
    slots: int
    mode: str
    entries: list[Entry]
    root_digest: bytes

    def to_bytes(self) -> bytes:
        obj = dict(version=1, profile='dct-v1', snapshot=self.snapshot.hex(), slots=self.slots,
                   mode=self.mode, root_digest=self.root_digest.hex(), entries=[
                       dict(key=e.key, start=e.start, count=e.count, length=e.length,
                            sha256=e.digest.hex()) for e in self.entries])
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()

    @classmethod
    def from_bytes(cls, raw: bytes) -> 'Directory':
        if len(raw) > MAX_SIDECAR:
            raise IntegrityError('Sidecar is too large')
        try:
            obj = json.loads(raw)
            if (type(obj['version']) is not int or obj['version'] != 1
                    or obj['profile'] != 'dct-v1' or obj['mode'] not in MODES
                    or not isinstance(obj['entries'], list)
                    or not 1 <= len(obj['entries']) <= MAX_RECORDS):
                raise IntegrityError('Unsupported directory profile')
            snapshot = bytes.fromhex(obj['snapshot'])
            digest = bytes.fromhex(obj['root_digest'])
            if len(snapshot) != 16 or len(digest) != 32:
                raise IntegrityError('Invalid directory identity')
            slots = _integer(obj['slots'], 1, MAX_SLOTS)
            entries = [Entry(e['key'], e['start'], e['count'], e['length'],
                             bytes.fromhex(e['sha256'])) for e in obj['entries']]
            minimum = 0 if obj['mode'] == 'external' else 3 + (len(entries) + 1) // 2
            _validate_entries(entries, slots, minimum)
            if hashlib.sha256(encode_root(entries)).digest() != digest:
                raise IntegrityError('Sidecar directory digest mismatch')
            return cls(snapshot, slots, obj['mode'], entries, digest)
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
            raise IntegrityError('Invalid sidecar directory') from exc


@dataclass(frozen=True)
class Layout:
    directory: Directory
    packets: dict[int, Packet]


def build_snapshot(records: dict[str, bytes], slots: int, mode: str) -> Layout:
    if mode not in MODES:
        raise ValueError('Unknown index mode')
    if type(slots) is not int or not 1 <= slots <= MAX_SLOTS:
        raise CapacityExceeded('Cover must contain 1..600 whole seconds')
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
    directory = Directory(snapshot, slots, mode, entries, digest)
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
