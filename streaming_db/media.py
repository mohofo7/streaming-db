import functools
import json
import math
import re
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

from .codec import DETECT_ORDER, HEIGHT, PROFILES, WIDTH, DCTCodec
from .index import MAX_SLOTS
from .packet import IntegrityError, Packet, encode_packet

MAX_SEGMENT_BYTES = 8 * 1024 * 1024
MAX_MANIFEST_BYTES = 128 * 1024
SAMPLES_PER_WINDOW = 8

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


@functools.cache
def _codec(profile: str) -> DCTCodec:
    return DCTCodec(profile)


def luma_filter(codec: DCTCodec, width: int, height: int) -> str:
    """FFmpeg -vf chain giving luma on the codec's analysis grid from a decoded rendition."""
    if not codec.profile.accepts(width, height):
        raise UnsupportedRandomAccess(
            f'Profile {codec.profile.name} cannot read a {width}x{height} rendition')
    grid_width, grid_height = codec.base
    if (width, height) == (grid_width, grid_height):
        return 'extractplanes=y'
    return f'scale={grid_width}:{grid_height}:flags=area,format=gray'


class _BoundedSource:
    def __init__(self, manifest: str | Path, profile: str | None = None):
        self.manifest = str(manifest)
        parsed = urlsplit(self.manifest)
        self.remote = parsed.scheme in ('http', 'https')
        if parsed.scheme and not self.remote:
            raise UnsupportedRandomAccess('Only local paths or HTTP(S) HLS VOD are supported')
        if self.remote and (not parsed.hostname or parsed.username or parsed.password):
            raise MediaError('Invalid manifest URL')
        if not self.remote:
            self.manifest = str(Path(self.manifest).resolve())
        self.stats = ReadStats()
        self._request_base = 0
        self._ranged = {}
        self.use_profile(profile)

    def use_profile(self, profile: str | None):
        """Fix the codec profile; None detects it from the first window that decodes."""
        self.codec = _codec(profile or DETECT_ORDER[0])
        self._detect = profile is None

    def _planes(self, width: int, height: int) -> tuple[str, tuple[int, int]]:
        """FFmpeg luma chain for one window and the (width, height) it yields."""
        if self._detect:
            names = [name for name in DETECT_ORDER if PROFILES[name].accepts(width, height)]
            if not names:
                raise UnsupportedRandomAccess(f'No profile reads a {width}x{height} rendition')
            if (width, height) == (WIDTH, HEIGHT):
                # Native 720p: one decode serves every profile; _decode rescales in memory.
                return 'extractplanes=y', (WIDTH, HEIGHT)
            self.codec = _codec(names[0])
        return luma_filter(self.codec, width, height), self.codec.base

    def _window_packet(self, frames: np.ndarray) -> Packet:
        """Decode a window's luma frames as `_planes` produced them, detecting if needed."""
        if not self._detect:
            return self.codec.decode(frames)
        error = None
        for name in DETECT_ORDER:
            codec, view = _codec(name), frames
            if view.shape[1:] != codec.base[::-1]:
                scale = codec.profile.scale
                if view.shape[1:] != (HEIGHT, WIDTH) or scale == 1:
                    continue
                view = np.rint(view.reshape(len(view), HEIGHT // scale, scale,
                                            WIDTH // scale, scale).mean((2, 4))).astype(np.uint8)
            try:
                packet = codec.decode(view)
            except ValueError as exc:
                error = exc
                continue
            self.codec, self._detect = codec, False
            return packet
        raise error or ValueError('No profile matches the window size')

    def begin_read(self):
        self._request_base = len(self.stats.requests)

    def fetch(self, location: str, limit: int) -> bytes:
        if len(self.stats.requests) - self._request_base >= 64:
            raise MediaError('Per-lookup request budget exceeded')
        self.stats.requests.append(urlsplit(location).path if self.remote else Path(location).name)
        try:
            if self.remote:
                original, target = urlsplit(self.manifest), urlsplit(location)
                if (original.scheme, original.netloc) != (target.scheme, target.netloc):
                    raise MediaError('Cross-origin playlist resources are not supported')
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
        if len(self.stats.requests) - self._request_base >= 64:
            raise MediaError('Per-lookup request budget exceeded')
        if not self.remote:
            return self._local_range(location, start, end)
        original, target = urlsplit(self.manifest), urlsplit(location)
        if (original.scheme, original.netloc) != (target.scheme, target.netloc):
            raise MediaError('Cross-origin playlist resources are not supported')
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
            'stream=width,height,avg_frame_rate,duration:format=duration', '-of', 'json', str(path),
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

    def __init__(self, manifest: str | Path, raw: bytes | None = None,
                 profile: str | None = None):
        super().__init__(manifest, profile)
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
        if pending or not 1 <= len(segments) <= MAX_SLOTS or len(set(segments)) != len(segments):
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
            planes, (grid_width, grid_height) = self._planes(stream['width'], stream['height'])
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
                    '-vf', planes, '-t', '1', '-vsync', '0',
                    '-frames:v', '60', '-threads', '1',
                    '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1',
                ], capture_output=True, check=True, timeout=20)
                frames = np.frombuffer(result.stdout, dtype=np.uint8).reshape(
                    -1, grid_height, grid_width)
                self.stats.frames_decoded += len(frames)
                if not len(frames):
                    raise MediaError('Window contains no video frames')
                indices = np.linspace(0, len(frames) - 1, min(SAMPLES_PER_WINDOW, len(frames)),
                                      dtype=int)
                return self._window_packet(frames[indices])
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
        if not 1 <= slots <= MAX_SLOTS:
            raise ValueError('Unsupported duration')
        return int(fps), slots
    except (ValueError, KeyError, ZeroDivisionError, OverflowError) as exc:
        raise MediaError('Cover must declare video duration, integer CFR 1..60 and '
                         '1..600 whole video seconds') from exc


def encode_media(cover: Path, folder: Path, packets: dict[int, Packet], fps: int,
                 slots: int, crf: int = 18, profile: str = 'dct-v1'):
    codec = DCTCodec(profile)
    codewords = {slot: encode_packet(p.kind, p.snapshot, p.payload) for slot, p in packets.items()}
    frame_size = WIDTH * HEIGHT * 3 // 2
    with tempfile.TemporaryFile() as decode_log, tempfile.TemporaryFile() as encode_log:
        decoder = subprocess.Popen([
            'ffmpeg', '-v', 'error', '-threads', '1', '-protocol_whitelist', 'file,pipe',
            '-i', str(cover), '-an', '-vf', f'fps={fps}', '-t', str(slots),
            '-f', 'rawvideo', '-pix_fmt', 'yuv420p', '-threads', '1', 'pipe:1',
        ], stdout=subprocess.PIPE, stderr=decode_log)
        encoder = None
        try:
            encoder = subprocess.Popen([
                'ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'yuv420p',
                '-s', f'{WIDTH}x{HEIGHT}', '-r', str(fps), '-i', 'pipe:0',
                '-protocol_whitelist', 'file,pipe', '-i', str(cover),
                '-map', '0:v:0', '-map', '1:a?', '-t', str(slots),
                '-c:v', 'libx264', '-preset', 'fast', '-crf', str(crf), '-threads', '2',
                '-g', str(fps), '-keyint_min', str(fps), '-sc_threshold', '0',
                '-c:a', 'aac', '-b:a', '128k', '-f', 'hls', '-hls_time', '1',
                '-hls_playlist_type', 'vod', '-hls_flags', 'independent_segments',
                '-hls_segment_filename', str(folder / 'seg-%06d.ts'), str(folder / 'video.m3u8'),
            ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=encode_log)
            for frame_no in range(fps * slots):
                raw = decoder.stdout.read(frame_size)
                if len(raw) != frame_size:
                    raise MediaError('Cover ended before its declared duration')
                slot = frame_no // fps
                if slot in codewords:
                    luma = np.frombuffer(raw, dtype=np.uint8, count=WIDTH * HEIGHT)
                    marked = codec.embed(luma.reshape(HEIGHT, WIDTH), codewords[slot])
                    raw = marked.tobytes() + raw[WIDTH * HEIGHT:]
                encoder.stdin.write(raw)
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
