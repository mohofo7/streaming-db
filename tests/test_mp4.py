import json
import re
import shutil
import struct
import subprocess
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

import streaming_db.mp4 as mp4
from streaming_db.media import MediaError, UnsupportedRandomAccess
from streaming_db.mp4 import MP4Source, _annex_b
from streaming_db.store import VideoStore, encode

MAX_GAP_BYTES = 256 * 1024


def _packets(path):
    result = subprocess.run(
        [
            'ffprobe', '-v', 'error', '-show_entries',
            'packet=stream_index,pts_time,pos,size,flags', '-of', 'json', str(path),
        ],
        capture_output=True, check=True,
    )
    return json.loads(result.stdout)['packets']


def _forbidden_ranges(path, slots):
    streams = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'stream=index,codec_type',
         '-of', 'json', str(path)],
        capture_output=True, check=True,
    )
    stream_types = {item['index']: item['codec_type']
                    for item in json.loads(streams.stdout)['streams']}
    packets = _packets(path)
    video = []
    audio = []
    forbidden = []
    for packet in packets:
        if packet.get('pos') is None or packet.get('size') is None:
            continue
        start = int(packet['pos'])
        end = start + int(packet['size']) - 1
        if stream_types[packet['stream_index']] == 'audio':
            audio.append((start, end))
        elif stream_types[packet['stream_index']] == 'video':
            video.append((packet, start, end))
    allowed = set()
    spans = []
    for slot in slots:
        needed = [index for index, (packet, _, _) in enumerate(video)
                  if int(float(packet['pts_time'])) == slot]
        assert needed
        keyframes = [index for index in range(needed[0] + 1)
                     if 'K' in video[index][0].get('flags', '')]
        assert keyframes
        window = range(keyframes[-1], needed[-1] + 1)
        allowed.update(window)
        spans.extend(_merged_packet_ranges([video[index][0] for index in window]))
    for index, (_, start, end) in enumerate(video):
        if index not in allowed:
            forbidden.append((start, end))
    for start, end in audio:
        if not any(span_start <= start and end <= span_end
                   for span_start, span_end in spans):
            forbidden.append((start, end))
    return forbidden


def _merged_packet_ranges(packets):
    spans = []
    for packet in packets:
        start = int(packet['pos'])
        end = start + int(packet['size']) - 1
        if spans:
            gap = start - spans[-1][1] - 1
            if 0 <= gap <= MAX_GAP_BYTES:
                spans[-1] = (spans[-1][0], end)
                continue
        spans.append((start, end))
    return spans


def _moov_range(path):
    total = path.stat().st_size
    offset = 0
    with path.open('rb') as source:
        while offset < total:
            source.seek(offset)
            header = source.read(8)
            size, kind = struct.unpack('>I4s', header)
            header_size = 8
            if size == 1:
                source.seek(offset + 8)
                size = struct.unpack('>Q', source.read(8))[0]
                header_size = 16
            elif size == 0:
                size = total - offset
            if kind == b'moov':
                assert size >= header_size
                return offset, offset + size - 1
            offset += size
    raise AssertionError('MP4 has no moov box')


def _coalesced_video_ranges(path, slots):
    packets = _packets(path)
    video = [packet for packet in packets if packet.get('stream_index') == 0]
    spans = []
    for slot in slots:
        needed = [index for index, packet in enumerate(video)
                  if int(float(packet['pts_time'])) == slot]
        keyframes = [index for index in range(needed[0] + 1)
                     if 'K' in video[index].get('flags', '')]
        selected = video[keyframes[-1]:needed[-1] + 1]
        spans.extend(_merged_packet_ranges(selected))
    return spans


@contextmanager
def serve(folder, *, forbidden=(), ignore_range=False, bad_content_range=False,
          wrong_start=False, truncate=False, change_etag_after=None,
          no_validators=False, allowed=None):
    folder = Path(folder)
    state = {
        'transfers': [],
        'forbidden_hits': [],
        'range_count': 0,
        'change_etag_after': change_etag_after,
    }
    forbidden = tuple(forbidden)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = (folder / self.path.lstrip('/')).resolve()
            if path.parent != folder or not path.is_file():
                self.send_error(404)
                return
            raw = path.read_bytes()
            relative = '/' + path.relative_to(folder).as_posix()
            if allowed is not None and relative not in allowed:
                state['forbidden_hits'].append(relative)
                self.send_error(403)
                return
            range_header = self.headers.get('Range')
            if range_header is None:
                body = raw
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                state['transfers'].append(
                    {'path': relative, 'start': 0, 'end': len(raw) - 1,
                     'bytes': len(body), 'status': 200})
                self.wfile.write(body)
                return
            match = re.fullmatch(r'bytes=(\d+)-(\d+)', range_header)
            assert match
            start, end = map(int, match.groups())
            state['range_count'] += 1
            if any(start <= forbidden_end and end >= forbidden_start
                   for forbidden_start, forbidden_end in forbidden):
                state['forbidden_hits'].append((start, end))
                self.send_error(403)
                return
            if ignore_range:
                body = raw
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                state['transfers'].append(
                    {'path': relative, 'start': 0, 'end': len(raw) - 1,
                     'bytes': len(body), 'status': 200})
                return
            body = raw[start:end + 1]
            response_start = start + (1 if wrong_start else 0)
            response_end = response_start + len(body) - 1
            declared = len(body)
            written = body[:-1] if truncate else body
            etag = '"video-db-etag"'
            if (state['change_etag_after'] is not None
                    and state['range_count'] > state['change_etag_after']):
                etag = '"changed-etag"'
            self.send_response(206)
            self.send_header('Content-Range', (
                'bytes invalid' if bad_content_range
                else f'bytes {response_start}-{response_end}/{len(raw)}'))
            self.send_header('Content-Length', str(declared))
            if not no_validators:
                self.send_header('ETag', etag)
                self.send_header('Last-Modified', 'Thu, 01 Jan 1970 00:00:00 GMT')
            self.end_headers()
            state['transfers'].append(
                {'path': relative, 'start': start, 'end': end,
                 'bytes': len(written), 'status': 206})
            self.wfile.write(written)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture(scope='module')
def mp4_variants(cover, tmp_path_factory):
    root = tmp_path_factory.mktemp('mp4')
    snapshot = root / 'snapshot'
    encode(cover, {'a': b'alpha', 'm': b'middle', 'z': b'last'}, snapshot)
    variants = {}
    end = root / 'end'
    end.mkdir()
    subprocess.run(['ffmpeg', '-v', 'error', '-i', snapshot / 'video.m3u8',
                    '-c', 'copy', end / 'video.mp4'], check=True, timeout=60)
    fast = root / 'fast'
    fast.mkdir()
    subprocess.run(['ffmpeg', '-v', 'error', '-i', snapshot / 'video.m3u8',
                    '-c', 'copy', '-movflags', '+faststart', fast / 'video.mp4'],
                   check=True, timeout=60)
    reenc = root / 'reenc'
    reenc.mkdir()
    subprocess.run([
        'ffmpeg', '-v', 'error', '-i', end / 'video.mp4', '-f', 'lavfi',
        '-i', 'sine=frequency=440:duration=18', '-map', '0:v', '-map', '1:a',
        '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '23', '-g', '7',
        '-c:a', 'aac', '-shortest', reenc / 'video.mp4',
    ], check=True, timeout=60)
    for name, folder in (('end', end), ('fast', fast), ('reenc', reenc)):
        shutil.copy(snapshot / 'index.json', folder / 'index.json')
        variants[name] = folder
    cover24 = root / 'cover24.mp4'
    subprocess.run([
        'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
        'testsrc2=size=1280x720:rate=24:duration=12',
        '-c:v', 'libx264', '-threads', '1', '-preset', 'ultrafast',
        '-crf', '18', str(cover24),
    ], check=True, timeout=60)
    snapshot24 = root / 'snapshot24'
    encode(cover24, {'a': b'alpha', 'm': b'middle', 'z': b'last'}, snapshot24)
    remux24 = root / 'remux24.mp4'
    subprocess.run([
        'ffmpeg', '-v', 'error', '-i', snapshot24 / 'video.m3u8',
        '-c', 'copy', remux24,
    ], check=True, timeout=60)
    reenc24 = root / 'reenc24'
    reenc24.mkdir()
    subprocess.run([
        'ffmpeg', '-v', 'error', '-i', remux24, '-f', 'lavfi', '-i',
        'sine=frequency=440:duration=12', '-map', '0:v', '-map', '1:a',
        '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '23', '-g', '120',
        '-c:a', 'aac', '-shortest', reenc24 / 'video.mp4',
    ], check=True, timeout=60)
    shutil.copy(snapshot24 / 'index.json', reenc24 / 'index.json')
    variants['reenc24'] = reenc24
    return variants


@pytest.mark.parametrize(
    'variant,mode,slots,expected_slots,slot_count',
    [
        ('end', 'external', {17}, [17], 18),
        ('end', 'hybrid', {17}, [17], 18),
        ('end', 'embedded', {0, 2, 17}, [0, 2, 17], 18),
        ('fast', 'external', {17}, [17], 18),
        ('fast', 'hybrid', {17}, [17], 18),
        ('fast', 'embedded', {0, 2, 17}, [0, 2, 17], 18),
        ('reenc', 'external', {17}, [17], 18),
        ('reenc', 'hybrid', {17}, [17], 18),
        ('reenc', 'embedded', {0, 2, 17}, [0, 2, 17], 18),
        ('reenc24', 'external', {11}, [11], 12),
        ('reenc24', 'hybrid', {11}, [11], 12),
        ('reenc24', 'embedded', {0, 2, 11}, [0, 2, 11], 12),
])
def test_cold_late_lookup_is_bounded(
        mp4_variants, variant, mode, slots, expected_slots, slot_count):
    folder = mp4_variants[variant]
    with serve(folder, forbidden=_forbidden_ranges(folder / 'video.mp4', slots)) as (base, state):
        reader = VideoStore(f'{base}/video.mp4', mode=mode)
        if mode == 'external' and variant in ('end', 'fast'):
            ranges = [
                tuple(map(int, request.rsplit(' bytes=', 1)[1].split('-')))
                for request in reader.stats.requests
            ]
            moov = _moov_range(folder / 'video.mp4')
            assert ranges.count(moov) == 1
            assert all(end - start + 1 <= 16
                       for start, end in ranges if (start, end) != moov)
        assert reader.source.inner.slots == slot_count
        assert reader.get('z') == b'last'
        assert state['forbidden_hits'] == []
        assert reader.stats.segment_slots == expected_slots
        if variant == 'reenc24':
            assert state['range_count'] <= 64
        assert reader.stats.bytes_received == sum(
            transfer['bytes'] for transfer in state['transfers'])
        assert all(transfer['bytes'] > 0 for transfer in state['transfers'])
        if variant != 'reenc24' or mode != 'embedded':
            assert reader.stats.bytes_received < (folder / 'video.mp4').stat().st_size / 2


@pytest.mark.parametrize('variant', ['end', 'reenc'])
@pytest.mark.parametrize('mode,expected', [
    ('external', {'a': [3], 'missing': [3]}),
    ('embedded', {'a': [0, 2, 3], 'missing': [0, 2]}),
])
def test_early_and_missing_reads_are_bounded(mp4_variants, variant, mode, expected):
    folder = mp4_variants[variant]
    slots = {3} if mode == 'external' else {0, 2, 3}
    with serve(folder, forbidden=_forbidden_ranges(folder / 'video.mp4', slots)) as (base, state):
        for key in ('a', 'missing'):
            reader = VideoStore(f'{base}/video.mp4', mode=mode)
            if key == 'missing':
                with pytest.raises(KeyError):
                    reader.get(key)
            else:
                assert reader.get(key) == b'alpha'
            assert reader.stats.segment_slots == expected[key]
            assert state['forbidden_hits'] == []
            assert reader.stats.bytes_received < (folder / 'video.mp4').stat().st_size


@pytest.mark.parametrize('kwargs,exception', [
    ({'ignore_range': True}, UnsupportedRandomAccess),
    ({'bad_content_range': True}, MediaError),
    ({'wrong_start': True}, MediaError),
    ({'truncate': True}, MediaError),
    ({'no_validators': True}, UnsupportedRandomAccess),
])
def test_range_response_failures(mp4_variants, kwargs, exception):
    with serve(mp4_variants['end'], **kwargs) as (base, state):
        source = object.__new__(MP4Source)
        with pytest.raises(exception):
            source.__init__(f'{base}/video.mp4')
        assert source.stats.bytes_received < (mp4_variants['end'] / 'video.mp4').stat().st_size


def test_changed_resource_is_rejected_between_metadata_and_window(mp4_variants):
    with serve(mp4_variants['end']) as (base, state):
        source = MP4Source(f'{base}/video.mp4')
        state['change_etag_after'] = state['range_count']
        source.begin_read()
        with pytest.raises(MediaError, match='Resource changed'):
            source.packet(17)


def test_parser_rejects_oversized_metadata(tmp_path):
    path = tmp_path / 'video.mp4'
    path.write_bytes(struct.pack('>I4sQ', 1, b'ftyp', 16) +
                     struct.pack('>I4s', 5 * 1024 * 1024, b'moov') +
                     b'\0' * (5 * 1024 * 1024 - 8))
    with serve(tmp_path) as (base, state):
        source = object.__new__(MP4Source)
        with pytest.raises(UnsupportedRandomAccess, match='metadata exceeds budget'):
            source.__init__(f'{base}/video.mp4')
        assert source.stats.requests == [
            '/video.mp4 bytes=0-7',
            '/video.mp4 bytes=8-15',
            '/video.mp4 bytes=16-23',
        ]


def test_parser_rejects_file_shorter_than_box_header(tmp_path):
    (tmp_path / 'video.mp4').write_bytes(b'\0' * 7)
    with serve(tmp_path) as (base, _):
        source = object.__new__(MP4Source)
        with pytest.raises(MediaError, match='box header'):
            source.__init__(f'{base}/video.mp4')
        assert source.stats.requests == ['/video.mp4 bytes=0-7']


def test_decoder_stderr_uses_a_file_not_a_pipe(mp4_variants, monkeypatch):
    with serve(mp4_variants['end']) as (base, _):
        source = MP4Source(f'{base}/video.mp4')
        original_popen = mp4.subprocess.Popen
        stderr_targets = []

        def track_stderr(*args, **kwargs):
            stderr_targets.append(kwargs['stderr'])
            return original_popen(*args, **kwargs)

        monkeypatch.setattr(mp4.subprocess, 'Popen', track_stderr)
        source.packet(17)
        assert len(stderr_targets) == 1
        assert hasattr(stderr_targets[0], 'write')
        assert stderr_targets[0].closed


def test_parser_rejects_fragmented_mp4(mp4_variants, tmp_path):
    subprocess.run([
        'ffmpeg', '-v', 'error', '-i', mp4_variants['end'] / 'video.mp4',
        '-c', 'copy', '-movflags', 'frag_keyframe+empty_moov', tmp_path / 'video.mp4',
    ], check=True, timeout=60)
    with serve(tmp_path) as (base, _):
        with pytest.raises(UnsupportedRandomAccess):
            MP4Source(f'{base}/video.mp4')


def test_parser_rejects_non_h264(mp4_variants, tmp_path):
    subprocess.run([
        'ffmpeg', '-v', 'error', '-i', mp4_variants['end'] / 'video.mp4',
        '-c:v', 'mpeg4', '-an', tmp_path / 'video.mp4',
    ], check=True, timeout=60)
    with serve(tmp_path) as (base, _):
        with pytest.raises(UnsupportedRandomAccess):
            MP4Source(f'{base}/video.mp4')


def test_local_mp4_is_not_supported(mp4_variants):
    with pytest.raises(UnsupportedRandomAccess):
        MP4Source(mp4_variants['end'] / 'video.mp4')


def test_annex_b_rejects_non_tiling_nal_lengths():
    with pytest.raises(MediaError):
        _annex_b(b'\0\0\0\x05abc', [], [])


def test_reencoded_window_uses_its_own_sample_offsets(mp4_variants):
    folder = mp4_variants['reenc']
    with serve(folder) as (base, state):
        source = MP4Source(f'{base}/video.mp4')
        before = len(state['transfers'])
        source.begin_read()
        source.packet(17)
        ranges = [(transfer['start'], transfer['end'])
                  for transfer in state['transfers'][before:]
                  if transfer['path'] == '/video.mp4']
        assert ranges == _coalesced_video_ranges(folder / 'video.mp4', {17})


def test_sample_ranges_merge_gaps_through_limit():
    source = object.__new__(MP4Source)
    source._track = SimpleNamespace(
        offsets=[100, 102 + MAX_GAP_BYTES],
        sizes=[2, 2],
    )
    requests = []

    def fetch(start, end):
        requests.append((start, end))
        body = bytearray(end - start + 1)
        body[:2] = b'ab'
        second = source._track.offsets[1] - start
        body[second:second + 2] = b'cd'
        return bytes(body)

    source._range = fetch
    assert source._sample_bytes(0, 1) == {0: b'ab', 1: b'cd'}
    assert requests == [(100, 103 + MAX_GAP_BYTES)]


def test_sample_range_gap_bytes_count_toward_budget_before_fetch():
    source = object.__new__(MP4Source)
    sample_size = mp4.MAX_WINDOW_BYTES // 2
    source._track = SimpleNamespace(
        offsets=[100, 101 + sample_size],
        sizes=[sample_size, sample_size],
    )
    requests = []
    source._range = lambda start, end: requests.append((start, end)) or b''
    with pytest.raises(MediaError, match='window preroll exceeds budget'):
        source._sample_bytes(0, 1)
    assert requests == []
