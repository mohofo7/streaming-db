"""Windowed reads from segmented platform renditions: HLS (TS or fMP4) and static DASH.

A window is one second of presentation time. The reader fetches only the segments that
overlap it, steps back one segment at a time when they do not start on a keyframe (or an
open GOP drops leading frames), decodes locally and keeps the frames whose timestamps fall
inside the window.
"""

import itertools
import json
import math
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from urllib.parse import urljoin

import numpy as np

from .codec import HEIGHT
from .index import MAX_WINDOWS
from .media import (
    MAX_MANIFEST_BYTES,
    MAX_SEGMENT_BYTES,
    SAMPLES_PER_WINDOW,
    MediaError,
    UnsupportedRandomAccess,
    _BoundedSource,
    luma_filter,
)
from .mp4 import MAX_WINDOW_BYTES, _Cursor, _fullbox
from .packet import Packet

CODECS = ('h264', 'hevc', 'vp9', 'av1')
MAX_SEGMENTS = MAX_WINDOWS * 60
MAX_PREROLL_SEGMENTS = 3
MAX_WINDOW_FRAMES = 600
DECODE_TIMEOUT = 60
FFMPEG_LIMITS = ['-v', 'error', '-max_alloc', '67108864', '-protocol_whitelist', 'file,pipe']


@dataclass(frozen=True)
class Segment:
    url: str
    start: float
    duration: float
    byterange: tuple[int, int] | None = None  # inclusive


class SegmentedSource(_BoundedSource):
    """Shared windowed reader; subclasses fill `init` and `segments` from a manifest."""

    def __init__(self, manifest: str | Path, raw: bytes | None = None,
                 rendition: int | None = None, hosts: tuple[str, ...] = ()):
        super().__init__(manifest, hosts)
        self._raw = raw  # the manifest body, when the caller already fetched it
        # Height of the variant/representation to read from a master playlist or MPD.
        self.rendition = HEIGHT if rendition is None else rendition
        self.init: Segment | None = None
        self._init_bytes = None
        self.segments: list[Segment] = []
        self._cache: dict[int, bytes] = {}
        self._load()
        if not 1 <= len(self.segments) <= MAX_SEGMENTS:
            raise MediaError('Invalid segment count')
        end = 0.0
        for segment in self.segments:
            if (not math.isfinite(segment.start) or not math.isfinite(segment.duration)
                    or segment.duration <= 0 or abs(segment.start - end) > 0.01):
                raise UnsupportedRandomAccess('Segments must form one gapless timeline')
            end = segment.start + segment.duration
        self.slots = math.floor(end + 0.001)
        if not 1 <= self.slots <= MAX_WINDOWS:
            raise UnsupportedRandomAccess('Rendition duration is outside the supported profile')

    def _load(self):
        raise NotImplementedError

    def resolve(self, base: str, uri: str) -> str:
        if self.remote:
            return urljoin(base, uri)
        if not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', uri):
            raise MediaError('Unsafe or unexpected local resource name')
        return str(Path(base).parent / uri)

    def begin_read(self):
        super().begin_read()
        self._cache.clear()

    def _segment(self, index: int) -> bytes:
        # Neighbouring windows usually share a segment; keep this lookup's recent ones.
        if index not in self._cache:
            while self._cache and sum(map(len, self._cache.values())) > MAX_WINDOW_BYTES:
                del self._cache[next(iter(self._cache))]
            self._cache[index] = self._get(self.segments[index])
        return self._cache[index]

    def _get(self, segment: Segment) -> bytes:
        if segment.byterange is None:
            return self.fetch(segment.url, MAX_SEGMENT_BYTES)
        start, end = segment.byterange
        if end - start + 1 > MAX_SEGMENT_BYTES:
            raise MediaError('Resource exceeds byte budget')
        return self.fetch_range(segment.url, start, end)

    def packet(self, slot: int) -> Packet:
        if type(slot) is not int or not 0 <= slot < self.slots:
            raise MediaError('Window outside media bounds')
        covering = [i for i, s in enumerate(self.segments)
                    if s.start < slot + 1 and s.start + s.duration > slot]
        first, last = covering[0], covering[-1]
        if self.init is not None and self._init_bytes is None:
            self._init_bytes = self._get(self.init)
        self.stats.segment_slots.append(slot)
        for start in range(first, max(-1, first - MAX_PREROLL_SEGMENTS - 1), -1):
            parts = []
            for index in range(start, last + 1):
                parts.append(self._segment(index))
                if sum(map(len, parts)) > MAX_WINDOW_BYTES:
                    raise MediaError('window preroll exceeds budget')
            data = (self._init_bytes or b'') + b''.join(parts)
            offset = slot - self.segments[start].start
            frames = self._decode_window(data, offset)
            if frames is not None:
                indices = np.linspace(0, len(frames) - 1, min(SAMPLES_PER_WINDOW, len(frames)),
                                      dtype=int)
                try:
                    return self.codec.decode(frames[indices])
                except ValueError as exc:
                    raise MediaError(f'Window {slot} is undecodable or corrupt') from exc
        raise MediaError(f'Window {slot} has no decodable keyframe within the preroll budget')

    def _decode_window(self, data: bytes, offset: float):
        """Frames in [offset, offset+1) after the data's start, or None to step back."""
        # Never let FFmpeg probe the format: a playlist posing as a segment could open files.
        container = ['-f', 'mpegts' if data[:1] == b'\x47' else 'mov']
        with tempfile.TemporaryDirectory(prefix='video-db-seg-') as folder:
            path = Path(folder) / 'window'
            path.write_bytes(data)
            try:
                result = subprocess.run([
                    'ffprobe', *FFMPEG_LIMITS, *container, '-select_streams', 'v:0', '-show_entries',
                    ('stream=codec_name,width,height,avg_frame_rate,r_frame_rate,start_time'
                     ':packet=pts_time,flags'), '-of', 'json', str(path),
                ], capture_output=True, check=True, timeout=20)
                info = json.loads(result.stdout)
                stream = info['streams'][0]
                packets = info.get('packets', [])
                rate = Fraction(stream.get('avg_frame_rate', '0/0').replace('0/0', '0'))
                if not rate:
                    rate = Fraction(stream['r_frame_rate'])
                origin = float(stream['start_time'])
                pts = [float(p['pts_time']) for p in packets]
            except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError,
                    ZeroDivisionError) as exc:
                raise MediaError('Cannot probe window media') from exc
            if stream['codec_name'] not in CODECS:
                raise UnsupportedRandomAccess(f'Unsupported codec {stream["codec_name"]}')
            planes, (grid_width, grid_height) = luma_filter(self.codec, stream.get('width'),
                                                            stream.get('height'))
            if not 1 <= rate <= 60 or not packets:
                raise MediaError('Invalid window frame rate or no video packets')
            if len(packets) > MAX_WINDOW_FRAMES:
                raise MediaError('window preroll exceeds budget')
            if 'K' not in packets[0].get('flags', ''):
                return None
            # Half a frame of slack absorbs manifest duration rounding.
            low = origin + offset - 0.5 / float(rate)
            high = low + 1
            expected = sum(low <= value < high for value in pts)
            if not expected:
                raise MediaError('Window contains no video frames')
            try:
                result = subprocess.run([
                    'ffmpeg', *FFMPEG_LIMITS, '-threads', '1', '-copyts', *container, '-i', str(path),
                    '-an', '-vf', f"select='gte(t,{low:.6f})*lt(t,{high:.6f})',{planes}",
                    '-fps_mode', 'passthrough', '-frames:v', str(expected), '-threads', '1',
                    '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1',
                ], capture_output=True, check=True, timeout=DECODE_TIMEOUT)
            except (subprocess.SubprocessError, OSError) as exc:
                raise MediaError('Window decode failed') from exc
            self.stats.frames_decoded += len(packets)
            frames = np.frombuffer(result.stdout, dtype=np.uint8)
            if len(frames) % (grid_width * grid_height):
                raise MediaError('Decoder returned a partial frame')
            frames = frames.reshape(-1, grid_height, grid_width)
            # Fewer frames means an open GOP dropped leading pictures: decode from earlier.
            return frames if len(frames) == expected else None


def _height(resolution: str) -> int | None:
    match = re.fullmatch(r'\d+x(\d+)', resolution)
    return int(match.group(1)) if match else None


def _attributes(text: str) -> dict[str, str]:
    return {key: value.strip('"') for key, value in
            re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', text)}


def _byterange(text: str, previous_end: int | None) -> tuple[int, int]:
    match = re.fullmatch(r'(\d+)(?:@(\d+))?', text)
    if match is None:
        raise MediaError('Invalid HLS byte range')
    length = int(match.group(1))
    if match.group(2) is not None:
        start = int(match.group(2))
    elif previous_end is not None:
        start = previous_end + 1
    else:
        raise MediaError('HLS byte range without offset has no predecessor')
    if not length:
        raise MediaError('Invalid HLS byte range')
    return start, start + length - 1


class HLSPlaylistSource(SegmentedSource):
    """HLS VOD with any segment durations, TS or fMP4 (`EXT-X-MAP`), byte ranges, and an
    explicit choice of the 720p (or `rendition`-high) variant from a master playlist."""

    def _lines(self, location: str) -> list[str]:
        raw = self._raw if location == self.manifest and self._raw is not None else None
        try:
            raw = (raw or self.fetch(location, MAX_MANIFEST_BYTES)).decode('utf-8')
        except UnicodeError as exc:
            raise MediaError('Manifest must be UTF-8') from exc
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if not lines or lines[0] != '#EXTM3U':
            raise MediaError('Not an HLS playlist')
        return lines

    def _load(self):
        location, lines = self.manifest, self._lines(self.manifest)
        if any(line.startswith('#EXT-X-STREAM-INF:') for line in lines):
            location = self._choose_variant(location, lines)
            lines = self._lines(location)
            if any(line.startswith('#EXT-X-STREAM-INF:') for line in lines):
                raise MediaError('Nested master playlists are not supported')
        if '#EXT-X-ENDLIST' not in lines:
            raise UnsupportedRandomAccess('A complete HLS VOD media playlist is required')
        duration, byterange, previous_end, clock = None, None, {}, 0.0
        for line in lines[1:]:
            if line.startswith('#EXTINF:'):
                try:
                    duration = float(line[8:].split(',')[0])
                except ValueError as exc:
                    raise MediaError('Invalid segment duration') from exc
            elif line.startswith('#EXT-X-BYTERANGE:'):
                byterange = line[17:]
            elif line.startswith('#EXT-X-MAP:'):
                if self.init is not None or self.segments:
                    raise UnsupportedRandomAccess('Only one leading EXT-X-MAP is supported')
                attrs = _attributes(line[11:])
                if 'URI' not in attrs:
                    raise MediaError('EXT-X-MAP without URI')
                url = self.resolve(location, attrs['URI'])
                span = _byterange(attrs['BYTERANGE'], None) if 'BYTERANGE' in attrs else None
                self.init = Segment(url, 0.0, 0.0, span)
            elif line.startswith('#EXT-X-KEY:') and 'METHOD=NONE' not in line:
                raise UnsupportedRandomAccess('Encrypted HLS is not supported')
            elif line.startswith(('#EXT-X-DISCONTINUITY', '#EXT-X-GAP')):
                raise UnsupportedRandomAccess('Discontinuous HLS is not supported')
            elif not line.startswith('#'):
                if duration is None:
                    raise MediaError('Segment URI without EXTINF')
                url = self.resolve(location, line)
                span = None
                if byterange is not None:
                    span = _byterange(byterange, previous_end.get(url))
                    previous_end[url] = span[1]
                self.segments.append(Segment(url, clock, duration, span))
                if len(self.segments) > MAX_SEGMENTS:
                    raise MediaError('Invalid segment count')
                clock += duration
                duration, byterange = None, None

    def _choose_variant(self, location: str, lines: list[str]) -> str:
        variants = []
        for line, uri in itertools.pairwise(lines):
            if line.startswith('#EXT-X-STREAM-INF:') and not uri.startswith('#'):
                attrs = _attributes(line[18:])
                if _height(attrs.get('RESOLUTION', '')) == self.rendition:
                    variants.append((int(attrs.get('BANDWIDTH', 0)), uri))
        if not variants:
            raise UnsupportedRandomAccess(f'Master playlist has no {self.rendition}p rendition')
        return self.resolve(location, max(variants)[1])


def _iso_duration(text: str | None) -> float | None:
    if text is None:
        return None
    match = re.fullmatch(r'P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?', text)
    if match is None:
        raise MediaError('Invalid MPD duration')
    days, hours, minutes, seconds = (float(v or 0) for v in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _strip_namespaces(root):
    for node in root.iter():
        node.tag = node.tag.rsplit('}', 1)[-1]
    return root


def _template(text: str, representation: str, bandwidth: str, number=None, time=None):
    def replace(match):
        name, width = match.group(1), match.group(2)
        if not name:
            return '$'
        value = {'RepresentationID': representation, 'Bandwidth': bandwidth,
                 'Number': number, 'Time': time}.get(name)
        if value is None:
            raise UnsupportedRandomAccess(f'Unsupported DASH template identifier {name}')
        return f'%0{width}d' % int(value) if width else str(value)
    return re.sub(r'\$(\w*)(?:%0(\d+)d)?\$', replace, text)


def _range_attr(text: str) -> tuple[int, int]:
    match = re.fullmatch(r'(\d+)-(\d+)', text or '')
    if match is None or int(match.group(2)) < int(match.group(1)):
        raise MediaError('Invalid DASH byte range')
    return int(match.group(1)), int(match.group(2))


class DASHSource(SegmentedSource):
    """Static single-period DASH: one 720p (or `rendition`-high) video Representation
    addressed by SegmentTemplate (timeline or fixed duration), SegmentList, or SegmentBase
    with `sidx`."""

    def _load(self):
        raw = self._raw or self.fetch(self.manifest, MAX_MANIFEST_BYTES)
        if b'<!DOCTYPE' in raw or b'<!ENTITY' in raw:
            raise MediaError('MPD must not declare a DTD or entities')
        try:
            mpd = _strip_namespaces(ET.fromstring(raw))
        except ET.ParseError as exc:
            raise MediaError('Invalid MPD XML') from exc
        if mpd.tag != 'MPD' or mpd.get('type', 'static') != 'static':
            raise UnsupportedRandomAccess('Only static (VOD) MPDs are supported')
        periods = mpd.findall('Period')
        if len(periods) != 1:
            raise UnsupportedRandomAccess('Exactly one DASH Period is supported')
        period = periods[0]
        total = (_iso_duration(period.get('duration'))
                 or _iso_duration(mpd.get('mediaPresentationDuration')))
        base = self.manifest
        for node in (mpd, period):
            base = self._base(base, node)
        choices = []
        for adaptation in period.findall('AdaptationSet'):
            for representation in adaptation.findall('Representation'):
                kind = (adaptation.get('contentType') or representation.get('mimeType')
                        or adaptation.get('mimeType') or '')
                size = (representation.get('width', adaptation.get('width')),
                        representation.get('height', adaptation.get('height')))
                if kind.startswith('video') and size[1] == str(self.rendition):
                    choices.append((int(representation.get('bandwidth', 0)),
                                    adaptation, representation))
        if not choices:
            raise UnsupportedRandomAccess(f'MPD has no {self.rendition}p video representation')
        _, adaptation, representation = max(choices, key=lambda choice: choice[0])
        base = self._base(self._base(base, adaptation), representation)
        ident, bandwidth = representation.get('id', ''), representation.get('bandwidth', '0')

        def find(tag):
            for node in (representation, adaptation, period):
                if node.find(tag) is not None:
                    return node.find(tag)
            return None

        template, listing, single = find('SegmentTemplate'), find('SegmentList'), find('SegmentBase')
        if template is not None:
            self._from_template(template, base, ident, bandwidth, total)
        elif listing is not None:
            self._from_list(listing, base, total)
        elif single is not None:
            self._from_sidx(single, base)
        else:
            raise UnsupportedRandomAccess('MPD representation has no segment addressing')

    def _base(self, base, node):
        child = node.find('BaseURL')
        return self.resolve(base, child.text.strip()) if child is not None and child.text else base

    def _from_template(self, template, base, ident, bandwidth, total):
        scale = int(template.get('timescale', 1))
        offset = int(template.get('presentationTimeOffset', 0))
        number = int(template.get('startNumber', 1))
        media = template.get('media')
        if not scale or media is None:
            raise MediaError('Invalid SegmentTemplate')
        if template.get('initialization'):
            self.init = Segment(self.resolve(base, _template(
                template.get('initialization'), ident, bandwidth)), 0.0, 0.0)
        timeline = template.find('SegmentTimeline')
        spans = []
        if timeline is not None:
            clock = None
            for entry in timeline.findall('S'):
                clock = int(entry.get('t', clock if clock is not None else offset))
                length, repeat = int(entry.get('d', 0)), int(entry.get('r', 0))
                if length <= 0:
                    raise MediaError('Invalid SegmentTimeline entry')
                if repeat < 0:
                    if total is None:
                        raise MediaError('Open-ended SegmentTimeline needs a duration')
                    repeat = math.ceil((total * scale + offset - clock) / length) - 1
                if len(spans) + repeat + 1 > MAX_SEGMENTS:
                    raise MediaError('Invalid segment count')
                for _ in range(repeat + 1):
                    spans.append((clock, length))
                    clock += length
        else:
            length = int(template.get('duration', 0))
            if length <= 0 or total is None:
                raise MediaError('SegmentTemplate needs a timeline or duration')
            count = math.ceil(total * scale / length - 1e-9)
            if count > MAX_SEGMENTS:
                raise MediaError('Invalid segment count')
            spans = [(offset + i * length, length) for i in range(count)]
        for i, (clock, length) in enumerate(spans):
            url = self.resolve(base, _template(media, ident, bandwidth, number + i, clock))
            start = (clock - offset) / scale
            duration = length / scale
            if total is not None and i == len(spans) - 1:
                duration = min(duration, total - start)
            self.segments.append(Segment(url, start, duration))

    def _from_list(self, listing, base, total):
        scale = int(listing.get('timescale', 1))
        length = int(listing.get('duration', 0))
        if not scale or length <= 0:
            raise UnsupportedRandomAccess('SegmentList needs a fixed duration')
        init = listing.find('Initialization')
        if init is not None:
            url = self.resolve(base, init.get('sourceURL')) if init.get('sourceURL') else base
            span = _range_attr(init.get('range')) if init.get('range') else None
            self.init = Segment(url, 0.0, 0.0, span)
        entries = listing.findall('SegmentURL')
        if len(entries) > MAX_SEGMENTS:
            raise MediaError('Invalid segment count')
        for i, entry in enumerate(entries):
            url = self.resolve(base, entry.get('media')) if entry.get('media') else base
            span = _range_attr(entry.get('mediaRange')) if entry.get('mediaRange') else None
            start, duration = i * length / scale, length / scale
            if total is not None and i == len(entries) - 1:
                duration = total - start
            self.segments.append(Segment(url, start, duration, span))

    def _from_sidx(self, single, base):
        index_start, index_end = _range_attr(single.get('indexRange'))
        init = single.find('Initialization')
        span = _range_attr(init.get('range')) if init is not None else (0, index_start - 1)
        self.init = Segment(base, 0.0, 0.0, span)
        raw = self._get(Segment(base, 0.0, 0.0, (index_start, index_end)))
        cursor = _Cursor(raw)
        kind, body = cursor.box()
        if kind != 'sidx':
            raise MediaError('DASH indexRange does not hold a sidx box')
        version, _, box = _fullbox(body)
        box.u32()
        scale = box.u32()
        earliest, first = (box.u32(), box.u32()) if version == 0 else (box.u64(), box.u64())
        box.u16()
        count = box.u16()
        offset = int(single.get('presentationTimeOffset', 0))
        if not scale or count > MAX_SEGMENTS:
            raise MediaError('Invalid sidx')
        position, clock = index_start + cursor.pos + first, earliest
        for _ in range(count):
            reference, length = box.u32(), box.u32()
            box.u32()
            if reference >> 31:
                raise UnsupportedRandomAccess('Hierarchical sidx is not supported')
            size = reference & 0x7FFFFFFF
            self.segments.append(Segment(base, (clock - offset) / scale, length / scale,
                                         (position, position + size - 1)))
            position += size
            clock += length
