import functools
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from fractions import Fraction
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import numpy as np
from scipy.ndimage import gaussian_filter

from .codec import HEIGHT, PROFILES, WIDTH, DCTCodec
from .index import MAX_WINDOWS
from .origin import CODEC as ORIGIN_CODEC
from .origin import origin_codeword
from .packet import CODEWORD_SIZE, IntegrityError, Packet, encode_packet
from .signature import SPAN, SignedOrigin

MAX_SEGMENT_BYTES = 8 * 1024 * 1024
MAX_MANIFEST_BYTES = 128 * 1024
# One second at the cap plus a full buffer is 7.5 MB, under MAX_SEGMENT_BYTES with overhead.
SEGMENT_CAP = ('-maxrate', '30M', '-bufsize', '30M')
# PeerTube caps 720p at 101 kbit/s per frame per second; rehearse 25% below that for margin.
REHEARSAL_KBPS_PER_FPS = 76
# A starved second gets a harder mark and a softer picture (luma blur sigma, per retry): the
# blur frees the bits. Harder marks alone need more bits and starve the next second instead.
ROBUST_STRENGTH = 48.0
ROBUST_BLURS = (1.0, 2.0, 4.0, 8.0)

_CONTENT_RANGE = re.compile(r'bytes (\d+)-(\d+)/(\d+)\Z')


class MediaError(IntegrityError):
    """A bounded media operation failed."""


class UnsupportedRandomAccess(MediaError):
    """Transport/layout is outside the seekable v1 profile."""


@dataclass
class ReadStats:
    bytes_received: int = 0
    frames_decoded: int = 0
    requests: list[str] = field(default_factory=list)
    segment_slots: list[int] = field(default_factory=list)
    elapsed_seconds: float = 0.0


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MediaError('Redirects are not supported by the bounded transport')


def luma_filter(codec, width: int, height: int) -> tuple[str, tuple[int, int]]:
    """FFmpeg -vf chain giving luma on the codec's grid from a decoded rendition, and the
    grid size. `codec` is a DCTCodec, or a ProfiledSource's stand-in while detecting."""
    planes = codec.planes(width, height)
    if planes is None:
        raise UnsupportedRandomAccess(f'No codec profile here reads a {width}x{height} rendition')
    return planes


def _host_allowed(host: str | None, hosts: tuple[str, ...]) -> bool:
    return bool(host) and any(host == h or (h.startswith('.') and host.endswith(h))
                              for h in hosts)


class _BoundedSource:
    def __init__(self, manifest: str | Path, hosts: tuple[str, ...] = ()):
        """``hosts``: extra HTTPS hosts (exact, or ``.suffix``) a platform serves playlists and
        segments from, e.g. a CDN; default ports only. Everything else must share the
        manifest's origin."""
        self.manifest = str(manifest)
        self.hosts = tuple(hosts)
        parsed = urlsplit(self.manifest)
        self.remote = parsed.scheme in ('http', 'https')
        # A one-letter scheme is a Windows drive (C:\...), not a URL.
        if len(parsed.scheme) > 1 and not self.remote:
            raise UnsupportedRandomAccess('Only local paths or HTTP(S) HLS VOD are supported')
        if self.remote and (not parsed.hostname or parsed.username or parsed.password):
            raise MediaError('Invalid manifest URL')
        if not self.remote:
            self.manifest = str(Path(self.manifest).resolve())
        self.stats = ReadStats()
        self._request_base, self._allowance = 0, 64
        self._ranged = {}
        self.codec = DCTCodec()

    def begin_read(self):
        self._request_base = len(self.stats.requests)
        self._allowance = 64

    def allow_windows(self, count: int):
        """Grow this lookup's request budget for a record stored in `count` windows."""
        self._allowance += 2 * count

    def _check_origin(self, location: str):
        original, target = urlsplit(self.manifest), urlsplit(location)
        if (original.scheme, original.netloc) == (target.scheme, target.netloc):
            return
        if (target.scheme == 'https' and target.netloc == target.hostname
                and _host_allowed(target.hostname, self.hosts)):
            return
        raise MediaError('Cross-origin playlist resources are not supported')

    def fetch(self, location: str, limit: int) -> bytes:
        if len(self.stats.requests) - self._request_base >= self._allowance:
            raise MediaError('Per-lookup request budget exceeded')
        self.stats.requests.append(urlsplit(location).path if self.remote else Path(location).name)
        try:
            if self.remote:
                self._check_origin(location)
                opener = build_opener(_NoRedirect())
                with opener.open(location, timeout=10) as response:
                    if response.status != 200:
                        raise MediaError('Expected a complete, bounded HTTP response')
                    raw = response.read(limit + 1)
            else:
                path = Path(location)
                if path.resolve().parent != Path(self.manifest).parent:
                    raise MediaError('Resource escapes manifest directory')
                with path.open('rb') as source:
                    raw = source.read(limit + 1)
        except (OSError, URLError) as exc:
            raise MediaError('Cannot fetch requested resource') from exc
        self.stats.bytes_received += len(raw)
        if len(raw) > limit:
            raise MediaError('Resource exceeds byte budget')
        return raw

    def fetch_range(self, location: str, start: int, end: int) -> bytes:
        """One validated HTTP 206 range, bound to a single unchanged resource."""
        total_size, known_identity = self._ranged.get(location, (None, None))
        if start < 0 or end < start:
            raise MediaError('Invalid byte range')
        if total_size is not None and start > total_size - 1:
            raise MediaError('Range starts beyond resource')
        if total_size is not None and end > total_size - 1:
            raise MediaError('Range ends beyond resource')
        if len(self.stats.requests) - self._request_base >= self._allowance:
            raise MediaError('Per-lookup request budget exceeded')
        if not self.remote:
            return self._local_range(location, start, end)
        self._check_origin(location)
        path = urlsplit(location).path or '/'
        self.stats.requests.append(f'{path} bytes={start}-{end}')
        request = Request(location, headers={
            'Range': f'bytes={start}-{end}',
            'Accept-Encoding': 'identity',
        })
        if known_identity is not None:
            etag, _ = known_identity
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
            if total_size is not None and total != total_size:
                raise MediaError('Resource changed during read')
            identity = (response.headers.get('ETag'), response.headers.get('Last-Modified'))
            if known_identity is None:
                if identity == (None, None):
                    raise UnsupportedRandomAccess(
                        'No validator to bind range responses to one resource')
                self._ranged[location] = (total, identity)
            elif identity != known_identity:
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


    def _local_range(self, location: str, start: int, end: int) -> bytes:
        self.stats.requests.append(f'{Path(location).name} bytes={start}-{end}')
        path = Path(location)
        if path.resolve().parent != Path(self.manifest).parent:
            raise MediaError('Resource escapes manifest directory')
        try:
            with path.open('rb') as source:
                source.seek(start)
                raw = source.read(end - start + 1)
        except OSError as exc:
            raise MediaError('Cannot fetch requested resource') from exc
        self.stats.bytes_received += len(raw)
        if len(raw) != end - start + 1:
            raise MediaError('Range ends beyond resource')
        return raw

    def sibling(self, name: str) -> str:
        return (urljoin(self.manifest, name) if self.remote
                else str(Path(self.manifest).parent / name))


def probe(path: Path, cover: bool = True) -> dict:
    try:
        result = subprocess.run([
            'ffprobe', '-v', 'error', '-max_alloc', '67108864', '-protocol_whitelist', 'file,pipe',
            '-select_streams', 'v:0', '-show_entries',
            'stream=width,height,avg_frame_rate,duration,start_time:format=duration',
            '-of', 'json', str(path),
        ], capture_output=True, check=True, timeout=20)
        obj = json.loads(result.stdout)
        stream = obj['streams'][0]
        if cover and (stream['width'], stream['height']) != (WIDTH, HEIGHT):
            raise UnsupportedRandomAccess('Covers must be 1280x720 video, without resizing')
        return obj
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError) as exc:
        raise MediaError('Cannot probe compatible local video') from exc


class HLSSource(_BoundedSource):
    """Constrained one-second MPEG-TS HLS VOD; media bytes never contain a DB sidecar."""

    def __init__(self, manifest: str | Path, raw: bytes | None = None):
        super().__init__(manifest)
        if raw is None:
            raw = self.fetch(self.manifest, MAX_MANIFEST_BYTES)
        self.segments = self._parse(raw)
        self.slots = len(self.segments)

    def _parse(self, raw: bytes) -> list[str]:
        try:
            lines = [line.strip() for line in raw.decode('utf-8').splitlines() if line.strip()]
        except UnicodeError as exc:
            raise MediaError('Manifest must be UTF-8') from exc
        if not lines or lines[0] != '#EXTM3U' or lines[-1] != '#EXT-X-ENDLIST':
            raise UnsupportedRandomAccess('A complete HLS VOD media playlist is required')
        segments, pending = [], False
        allowed = ('#EXT-X-VERSION:', '#EXT-X-TARGETDURATION:', '#EXT-X-PLAYLIST-TYPE:VOD',
                   '#EXT-X-INDEPENDENT-SEGMENTS', '#EXT-X-MEDIA-SEQUENCE:0')
        for line in lines[1:-1]:
            if line.startswith('#EXTINF:'):
                if pending:
                    raise MediaError('Missing segment URI')
                try:
                    duration = float(line.split(':', 1)[1].split(',')[0])
                except ValueError as exc:
                    raise MediaError('Invalid segment duration') from exc
                if not math.isfinite(duration) or abs(duration - 1.0) > 0.001:
                    raise UnsupportedRandomAccess('v1 requires one-second windows')
                pending = True
            elif line.startswith('#'):
                if not line.startswith(allowed):
                    raise UnsupportedRandomAccess('Unsupported HLS feature')
            else:
                if not pending or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*\.ts', line):
                    raise MediaError('Unsafe or unexpected segment URI')
                segments.append(self.sibling(line))
                pending = False
        if (pending or not 1 <= len(segments) <= MAX_WINDOWS
                or len(set(segments)) != len(segments)):
            raise MediaError('Invalid segment count or duplicate URI')
        return segments

    def packet(self, slot: int) -> Packet:
        if type(slot) is not int or not 0 <= slot < self.slots:
            raise MediaError('Window outside media bounds')
        raw = self.fetch(self.segments[slot], MAX_SEGMENT_BYTES)
        self.stats.segment_slots.append(slot)
        with tempfile.TemporaryDirectory(prefix='video-db-read-') as folder:
            path = Path(folder) / 'window.ts'
            path.write_bytes(raw)
            metadata = probe(path, cover=False)
            stream = metadata['streams'][0]
            planes, (grid_width, grid_height) = luma_filter(self.codec, stream['width'],
                                                            stream['height'])
            try:
                frame_rate = Fraction(stream['avg_frame_rate'])
                if not 1 <= frame_rate <= 60:
                    raise ValueError('Frame rate outside profile')
            except (ValueError, KeyError, ZeroDivisionError) as exc:
                raise MediaError('Invalid window frame rate') from exc
            try:
                result = subprocess.run([
                    'ffmpeg', '-v', 'error', '-max_alloc', '67108864', '-threads', '1',
                    '-protocol_whitelist', 'file,pipe', '-i', str(path), '-an',
                    '-vf', planes, '-t', '1', '-fps_mode', 'passthrough',
                    '-frames:v', '60', '-threads', '1',
                    '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1',
                ], capture_output=True, check=True, timeout=20)
                frames = np.frombuffer(result.stdout, dtype=np.uint8).reshape(
                    -1, grid_height, grid_width)
                self.stats.frames_decoded += len(frames)
                if not len(frames):
                    raise MediaError('Window contains no video frames')
                return self.codec.decode(frames)
            except (subprocess.SubprocessError, OSError, ValueError) as exc:
                raise MediaError(f'Window {slot} is undecodable or corrupt') from exc


def cover_profile(path: Path) -> tuple[int, int]:
    obj = probe(path)
    try:
        fps = Fraction(obj['streams'][0]['avg_frame_rate'])
        duration = float(obj['streams'][0]['duration'])
        if fps.denominator != 1 or not 1 <= fps <= 60 or not math.isfinite(duration):
            raise ValueError('Unsupported timing')
        slots = math.floor(duration)
        if not 1 <= slots <= MAX_WINDOWS:
            raise ValueError('Unsupported duration')
        return int(fps), slots
    except (ValueError, KeyError, ZeroDivisionError, OverflowError) as exc:
        raise MediaError('Cover must declare video duration, integer CFR 1..60 and '
                         '1..600 whole video seconds') from exc


def locate(slot: int, lanes: int, windows: int) -> tuple[int, int]:
    """Index slot to (window, lane). Slots fill a window's lanes in order, except that
    slots 1 and `lanes` swap so the second bootstrap copy lives in window 1."""
    if lanes > 1 and windows > 1 and slot in (1, lanes):
        slot = lanes + 1 - slot
    return divmod(slot, lanes)


class _LaneDecoder:
    """Stands in for a source's codec: returns every lane, detecting the profile if unset."""

    def __init__(self, owner):
        self.owner = owner

    def decode(self, frames):
        frames = list(frames)
        if self.owner.profile is not None:
            return _codec(self.owner.profile).decode_lanes(frames)
        failure = None  # frames are native 720p or a scale-2 grid; see planes()
        shape = frames[0].shape if frames else None
        # Every profile gets its cheap attempt before any gets the thorough one.
        for thorough, name in itertools.product((False, True), DETECT_ORDER):
            if frames and shape not in (_codec(name).base[::-1], (HEIGHT, WIDTH)):
                continue  # a scaled grid only a scale-2 profile reads
            if thorough and PROFILES[name].sync:
                continue  # locating the pilot again takes seconds; uncropped, dct-v1 reads it
            lanes = _codec(name).decode_lanes(frames, thorough)
            if any(isinstance(item, Packet) for item in lanes):
                self.owner.profile = name
                return lanes
            failure = failure or lanes[0]
        raise failure

    def planes(self, width: int, height: int):
        if self.owner.profile is not None:
            return _codec(self.owner.profile).planes(width, height)
        names = [name for name in DETECT_ORDER if PROFILES[name].accepts(width, height)]
        if not names:
            return None
        if (width, height) == (WIDTH, HEIGHT):
            # One native decode serves every profile; scale-2 codecs average it down.
            return 'extractplanes=y', (WIDTH, HEIGHT)
        return _codec(names[0]).planes(width, height)

DETECT_ORDER = ('dct-v1', 'dct-v2', 'dct-sync-v1', 'dct-rend-v1')


@functools.cache
def _codec(profile: str) -> DCTCodec:
    return DCTCodec(profile)


class ProfiledSource:
    """Wraps a window source; index slots map to (window, lane) of the codec profile.

    The profile comes from the sidecar (`set_profile`) or, failing that, from the first
    window that decodes under some known profile.
    """

    def __init__(self, inner, profile: str | None = None):
        self.inner = inner
        self.profile = profile
        self._windows = {}  # this lookup's decoded windows: lanes, or the decode failure
        inner.codec = _LaneDecoder(self)

    def __getattr__(self, name):
        return getattr(self.inner, name)

    @property
    def stats(self):
        return self.inner.stats

    @stats.setter
    def stats(self, value):
        self.inner.stats = value

    def set_profile(self, profile: str | None):
        if profile is not None and profile not in PROFILES:
            raise MediaError(f'Unknown codec profile {profile}')
        if profile != self.profile:
            self.profile = profile
            self._windows.clear()

    def begin_read(self):
        self._windows.clear()
        self.inner.begin_read()

    def next_record(self):
        """A fresh request budget that keeps decoded windows, for scans over many records."""
        self.inner.begin_read()

    def _decoded(self, window: int):
        if window not in self._windows:
            try:
                self._windows[window] = self.inner.packet(window)
            except IntegrityError as exc:
                self._windows[window] = exc
        return self._windows[window]

    def _detect(self):
        for window in range(min(2, self.inner.slots)):
            if not isinstance(self._decoded(window), IntegrityError):
                return
        raise self._windows[0]

    @property
    def lanes(self):
        if self.profile is None:
            self._detect()
        return PROFILES[self.profile].lanes

    @property
    def slots(self):
        return self.inner.slots * self.lanes

    def packet(self, slot: int) -> Packet:
        if type(slot) is not int or not 0 <= slot < self.slots:
            raise MediaError('Slot outside media bounds')
        window, lane = locate(slot, self.lanes, self.inner.slots)
        lanes = self._decoded(window)
        item = lanes if isinstance(lanes, IntegrityError) else lanes[lane]
        if isinstance(item, IntegrityError):
            raise item
        return item


def encode_media(cover: Path, folder: Path, packets: dict[int, Packet], fps: int,
                 slots: int, crf: int = 18, profile: str = 'dct-v1',
                 part: range | None = None, blurs: dict[int, float] | None = None,
                 rate_cap: tuple[str, ...] = (), origin: str | SignedOrigin | None = None):
    """Encode `slots` one-second windows; `packets` is keyed by index slot.

    `part` encodes only that run of windows, without audio, from the same cover frames a
    full encode uses. Its timestamps start at zero; see `splice_media`.
    `blurs` softens some windows by that sigma and marks them with ROBUST_STRENGTH.
    `origin` is a short text marked into every frame; see origin.py and signature.py.
    """
    signed = isinstance(origin, SignedOrigin)
    origin_mark = None if origin is None or signed else origin_codeword(origin)
    video = os.urandom(8)
    requested = part
    seek, audio = [], ['-i', str(cover), '-map', '0:v:0', '-map', '1:a?']
    if part is not None:  # decode from a second earlier, on the cover's own clock
        seek = ['-ss', str(max(0, part.start - 1)), '-copyts', '-start_at_zero']
        audio = ['-map', '0:v:0']
    else:
        part = range(slots)
    # A fixed start keeps one frame grid for full and partial encodes, also when the cover's
    # video starts after its audio: the first frame then fills the gap.
    rate = f'fps={fps}:start_time={part.start}'
    codec = DCTCodec(profile)
    lanes = codec.lanes
    filler = bytes(CODEWORD_SIZE)  # all-zero RS codeword: decodes, then fails the header check
    codewords = {}
    for index, p in packets.items():
        window, lane = locate(index, lanes, slots)
        codewords.setdefault(window, [filler] * lanes)[lane] = encode_packet(
            p.kind, p.snapshot, p.payload)
    frame_size = WIDTH * HEIGHT * 3 // 2
    with tempfile.TemporaryFile() as decode_log, tempfile.TemporaryFile() as encode_log:
        decoder = subprocess.Popen([
            'ffmpeg', '-v', 'error', '-threads', '1', '-protocol_whitelist', 'file,pipe',
            *seek, '-i', str(cover), '-an', '-vf', rate, '-frames:v', str(fps * len(part)),
            '-f', 'rawvideo', '-pix_fmt', 'yuv420p', '-threads', '1', 'pipe:1',
        ], stdout=subprocess.PIPE, stderr=decode_log)
        encoder = None
        try:
            encoder = subprocess.Popen([
                'ffmpeg', '-y', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'yuv420p',
                '-s', f'{WIDTH}x{HEIGHT}', '-r', str(fps), '-i', 'pipe:0',
                '-protocol_whitelist', 'file,pipe', *audio, '-t', str(len(part)),
                '-c:v', 'libx264', '-preset', 'fast', '-crf', str(crf), *rate_cap, '-threads', '2',
                '-g', str(fps), '-keyint_min', str(fps), '-sc_threshold', '0',
                '-c:a', 'aac', '-b:a', '128k', '-f', 'hls', '-hls_time', '1',
                '-hls_playlist_type', 'vod', '-start_number', str(part.start),
                '-hls_flags', 'independent_segments',
                '-hls_segment_filename', str(folder / 'seg-%06d.ts'), str(folder / 'video.m3u8'),
            ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=encode_log)
            # A signature covers whole spans, so the frames of a span are read before marking.
            span = SPAN if signed else 1
            for start in range(part.start, part.stop, span):
                frames = []
                for slot in range(start, min(start + span, part.stop)):
                    blur = (blurs or {}).get(slot)
                    for _ in range(fps):
                        raw = decoder.stdout.read(frame_size)
                        if len(raw) != frame_size:
                            raise MediaError('Cover ended before its declared duration')
                        raw = _soften(raw, blur) if blur else raw
                        frames.append((slot, raw, np.frombuffer(
                            raw, dtype=np.uint8, count=WIDTH * HEIGHT).reshape(HEIGHT, WIDTH)))
                if signed:  # a last lone second stays unsigned
                    origin_mark = origin.codeword(video, start // span, slots // span, [
                        luma for _, _, luma in frames]) if len(frames) == span * fps else None
                for slot, raw, luma in frames:
                    if origin_mark:  # before the records, so that they keep their full margin
                        luma = ORIGIN_CODEC.embed(luma, origin_mark)
                    if slot in codewords:
                        window = codewords[slot]
                        strength = ROBUST_STRENGTH if (blurs or {}).get(slot) else None
                        luma = codec.embed(luma, window[0] if lanes == 1 else window, strength)
                    encoder.stdin.write(luma.tobytes() + raw[WIDTH * HEIGHT:])
            encoder.stdin.close()
            if encoder.wait(timeout=60) != 0 or decoder.wait(timeout=30) != 0:
                raise MediaError('FFmpeg encoding failed')
        except (OSError, subprocess.SubprocessError) as exc:
            raise MediaError('FFmpeg encoding failed') from exc
        finally:
            if decoder.poll() is None:
                decoder.kill()
            decoder.wait()
            decoder.stdout.close()
            if encoder is not None:
                if encoder.poll() is None:
                    encoder.kill()
                encoder.wait()
                if not encoder.stdin.closed:
                    encoder.stdin.close()
    if not rate_cap and any(p.stat().st_size > MAX_SEGMENT_BYTES for p in folder.glob('*.ts')):
        # Readers refuse such a segment, so a very detailed 60 fps cover needs the cap.
        encode_media(cover, folder, packets, fps, slots, crf, profile, requested, blurs,
                     SEGMENT_CAP, origin)


def _soften(raw: bytes, sigma: float) -> bytes:
    """Blur one yuv420p frame, chroma as hard as luma at its half resolution or harder."""
    frame = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)
    luma, chroma = np.split(frame, [WIDTH * HEIGHT])
    planes = (gaussian_filter(luma.reshape(HEIGHT, WIDTH), sigma),
              gaussian_filter(chroma.reshape(2, HEIGHT // 2, WIDTH // 2),
                              (0, max(2.0, sigma), max(2.0, sigma))))
    return b''.join(np.rint(plane).astype(np.uint8).tobytes() for plane in planes)


def starved_windows(manifest: Path, packets: dict[int, Packet], fps: int, slots: int,
                    profile: str) -> list[int]:
    """Windows that lose data when a platform re-encodes `manifest` under a tight bitrate cap,
    rehearsed locally with x264 set up like PeerTube's 720p rendition."""
    codec = DCTCodec(profile)
    expected = {}
    for index, packet in packets.items():
        window, lane = locate(index, codec.lanes, slots)
        expected.setdefault(window, {})[lane] = packet
    planes, (width, height) = luma_filter(codec, WIDTH, HEIGHT)
    rate = REHEARSAL_KBPS_PER_FPS * fps
    lost = []
    with tempfile.TemporaryDirectory(prefix='video-db-rehearse-') as folder:
        video = Path(folder) / 'rehearsal.mp4'
        try:
            # One thread: x264's rate control is not repeatable with more.
            subprocess.run([
                'ffmpeg', '-v', 'error', '-i', str(manifest), '-an', '-c:v', 'libx264',
                '-preset', 'veryfast', '-crf', '23', '-maxrate', f'{rate}k',
                '-bufsize', f'{2 * rate}k', '-bf', '16', '-b_strategy', '1',
                '-g', str(2 * fps), '-threads', '1', str(video),
            ], check=True, stdin=subprocess.DEVNULL, capture_output=True)
            with subprocess.Popen([
                'ffmpeg', '-v', 'error', '-i', str(video), '-vf', planes, '-f', 'rawvideo',
                '-pix_fmt', 'gray', 'pipe:1',
            ], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as decoder:
                for window in range(slots):
                    raw = decoder.stdout.read(width * height * fps)
                    if len(raw) != width * height * fps:
                        raise MediaError('Rehearsal ended early')
                    if window not in expected:
                        continue
                    lanes = codec.decode_lanes(
                        np.frombuffer(raw, dtype=np.uint8).reshape(fps, height, width))
                    if any(lanes[lane] != packet for lane, packet in expected[window].items()):
                        lost.append(window)
        except (OSError, subprocess.SubprocessError) as exc:
            raise MediaError('FFmpeg rehearsal failed') from exc
    return lost


def encode_robust(cover: Path, folder: Path, packets: dict[int, Packet], fps: int, slots: int,
                  profile: str = 'dct-v1', origin: str | SignedOrigin | None = None):
    """encode_media, then soften only the windows a rehearsed platform re-encode loses."""
    levels = {}
    while True:
        encode_media(cover, folder, packets, fps, slots, profile=profile, origin=origin, blurs={
            window: ROBUST_BLURS[level] for window, level in levels.items()})
        lost = starved_windows(folder / 'video.m3u8', packets, fps, slots, profile)
        if not lost:
            return
        for window in lost:
            levels[window] = levels.get(window, -1) + 1
        if max(levels.values()) >= len(ROBUST_BLURS):
            raise MediaError(f'Cover is too detailed: seconds {lost} lose data in a platform '
                             f're-encode even when softened; use a calmer cover')


class SpliceUnsupported(MediaError):
    """New segments cannot stand in for the old ones; encode the whole video instead."""


def splice_media(cover: Path, previous: Path, folder: Path, packets: dict[int, Packet],
                 fps: int, slots: int, windows: list[int], profile: str,
                 origin: str | None = None):
    """Copy the snapshot in `previous`, re-encoding only `windows` (sorted, one second each).

    New segments keep the old ones' timestamps and audio packets, so the playlist and
    every other segment are reused byte for byte.
    """
    names = [f'seg-{window:06d}.ts' for window in range(slots)]
    try:
        for name in ['video.m3u8', *names]:
            shutil.copyfile(previous / name, folder / name)
    except OSError as exc:
        raise SpliceUnsupported('Previous snapshot is incomplete') from exc
    runs = []
    for window in windows:
        if runs and runs[-1].stop == window:
            runs[-1] = range(runs[-1].start, window + 1)
        else:
            runs.append(range(window, window + 1))
    for run in runs:
        with tempfile.TemporaryDirectory(prefix='.run-', dir=folder.parent) as scratch:
            encode_media(cover, Path(scratch), packets, fps, slots, profile=profile, part=run,
                         origin=origin)
            shift = None
            for window in run:
                target, fresh = folder / names[window], Path(scratch) / names[window]
                old = target.read_bytes()
                if _parameter_sets(fresh.read_bytes()) != _parameter_sets(old):
                    raise SpliceUnsupported('Encoder settings changed since the last snapshot')
                if shift is None:
                    shift = _video_start(target) - _video_start(fresh)
                mixed = Path(scratch) / 'mixed.ts'
                try:
                    subprocess.run([
                        'ffmpeg', '-v', 'error', '-y', '-protocol_whitelist', 'file,pipe',
                        '-copyts', '-itsoffset', f'{shift:.6f}', '-i', str(fresh),
                        '-i', str(target), '-map', '0:v:0', '-map', '1:a?', '-c', 'copy',
                        '-muxdelay', '0', '-muxpreload', '0', '-mpegts_copyts', '1',
                        '-f', 'mpegts', str(mixed),
                    ], capture_output=True, check=True, timeout=60)
                except (OSError, subprocess.SubprocessError) as exc:
                    raise MediaError('FFmpeg remux failed') from exc
                target.write_bytes(_align_counters(mixed.read_bytes(), old))


def _video_start(path: Path) -> float:
    try:
        return float(probe(path)['streams'][0]['start_time'])
    except (KeyError, ValueError) as exc:
        raise MediaError('Segment has no video start time') from exc


def _parameter_sets(segment: bytes) -> list[bytes]:
    """The H.264 SPS and PPS at the start of a segment."""
    found = re.findall(rb'\x00\x00\x01([\x67\x68].*?)(?=\x00\x00\x01)', segment[:4096], re.S)
    return [unit.rstrip(b'\0') for unit in found[:2]]  # start codes vary in length


TS_PACKET = 188


def _align_counters(segment: bytes, old: bytes) -> bytes:
    """Give `segment` the first and last MPEG-TS continuity counters of `old`, per stream.

    Players and FFmpeg report a counter jump between segments as a corrupt packet. Packets
    are split in two (or whole tables repeated) until each stream's count matches.
    """
    def pid(packet):
        return (packet[1] & 0x1f) << 8 | packet[2]

    def split(raw):
        found = [raw[i:i + TS_PACKET] for i in range(0, len(raw), TS_PACKET)]
        if any(len(packet) != TS_PACKET or packet[0] != 0x47 for packet in found):
            raise MediaError('Invalid MPEG-TS segment')
        return found

    first, count = {}, {}
    for packet in split(old):
        first.setdefault(pid(packet), packet[3] & 15)
        count[pid(packet)] = count.get(pid(packet), 0) + (packet[3] >> 4 & 1)
    packets = split(segment)
    for packet in packets:
        count[pid(packet)] = count.get(pid(packet), 0) - (packet[3] >> 4 & 1)
    counter, output = dict(first), bytearray()
    for packet in packets:
        key, parts = pid(packet), [packet]
        if count[key] % 16 and packet[3] >> 4 & 3 == 1:  # payload only
            if not packet[1] & 0x40:  # the middle of a frame: two halves, padded
                parts = [packet[:3] + bytes([packet[3] | 0x20, 91, 0]) + b'\xff' * 90 + half
                         for half in (packet[4:96], packet[96:])]
            elif packet[4:7] != b'\0\0\1':  # a one-packet table, not a frame start
                parts = [packet, packet]
            count[key] -= len(parts) - 1
        for part in parts:
            value = counter.get(key, 0)
            output += part[:3] + bytes([part[3] & 0xf0 | value]) + part[4:]
            counter[key] = (value + (part[3] >> 4 & 1)) % 16
    return bytes(output)
