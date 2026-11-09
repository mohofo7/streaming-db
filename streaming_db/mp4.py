import os
import re
import selectors
import struct
import subprocess
import tempfile
import time
from dataclasses import dataclass
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

import numpy as np

from .codec import HEIGHT, WIDTH, DCTCodec
from .index import MAX_SLOTS
from .media import (
    SAMPLES_PER_WINDOW,
    MediaError,
    UnsupportedRandomAccess,
    _BoundedSource,
    _NoRedirect,
)
from .packet import Packet

MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_WINDOW_BYTES = 16 * 1024 * 1024
MAX_DECODE_SAMPLES = 600
MAX_TOP_LEVEL_BOXES = 32
DECODE_TIMEOUT = 60

_CONTENT_RANGE = re.compile(r'bytes (\d+)-(\d+)/(\d+)\Z')


@dataclass
class _Track:
    timescale: int
    duration: int
    media_time: int
    presentation_duration: int
    presentation_timescale: int
    offsets: np.ndarray
    sizes: np.ndarray
    dts: np.ndarray
    cts: np.ndarray
    sync: np.ndarray
    length_size: int
    sps: list[bytes]
    pps: list[bytes]


class _Cursor:
    def __init__(self, raw: bytes, start: int = 0, end: int | None = None):
        self.raw = raw
        self.pos = start
        self.end = len(raw) if end is None else end

    def take(self, count: int) -> bytes:
        if count < 0 or self.pos + count > self.end:
            raise MediaError('Truncated MP4 metadata')
        value = self.raw[self.pos:self.pos + count]
        self.pos += count
        return value

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return struct.unpack('>H', self.take(2))[0]

    def i16(self):
        return struct.unpack('>h', self.take(2))[0]

    def u32(self):
        return struct.unpack('>I', self.take(4))[0]

    def i32(self):
        return struct.unpack('>i', self.take(4))[0]

    def u64(self):
        return struct.unpack('>Q', self.take(8))[0]

    def i64(self):
        return struct.unpack('>q', self.take(8))[0]

    def box(self):
        start = self.pos
        size = self.u32()
        kind = self.take(4)
        header = 8
        if size == 1:
            size = self.u64()
            header = 16
        elif size == 0:
            size = self.end - start
        if size < header or start + size > self.end:
            raise MediaError('Invalid MP4 box bounds')
        self.pos = start + size
        return kind.decode('ascii', 'replace'), self.raw[start + header:self.pos]


def _boxes(raw: bytes):
    cursor = _Cursor(raw)
    while cursor.pos < cursor.end:
        yield cursor.box()


def _fullbox(raw: bytes):
    cursor = _Cursor(raw)
    version = cursor.u8()
    flags = cursor.take(3)
    return version, flags, cursor


def _children(raw: bytes, kind: str):
    for child_kind, child in _boxes(raw):
        if child_kind == kind:
            yield child


def _contains_fragment(raw: bytes):
    containers = {'moov', 'trak', 'mdia', 'minf', 'stbl', 'edts', 'dinf', 'mvex', 'moof', 'traf'}
    for kind, child in _boxes(raw):
        if kind in ('moof', 'mvex'):
            return True
        if kind in containers and _contains_fragment(child):
            return True
    return False


def _only_child(raw: bytes, kind: str, required=True):
    found = list(_children(raw, kind))
    if len(found) > 1:
        raise MediaError(f'Duplicate MP4 {kind} box')
    if required and not found:
        raise MediaError(f'Missing MP4 {kind} box')
    return found[0] if found else None


def _annex_b(sample: bytes, sps: list[bytes], pps: list[bytes], length_size: int = 4):
    if length_size not in (1, 2, 4):
        raise MediaError('Unsupported H.264 NAL length size')
    output = bytearray()
    if sps or pps:
        for nal in (*sps, *pps):
            output += b'\0\0\0\1' + nal
    offset = 0
    while offset < len(sample):
        if offset + length_size > len(sample):
            raise MediaError('H.264 NAL lengths do not tile sample')
        length = int.from_bytes(sample[offset:offset + length_size], 'big')
        offset += length_size
        if not length or length > len(sample) - offset:
            raise MediaError('H.264 NAL lengths do not tile sample')
        output += b'\0\0\0\1' + sample[offset:offset + length]
        offset += length
    if offset != len(sample):
        raise MediaError('H.264 NAL lengths do not tile sample')
    return bytes(output)


def _parse_mvhd(raw: bytes):
    version, _, cursor = _fullbox(raw)
    if version == 0:
        cursor.take(8)
        timescale = cursor.u32()
        duration = cursor.u32()
    elif version == 1:
        cursor.take(16)
        timescale = cursor.u32()
        duration = cursor.u64()
    else:
        raise UnsupportedRandomAccess('Unsupported mvhd version')
    if not timescale or not duration:
        raise MediaError('Invalid MP4 movie timing')
    return timescale, duration


def _parse_mdhd(raw: bytes):
    version, _, cursor = _fullbox(raw)
    if version == 0:
        cursor.take(8)
        timescale = cursor.u32()
        duration = cursor.u32()
    elif version == 1:
        cursor.take(16)
        timescale = cursor.u32()
        duration = cursor.u64()
    else:
        raise UnsupportedRandomAccess('Unsupported mdhd version')
    if not timescale or not duration:
        raise MediaError('Invalid MP4 media timing')
    return timescale, duration


def _parse_elst(raw: bytes):
    version, _, cursor = _fullbox(raw)
    count = cursor.u32()
    if count != 1:
        raise UnsupportedRandomAccess('Unsupported MP4 edit list')
    if version == 0:
        segment_duration = cursor.u32()
        media_time = cursor.i32()
    elif version == 1:
        segment_duration = cursor.u64()
        media_time = cursor.i64()
    else:
        raise UnsupportedRandomAccess('Unsupported elst version')
    rate_integer = cursor.i16()
    rate_fraction = cursor.i16()
    if media_time < 0 or (rate_integer, rate_fraction) != (1, 0):
        raise UnsupportedRandomAccess('Unsupported MP4 edit list')
    return media_time, segment_duration


def _parse_hdlr(raw: bytes):
    version, _, cursor = _fullbox(raw)
    if version != 0:
        raise UnsupportedRandomAccess('Unsupported hdlr version')
    cursor.take(4)
    return cursor.take(4).decode('ascii', 'replace')


def _parse_stsd(raw: bytes):
    _, _, cursor = _fullbox(raw)
    if cursor.u32() != 1:
        raise UnsupportedRandomAccess('Exactly one MP4 sample description is required')
    kind, entry = cursor.box()
    if cursor.pos != cursor.end:
        raise MediaError('Unexpected sample description data')
    if kind != 'avc1':
        raise UnsupportedRandomAccess('Only avc1 H.264 video is supported')
    if len(entry) < 78:
        raise MediaError('Truncated avc1 sample entry')
    width, height = struct.unpack_from('>HH', entry, 24)
    if (width, height) != (WIDTH, HEIGHT):
        raise UnsupportedRandomAccess('MP4 video must be 1280x720')
    avc_config = _only_child(entry[78:], 'avcC')
    config_cursor = _Cursor(avc_config)
    if config_cursor.take(1)[0] != 1:
        raise UnsupportedRandomAccess('Unsupported avcC configuration')
    config_cursor.take(3)
    length_size = (config_cursor.u8() & 3) + 1
    if length_size not in (1, 2, 4):
        raise UnsupportedRandomAccess('Unsupported H.264 NAL length size')
    sps_count = config_cursor.u8() & 0x1f
    sps = [config_cursor.take(config_cursor.u16()) for _ in range(sps_count)]
    pps_count = config_cursor.u8()
    pps = [config_cursor.take(config_cursor.u16()) for _ in range(pps_count)]
    if not sps or not pps:
        raise MediaError('avcC has no SPS or PPS')
    return length_size, sps, pps


def _parse_stts(raw: bytes):
    version, _, cursor = _fullbox(raw)
    if version != 0:
        raise UnsupportedRandomAccess('Unsupported stts version')
    entries = cursor.u32()
    values = []
    total = 0
    for _ in range(entries):
        count, delta = cursor.u32(), cursor.u32()
        if not count or not delta:
            raise MediaError('Invalid stts entry')
        total += count
        if total > MAX_SLOTS * 60:
            raise UnsupportedRandomAccess('MP4 sample count exceeds budget')
        values.extend([delta] * count)
    return np.asarray(values, dtype=np.int64)


def _parse_ctts(raw: bytes, sample_count: int):
    version, _, cursor = _fullbox(raw)
    if version not in (0, 1):
        raise UnsupportedRandomAccess('Unsupported ctts version')
    entries = cursor.u32()
    values = []
    for _ in range(entries):
        count = cursor.u32()
        offset = cursor.i32() if version == 1 else cursor.u32()
        if not count:
            raise MediaError('Invalid ctts entry')
        if len(values) + count > sample_count:
            raise MediaError('ctts and stts sample counts disagree')
        values.extend([offset] * count)
    if len(values) != sample_count:
        raise MediaError('ctts and stts sample counts disagree')
    return np.asarray(values, dtype=np.int64)


def _parse_stss(raw: bytes, sample_count: int):
    version, _, cursor = _fullbox(raw)
    if version != 0:
        raise UnsupportedRandomAccess('Unsupported stss version')
    entries = cursor.u32()
    sync = np.zeros(sample_count, dtype=bool)
    for _ in range(entries):
        sample = cursor.u32()
        if not 1 <= sample <= sample_count:
            raise MediaError('Invalid stss sample index')
        sync[sample - 1] = True
    return sync


def _parse_stsz(raw: bytes):
    version, _, cursor = _fullbox(raw)
    if version != 0:
        raise UnsupportedRandomAccess('Unsupported stsz version')
    sample_size = cursor.u32()
    sample_count = cursor.u32()
    if not sample_count:
        raise MediaError('MP4 has no video samples')
    if sample_count > MAX_SLOTS * 60:
        raise UnsupportedRandomAccess('MP4 sample count exceeds budget')
    if sample_size:
        sizes = np.full(sample_count, sample_size, dtype=np.int64)
    else:
        sizes = np.asarray([cursor.u32() for _ in range(sample_count)], dtype=np.int64)
    if np.any(sizes <= 0):
        raise MediaError('Invalid MP4 sample size')
    return sizes


def _parse_stsc(raw: bytes):
    version, _, cursor = _fullbox(raw)
    if version != 0:
        raise UnsupportedRandomAccess('Unsupported stsc version')
    entries = cursor.u32()
    result = []
    previous = 0
    for _ in range(entries):
        first_chunk, samples_per_chunk, description = cursor.u32(), cursor.u32(), cursor.u32()
        if (first_chunk <= previous or not samples_per_chunk or description != 1):
            raise MediaError('Invalid stsc table')
        result.append((first_chunk, samples_per_chunk))
        previous = first_chunk
    if not result or result[0][0] != 1:
        raise MediaError('Invalid stsc table')
    return result


def _parse_offsets(raw: bytes, wide: bool):
    version, _, cursor = _fullbox(raw)
    if version != 0:
        raise UnsupportedRandomAccess('Unsupported chunk offset table version')
    count = cursor.u32()
    values = [cursor.u64() if wide else cursor.u32() for _ in range(count)]
    if any(value > np.iinfo(np.int64).max for value in values):
        raise MediaError('MP4 chunk offset exceeds supported integer range')
    return np.asarray(values, dtype=np.int64)


def _expand_tables(stbl, total_size: int):
    stts = _parse_stts(_only_child(stbl, 'stts'))
    if len(stts) > MAX_SLOTS * 60:
        raise UnsupportedRandomAccess('MP4 sample count exceeds budget')
    ctts_raw = _only_child(stbl, 'ctts', required=False)
    ctts = _parse_ctts(ctts_raw, len(stts)) if ctts_raw is not None else np.zeros(len(stts), dtype=np.int64)
    if _only_child(stbl, 'stz2', required=False) is not None:
        raise UnsupportedRandomAccess('stz2 sample sizes are not supported')
    stsz = _only_child(stbl, 'stsz')
    sizes = _parse_stsz(stsz)
    if len(sizes) != len(stts):
        raise MediaError('stts and stsz sample counts disagree')
    stsc = _parse_stsc(_only_child(stbl, 'stsc'))
    stco = _only_child(stbl, 'stco', required=False)
    co64 = _only_child(stbl, 'co64', required=False)
    if (stco is None) == (co64 is None):
        raise MediaError('Exactly one MP4 chunk offset table is required')
    offsets = _parse_offsets(co64 or stco, co64 is not None)
    if not len(offsets):
        raise MediaError('MP4 has no chunks')
    sample_offsets = np.zeros(len(sizes), dtype=np.int64)
    sample = 0
    for index, (first_chunk, samples_per_chunk) in enumerate(stsc):
        end_chunk = stsc[index + 1][0] if index + 1 < len(stsc) else len(offsets) + 1
        if end_chunk > len(offsets) + 1:
            raise MediaError('stsc references a missing chunk')
        for chunk in range(first_chunk, end_chunk):
            if sample + samples_per_chunk > len(sizes):
                raise MediaError('stsc has too many samples')
            current = int(offsets[chunk - 1])
            for item in range(samples_per_chunk):
                sample_offsets[sample + item] = current
                current += int(sizes[sample + item])
            sample += samples_per_chunk
    if sample != len(sizes):
        raise MediaError('stsc and stsz sample counts disagree')
    if np.any(sample_offsets < 0) or np.any(sample_offsets > np.iinfo(np.int64).max - sizes):
        raise MediaError('MP4 sample offset exceeds supported integer range')
    if np.any(sample_offsets + sizes > total_size):
        raise MediaError('MP4 sample exceeds file bounds')
    sync_raw = _only_child(stbl, 'stss', required=False)
    sync = (_parse_stss(sync_raw, len(sizes))
            if sync_raw is not None else np.ones(len(sizes), dtype=bool))
    dts = np.empty(len(stts), dtype=np.int64)
    current = 0
    for index, delta in enumerate(stts):
        dts[index] = current
        current += int(delta)
    return sample_offsets, sizes, dts, dts + ctts, sync


def _parse_video_track(trak: bytes, movie_timescale: int, total_size: int):
    mdia = None
    for kind, child in _boxes(trak):
        if kind == 'mdia':
            mdia = child
    if mdia is None:
        raise MediaError('Video track has no mdia')
    handler = next((_parse_hdlr(child) for kind, child in _boxes(mdia) if kind == 'hdlr'), None)
    if handler != 'vide':
        return None
    edit = None
    for kind, child in _boxes(trak):
        if kind == 'edts':
            edit = _only_child(child, 'elst')
    mdhd = _only_child(mdia, 'mdhd')
    timescale, duration = _parse_mdhd(mdhd)
    stbl = None
    for kind, child in _boxes(mdia):
        if kind == 'minf':
            stbl = _only_child(child, 'stbl')
    if stbl is None:
        raise MediaError('Video track has no sample table')
    length_size, sps, pps = _parse_stsd(_only_child(stbl, 'stsd'))
    offsets, sizes, dts, cts, sync = _expand_tables(stbl, total_size)
    if edit is None:
        media_time, presentation_duration, presentation_timescale = 0, duration, timescale
    else:
        media_time, presentation_duration = _parse_elst(edit)
        presentation_timescale = movie_timescale
    return _Track(timescale, duration, media_time, presentation_duration,
                  presentation_timescale, offsets, sizes, dts, cts, sync,
                  length_size, sps, pps)


class MP4Source(_BoundedSource):
    """Bounded random access to the supported H.264 MP4 subset."""

    def __init__(self, manifest: str | Path):
        parsed = urlsplit(str(manifest))
        if parsed.scheme not in ('http', 'https'):
            raise UnsupportedRandomAccess('MP4 random access requires an HTTP(S) URL')
        super().__init__(manifest)
        self.codec = DCTCodec()
        self._total_size = None
        self._identity = None
        moov = None
        offset = 0
        top_boxes = 0
        while self._total_size is None or offset < self._total_size:
            top_boxes += 1
            if top_boxes > MAX_TOP_LEVEL_BOXES:
                raise UnsupportedRandomAccess('Too many MP4 top-level boxes')
            total = self._total_size
            if total is not None and offset + 8 > total:
                raise MediaError('Truncated MP4 box header')
            header = self._range(offset, offset + 7)
            if len(header) < 8:
                raise MediaError('Truncated MP4 box header')
            if struct.unpack_from('>I', header)[0] == 1:
                total = self._total_size
                if offset + 16 > total:
                    raise MediaError('Truncated MP4 extended box header')
                extended = self._range(offset + 8, offset + 15)
                if len(extended) < 8:
                    raise MediaError('Truncated MP4 extended box header')
                header += extended
            size, kind, header_size = self._header(header)
            total = self._total_size
            if size == 0:
                size = total - offset
            if size < header_size or offset + size > total:
                raise MediaError('Invalid MP4 top-level box bounds')
            if kind in ('moof', 'mvex'):
                raise UnsupportedRandomAccess('Fragmented MP4 is not supported')
            if kind == 'moov':
                if moov is not None:
                    raise MediaError('Multiple moov boxes')
                if size > MAX_METADATA_BYTES:
                    raise UnsupportedRandomAccess('MP4 metadata exceeds budget')
                raw_moov = self._range(offset, offset + size - 1)
                moov = raw_moov[header_size:]
            offset += size
        if moov is None:
            raise MediaError('MP4 has no moov box')
        if _contains_fragment(moov):
            raise UnsupportedRandomAccess('Fragmented MP4 is not supported')
        self._parse_metadata(moov)

    def _header(self, raw: bytes):
        if len(raw) < 8:
            raise MediaError('Truncated MP4 box header')
        size = struct.unpack_from('>I', raw)[0]
        kind = raw[4:8].decode('ascii', 'replace')
        if size == 1:
            if len(raw) < 16:
                raise MediaError('Truncated MP4 extended box header')
            return struct.unpack_from('>Q', raw, 8)[0], kind, 16
        return size, kind, 8

    def _range(self, start: int, end: int):
        if start < 0 or end < start:
            raise MediaError('Invalid byte range')
        if self._total_size is not None and start > self._total_size - 1:
            raise MediaError('Range starts beyond resource')
        if self._total_size is not None and end > self._total_size - 1:
            raise MediaError('Range ends beyond resource')
        if len(self.stats.requests) - self._request_base >= 64:
            raise MediaError('Per-lookup request budget exceeded')
        path = urlsplit(self.manifest).path or '/'
        self.stats.requests.append(f'{path} bytes={start}-{end}')
        request = Request(self.manifest, headers={
            'Range': f'bytes={start}-{end}',
            'Accept-Encoding': 'identity',
        })
        if self._identity is not None:
            etag, _ = self._identity
            if etag is not None and not etag.startswith('W/'):
                request.add_header('If-Match', etag)
        opener = build_opener(_NoRedirect())
        try:
            response = opener.open(request, timeout=10)
        except HTTPError as exc:
            exc.close()
            raise MediaError('HTTP Range request failed') from exc
        except (OSError, URLError) as exc:
            raise MediaError('Cannot fetch requested range') from exc
        with response:
            if response.status == 200:
                raise UnsupportedRandomAccess('Server ignored Range')
            if response.status != 206:
                raise MediaError('Expected HTTP 206 for byte range')
            content_type = response.headers.get('Content-Type', '').lower()
            if 'multipart/byteranges' in content_type:
                raise MediaError('Multipart byte ranges are not supported')
            match = _CONTENT_RANGE.fullmatch(response.headers.get('Content-Range', ''))
            if match is None:
                raise MediaError('Malformed Content-Range')
            response_start, response_end, total = map(int, match.groups())
            expected_end = min(end, total - 1)
            if response_start != start or response_end != expected_end:
                raise MediaError('Content-Range does not match request')
            if total > np.iinfo(np.int64).max:
                raise MediaError('MP4 resource exceeds supported integer range')
            if self._total_size is None:
                self._total_size = total
            elif total != self._total_size:
                raise MediaError('Resource changed during read')
            identity = (response.headers.get('ETag'), response.headers.get('Last-Modified'))
            if self._identity is None:
                if identity == (None, None):
                    raise UnsupportedRandomAccess(
                        'No validator to bind range responses to one resource')
                self._identity = identity
            elif identity != self._identity:
                raise MediaError('Resource changed during read')
            expected_length = response_end - response_start + 1
            content_length = response.headers.get('Content-Length')
            if content_length is not None:
                try:
                    if int(content_length) != expected_length:
                        raise MediaError('Content-Length does not match range')
                except ValueError as exc:
                    raise MediaError('Invalid Content-Length') from exc
            try:
                body = response.read(expected_length + 1)
            except IncompleteRead as exc:
                self.stats.bytes_received += len(exc.partial)
                raise MediaError('Truncated range response') from exc
            except OSError as exc:
                raise MediaError('Cannot read range response') from exc
            self.stats.bytes_received += len(body)
            if len(body) != expected_length:
                raise MediaError('Truncated range response')
            return body

    def _parse_metadata(self, moov: bytes):
        movie = _only_child(moov, 'mvhd')
        movie_timescale, _ = _parse_mvhd(movie)
        tracks = []
        for kind, child in _boxes(moov):
            if kind == 'trak':
                track = _parse_video_track(child, movie_timescale, self._total_size)
                if track is not None:
                    tracks.append(track)
        if len(tracks) != 1:
            raise UnsupportedRandomAccess('MP4 must contain exactly one video track')
        self._track = tracks[0]
        slots = self._track.presentation_duration // self._track.presentation_timescale
        if not 1 <= slots <= MAX_SLOTS:
            raise UnsupportedRandomAccess('MP4 duration is outside the supported profile')
        self.slots = int(slots)

    def _sample_bytes(self, first: int, last: int):
        ranges = []
        current_start = int(self._track.offsets[first])
        current_end = current_start + int(self._track.sizes[first]) - 1
        range_first = first
        for index in range(first + 1, last + 1):
            start = int(self._track.offsets[index])
            end = start + int(self._track.sizes[index]) - 1
            if start == current_end + 1:
                current_end = end
            else:
                ranges.append((range_first, index - 1, current_start, current_end))
                range_first, current_start, current_end = index, start, end
        ranges.append((range_first, last, current_start, current_end))
        fetched = [
            (range_first, range_last, start, end, self._range(start, end))
            for range_first, range_last, start, end in ranges
        ]
        result = {}
        for range_first, range_last, start, end, body in fetched:
            offset = start
            for index in range(range_first, range_last + 1):
                size = int(self._track.sizes[index])
                result[index] = body[offset - start:offset - start + size]
                offset += size
        return result

    def _decode(self, stream: bytes, selected_positions: set[int], expected: int):
        with tempfile.TemporaryDirectory(prefix='video-db-mp4-') as folder:
            path = Path(folder) / 'samples.h264'
            path.write_bytes(stream)
            with tempfile.TemporaryFile() as stderr:
                process = subprocess.Popen([
                    'ffmpeg', '-v', 'error', '-max_alloc', '67108864', '-threads', '1',
                    '-protocol_whitelist', 'file,pipe', '-f', 'h264', '-i', str(path),
                    '-an', '-vf', 'extractplanes=y', '-vsync', '0',
                    '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1',
                ], stdout=subprocess.PIPE, stderr=stderr)
                frame_bytes = WIDTH * HEIGHT
                selected = []
                buffer = bytearray()
                output_count = 0
                selector = selectors.DefaultSelector()
                selector.register(process.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + DECODE_TIMEOUT
                try:
                    os.set_blocking(process.stdout.fileno(), False)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            process.kill()
                            raise MediaError('FFmpeg decode timed out')
                        events = selector.select(remaining)
                        if not events:
                            continue
                        try:
                            chunk = os.read(process.stdout.fileno(), 1024 * 1024)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            break
                        buffer.extend(chunk)
                        while len(buffer) >= frame_bytes:
                            frame = bytes(buffer[:frame_bytes])
                            del buffer[:frame_bytes]
                            if output_count in selected_positions:
                                selected.append(np.frombuffer(frame, dtype=np.uint8)
                                                .reshape(HEIGHT, WIDTH).copy())
                            output_count += 1
                    return_code = process.wait(timeout=1)
                except subprocess.TimeoutExpired as exc:
                    process.kill()
                    raise MediaError('FFmpeg decode timed out') from exc
                finally:
                    selector.close()
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                    process.stdout.close()
            if buffer or output_count != expected:
                raise MediaError('decoder dropped or added frames; unsupported GOP layout')
            if return_code != 0 or len(selected) != len(selected_positions):
                raise MediaError('MP4 H.264 decode failed')
            return selected

    def packet(self, slot: int) -> Packet:
        if type(slot) is not int or not 0 <= slot < self.slots:
            raise MediaError('Window outside media bounds')
        scale = self._track.timescale
        presentation = self._track.cts - self._track.media_time
        wanted = np.flatnonzero(
            (presentation >= slot * scale) & (presentation < (slot + 1) * scale))
        if not len(wanted):
            raise MediaError(f'Window {slot} contains no video frames')
        wanted_samples = set(wanted.tolist())
        end = int(wanted.max())
        preceding = np.flatnonzero(self._track.sync[:int(wanted.min()) + 1])
        if not len(preceding):
            raise MediaError('Window has no preceding keyframe')
        start = int(preceding[-1])
        if end - start + 1 > MAX_DECODE_SAMPLES:
            raise MediaError('window preroll exceeds budget')
        if int(self._track.sizes[start:end + 1].sum()) > MAX_WINDOW_BYTES:
            raise MediaError('window preroll exceeds budget')
        self.stats.segment_slots.append(slot)
        samples = self._sample_bytes(start, end)
        ordered = sorted(range(start, end + 1),
                         key=lambda index: (int(self._track.cts[index]), index))
        selected_positions = {position for position, index in enumerate(ordered)
                              if index in wanted_samples}
        if selected_positions != set(range(min(selected_positions), max(selected_positions) + 1)):
            raise MediaError('Window frames are not contiguous in presentation order')
        stream = bytearray()
        stream.extend(_annex_b(b'', self._track.sps, self._track.pps, self._track.length_size))
        for index in range(start, end + 1):
            stream.extend(_annex_b(samples[index], [], [], self._track.length_size))
        frames = self._decode(bytes(stream), selected_positions, end - start + 1)
        self.stats.frames_decoded += end - start + 1
        indices = np.linspace(0, len(frames) - 1, min(SAMPLES_PER_WINDOW, len(frames)),
                              dtype=int)
        try:
            return self.codec.decode([frames[index] for index in indices])
        except ValueError as exc:
            raise MediaError(f'Window {slot} is undecodable or corrupt') from exc
