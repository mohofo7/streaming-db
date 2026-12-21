"""MuxProvider against a local fake of the documented Mux API and playback host.

The fake repackages the uploaded MP4 as HLS behind a master playlist, the way a
platform would, so the read goes through the generic HLS path. The real service is
covered by ``test_real_mux_round_trip``, skipped without credentials.
"""
import base64
import http.server
import json
import os
import subprocess
import threading
from pathlib import Path

import pytest

from streaming_db.providers import (
    Asset,
    ProviderAuthError,
    ProviderError,
    ProviderStore,
    RenditionChanged,
    UnsupportedMedia,
)
from streaming_db.providers.mux import TOKEN_ID_ENV, TOKEN_SECRET_ENV, MuxProvider
from streaming_db.store import encode

RECORDS = {'a': b'alpha', 'm': b'middle', 'z': b'last'}
AUTH = 'Basic ' + base64.b64encode(b'tid:tsecret').decode()


class FakeMux:
    def __init__(self, root: Path):
        self.root, self.calls = root, []
        self.asset = {'id': 'as1', 'status': 'preparing', 'playback_ids': [
            {'id': 'pb1', 'policy': 'public'}],
            'tracks': [{'id': 'tr1', 'type': 'video', 'max_width': 1280, 'max_height': 720,
                        'max_frame_rate': 4}]}
        self.polls = 0
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, data, code=200):
                body = json.dumps({'data': data}).encode()
                self.send_response(code)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _api(self):
                fake.calls.append((self.command, self.path, self.headers.get('Authorization')))
                if self.headers.get('Authorization') != AUTH:
                    self.send_error(401)
                    return False
                return True

            def do_POST(self):
                if not self._api():
                    return
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fake.settings = body['new_asset_settings']
                self._json({'id': 'up1', 'status': 'waiting',
                            'url': f'{fake.base}/upload/up1'}, 201)

            def do_PUT(self):
                (fake.root / 'source.mp4').write_bytes(
                    self.rfile.read(int(self.headers['Content-Length'])))
                fake.package()
                self.send_response(200)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def do_GET(self):
                if self.path.startswith('/video/'):
                    if not self._api():
                        return
                    if self.path == '/video/v1/uploads/up1':
                        fake.polls += 1  # first poll waits, to exercise the loop
                        return self._json({'id': 'up1', 'status': 'asset_created',
                                           'asset_id': 'as1'} if fake.polls > 1
                                          else {'id': 'up1', 'status': 'waiting'})
                    if self.path == '/video/v1/assets/as1':
                        return self._json(fake.asset)
                    return self.send_error(404)
                fake.stream_requests.append(self.path)
                path = fake.root / 'hls' / self.path.split('?')[0].lstrip('/')
                if self.path.startswith('/pb1.m3u8?max_resolution=720p'):
                    path = fake.root / 'master.m3u8'
                if not path.is_file():
                    return self.send_error(404)
                data = path.read_bytes()
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.stream_requests = []
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def package(self):
        hls = self.root / 'hls' / 'pb1'
        hls.mkdir(parents=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-i', str(self.root / 'source.mp4'), '-c', 'copy',
                        '-f', 'hls', '-hls_time', '1', '-hls_playlist_type', 'vod',
                        '-hls_segment_filename', str(hls / 'seg%03d.ts'), str(hls / 'r.m3u8')],
                       check=True, timeout=60)
        (self.root / 'master.m3u8').write_text(
            '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360\npb1/r.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1280x720\npb1/r.m3u8\n')
        self.asset['status'] = 'ready'

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(scope='module')
def snapshot(cover, tmp_path_factory):
    folder = tmp_path_factory.mktemp('mux') / 'snapshot'
    encode(cover, RECORDS, folder)
    return folder


@pytest.fixture
def fake(tmp_path):
    fake = FakeMux(tmp_path)
    yield fake
    fake.close()


@pytest.fixture
def mux(fake, monkeypatch):
    monkeypatch.setenv(TOKEN_ID_ENV, 'tid')
    monkeypatch.setenv(TOKEN_SECRET_ENV, 'tsecret')
    return MuxProvider(video_quality='plus', api=fake.base, stream=fake.base,
                       sleep=lambda s: None)


def test_upload_resolve_and_read_every_mode(mux, fake, snapshot):
    asset = mux.upload(snapshot)
    assert asset == Asset('mux', 'as1')
    assert fake.settings == {'playback_policies': ['public'], 'video_quality': 'plus'}
    assert fake.polls == 2
    rendition = mux.resolve(asset)
    assert rendition.url == f'{fake.base}/pb1.m3u8?max_resolution=720p'
    assert (rendition.media, rendition.rendition_id) == ('hls', 'tr1:4')
    assert rendition.hosts == ('.mux.com',)
    sidecar = snapshot / 'index.json'
    for mode, side in (('embedded', None), ('external', sidecar), ('hybrid', sidecar)):
        store = ProviderStore(mux, asset, mode=mode, sidecar=side)
        assert {k: store.get(k) for k in RECORDS} == RECORDS
    # Cold reads touch segments, never a whole-file download.
    assert '/pb1/r.m3u8' in fake.stream_requests
    assert not any(p.endswith('.mp4') for p in fake.stream_requests)


def test_credentials_required_and_never_leaked(mux, fake, monkeypatch):
    monkeypatch.delenv(TOKEN_SECRET_ENV)
    with pytest.raises(ProviderAuthError, match=TOKEN_SECRET_ENV):
        mux.resolve(Asset('mux', 'as1'))
    monkeypatch.setenv(TOKEN_SECRET_ENV, 'wrong-secret')
    with pytest.raises(ProviderAuthError) as info:
        mux.resolve(Asset('mux', 'as1'))
    assert 'wrong-secret' not in str(info.value) and info.value.__cause__ is None


def test_resolve_rejects_unready_scaled_or_private_assets(mux, fake):
    asset = Asset('mux', 'as1')
    with pytest.raises(ProviderError, match='preparing'):
        mux.resolve(asset)
    fake.asset['status'] = 'ready'
    fake.asset['tracks'][0]['max_width'] = 1920
    with pytest.raises(UnsupportedMedia, match='1920x720'):
        mux.resolve(asset)
    fake.asset['tracks'][0]['max_width'] = 1280
    fake.asset['playback_ids'][0]['policy'] = 'signed'
    with pytest.raises(ProviderError, match='public playback'):
        mux.resolve(asset)


def test_reingested_track_is_a_changed_rendition(mux, fake, snapshot):
    asset = mux.upload(snapshot)
    store = ProviderStore(mux, asset, mode='embedded')
    assert store.get('a') == b'alpha'
    fake.asset['tracks'][0]['id'] = 'tr2'
    store._store = None
    with pytest.raises(RenditionChanged):
        store.get('a')


def test_upload_failure_is_reported(mux, fake, snapshot):
    fake.asset['status'] = 'errored'
    fake.asset['errors'] = {'type': 'invalid_input'}
    fake.package = lambda: None
    with pytest.raises(ProviderError, match='errored'):
        mux.upload(snapshot)


@pytest.mark.skipif(not (os.environ.get(TOKEN_ID_ENV) and os.environ.get(TOKEN_SECRET_ENV)
                         and os.environ.get('STREAMING_DB_MUX_INTEGRATION')),
                    reason='set MUX_TOKEN_ID, MUX_TOKEN_SECRET and '
                           'STREAMING_DB_MUX_INTEGRATION=1 to upload to real Mux')
def test_real_mux_round_trip(snapshot):
    mux = MuxProvider()
    asset = mux.upload(snapshot)
    store = ProviderStore(mux, asset, mode='embedded')
    assert {k: store.get(k) for k in RECORDS} == RECORDS


def test_mp4_upload_skips_remux(mux, fake, snapshot, tmp_path):
    video = tmp_path / 'given.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-i', str(snapshot / 'video.m3u8'), '-c', 'copy',
                    str(video)], check=True, timeout=60)
    mux.upload(video)
    assert (fake.root / 'source.mp4').read_bytes() == video.read_bytes()
