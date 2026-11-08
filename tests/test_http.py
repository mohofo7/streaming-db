import functools
import http.server
import threading
from contextlib import contextmanager

import pytest

from streaming_db.media import HLSSource, MediaError
from streaming_db.store import VideoStore, encode


@contextmanager
def serve(folder, allowed=None):
    transfers = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if allowed is not None and self.path.endswith('.ts') and self.path not in allowed:
                self.send_error(403, 'Unrelated segment is forbidden')
                transfers.append((self.path, -1))
                return
            return super().do_GET()

        def copyfile(self, source, outputfile):
            raw = source.read()
            outputfile.write(raw)
            transfers.append((self.path, len(raw)))

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0),
                                            functools.partial(Handler, directory=str(folder)))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', transfers
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


@pytest.fixture(scope='module')
def hybrid(cover, tmp_path_factory):
    folder = tmp_path_factory.mktemp('http') / 'snapshot'
    encode(cover, {'a': b'alpha', 'm': b'middle', 'z': b'last'}, folder)
    return folder


@pytest.mark.parametrize('mode,allowed', [
    ('external', {'/seg-000017.ts'}),
    ('hybrid', {'/seg-000017.ts'}),
    ('embedded', {'/seg-000000.ts', '/seg-000002.ts', '/seg-000004.ts', '/seg-000017.ts'}),
])
def test_cold_late_lookup_with_unrelated_segments_forbidden(hybrid, mode, allowed):
    with serve(hybrid, allowed) as (base, transfers):
        reader = VideoStore(base + '/video.m3u8', mode=mode)
        assert reader.get('z') == b'last'
        assert {name for name, _ in transfers if name.endswith('.ts')} == allowed
        assert reader.stats.bytes_received == sum(count for _, count in transfers)
        assert all(count > 0 for _, count in transfers)
        total_media = sum(path.stat().st_size for path in hybrid.glob('*.ts'))
        assert reader.stats.bytes_received < total_media / 2


def test_http_fetch_has_hard_byte_limit(tmp_path):
    (tmp_path / 'video.m3u8').write_text('#EXTM3U\n#EXTINF:1,\na.ts\n#EXT-X-ENDLIST\n')
    (tmp_path / 'a.ts').write_bytes(b'x' * 1000)
    with serve(tmp_path) as (base, transfers):
        source = HLSSource(base + '/video.m3u8')
        with pytest.raises(MediaError):
            source.fetch(base + '/a.ts', 100)
        assert source.stats.bytes_received == len((tmp_path / 'video.m3u8').read_bytes()) + 101
        with pytest.raises(MediaError):
            source.fetch('https://example.com/a.ts', 100)


def test_corrupt_bootstrap_uses_only_bounded_backup(hybrid):
    slot = hybrid / 'seg-000000.ts'
    original = slot.read_bytes()
    try:
        slot.write_bytes(b'corrupt')
        allowed = {'/seg-000000.ts', '/seg-000001.ts', '/seg-000002.ts',
                   '/seg-000004.ts', '/seg-000017.ts'}
        with serve(hybrid, allowed) as (base, transfers):
            reader = VideoStore(base + '/video.m3u8', mode='embedded')
            assert reader.get('z') == b'last'
            assert reader.stats.segment_slots == [0, 1, 2, 4, 17]
    finally:
        slot.write_bytes(original)
