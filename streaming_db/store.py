import hashlib
import os
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from .index import (
    BOOTSTRAP, DATA_HEADER, MAX_SIDECAR, MODES, Directory, _validate_entries,
    build_snapshot, decode_leaf, decode_root, key_bytes,
)
from .media import HLSSource, cover_profile, encode_media
from .mp4 import MP4Source
from .packet import IntegrityError


def encode(cover: str | Path, records: dict[str, bytes], output: str | Path,
           mode: str = 'hybrid') -> Path:
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    cover = Path(cover).resolve(strict=True)
    fps, slots = cover_profile(cover)
    layout = build_snapshot(records, slots, mode)
    with tempfile.TemporaryDirectory(prefix='.video-db-', dir=output.parent) as scratch:
        stage = Path(scratch)
        encode_media(cover, stage, layout.packets, fps, slots)
        if mode != 'embedded':
            (stage / 'index.json').write_bytes(layout.directory.to_bytes())
        output.mkdir()
        try:
            for path in stage.iterdir():
                os.replace(path, output / path.name)
        except OSError:
            shutil.rmtree(output)
            raise
    return output / 'video.m3u8'


class VideoStore:
    def __init__(self, manifest: str | Path, sidecar: str | Path | None = None,
                 mode: str = 'hybrid'):
        if mode not in MODES:
            raise ValueError('Unknown read mode')
        source_type = MP4Source if urlsplit(str(manifest)).path.endswith('.mp4') else HLSSource
        self.source = source_type(manifest)
        self.sidecar, self.mode = sidecar, mode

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
                        self._record(directory.entries[0], directory.snapshot, directory.root_digest)
                        raise KeyError(key)
                    return self._record(entry, directory.snapshot, directory.root_digest)
                except IntegrityError:
                    if self.mode == 'external':
                        raise
            entry, snapshot, digest = self._embedded(key)
            return self._record(entry, snapshot, digest)
        finally:
            self.stats.elapsed_seconds += time.monotonic() - start

    def _external(self):
        if self.sidecar is None:
            location = self.source.sibling('index.json')
            raw = self.source.fetch(location, MAX_SIDECAR)
        elif str(self.sidecar).startswith(('http://', 'https://')):
            raw = self.source.fetch(str(self.sidecar), MAX_SIDECAR)
        else:
            self.stats.requests.append(Path(self.sidecar).name)
            try:
                with Path(self.sidecar).open('rb') as source:
                    raw = source.read(MAX_SIDECAR + 1)
            except OSError as exc:
                raise IntegrityError('Cannot read sidecar') from exc
            self.stats.bytes_received += len(raw)
        directory = Directory.from_bytes(raw)
        if directory.slots != self.source.slots:
            raise IntegrityError('Directory and media duration disagree')
        return directory

    def _embedded(self, key):
        bootstrap = None
        for slot in (0, 1):
            try:
                packet = self.source.packet(slot)
                if packet.kind != 1 or len(packet.payload) != BOOTSTRAP.size:
                    raise IntegrityError('Not a bootstrap packet')
                profile, mode, slots, root_slot, digest = BOOTSTRAP.unpack(packet.payload)
                if (profile != 1 or mode not in (1, 2) or slots != self.source.slots
                        or root_slot != 2):
                    raise IntegrityError('Unsupported bootstrap or duration mismatch')
                root = self.source.packet(root_slot)
                if (root.kind != 2 or root.snapshot != packet.snapshot
                        or hashlib.sha256(root.payload).digest() != digest):
                    raise IntegrityError('Root identity or digest mismatch')
                bootstrap = packet
                break
            except IntegrityError:
                continue
        if bootstrap is None:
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
                _validate_entries(entries, slots, 3 + len(bounds))
                if entries[-1].key != last_key or (previous and entries[0].key <= previous):
                    raise IntegrityError('Leaf does not match root key range')
                entry = next((e for e in entries if e.key == key), None)
                if entry is None:
                    raise KeyError(key)
                return entry, bootstrap.snapshot, digest
            previous = last_key
        raise KeyError(key)

    def _record(self, entry, snapshot, digest):
        chunks = []
        key_id = hashlib.sha256(key_bytes(entry.key)).digest()[:8]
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
