"""PeerTubeProvider: API handling against canned responses, plus the real end-to-end run.

``test_real_peertube_showcase`` uploads to a live PeerTube (``ci/peertube``), lets it
re-encode the snapshot, and reads every record back through its HLS stream with the
typed ORM. It is skipped unless ``$PEERTUBE_URL`` is set; the ``e2e`` workflow sets it.
"""
import importlib.util
import os
from pathlib import Path

import pytest

from streaming_db.providers import Asset, ProviderAuthError, ProviderError, UnsupportedMedia
from streaming_db.providers.peertube import PASSWORD_ENV, URL_ENV, USERNAME_ENV, PeerTubeProvider

ROOT = Path(__file__).resolve().parents[1]
ASSET = Asset('peertube', 'uuid-1')


def video(state=1, files=None):
    files = [{'id': 7, 'width': 1280, 'height': 720, 'fps': 24, 'hasVideo': True,
              'playlistUrl': 'http://pt/static/uuid-1-720.m3u8'}] if files is None else files
    return {'state': {'id': state, 'label': f'state {state}'},
            'streamingPlaylists': [{'type': 1, 'files': files}]}


@pytest.fixture
def provider(monkeypatch):
    provider = PeerTubeProvider('http://pt/', sleep=lambda s: None)
    provider.replies = {}
    monkeypatch.setattr(provider, '_call', lambda method, path, *a, **k: provider.replies[path])
    return provider


def test_resolve_uses_the_720p_playlist(provider):
    provider.replies['/api/v1/videos/uuid-1'] = video(files=[
        {'id': 6, 'width': 640, 'height': 360, 'fps': 24, 'playlistUrl': 'http://pt/360.m3u8'},
        *video()['streamingPlaylists'][0]['files']])
    rendition = provider.resolve(ASSET)
    assert (rendition.url, rendition.media) == ('http://pt/static/uuid-1-720.m3u8', 'hls')
    assert rendition.rendition_id == '7:24'


def test_resolve_rejects_unpublished_or_scaled_videos(provider):
    provider.replies['/api/v1/videos/uuid-1'] = video(state=2)
    with pytest.raises(ProviderError, match='not published'):
        provider.resolve(ASSET)
    provider.replies['/api/v1/videos/uuid-1'] = video(files=[])
    with pytest.raises(ProviderError, match='no HLS'):
        provider.resolve(ASSET)
    provider.replies['/api/v1/videos/uuid-1'] = video(files=[
        {'id': 6, 'width': 854, 'height': 480, 'playlistUrl': 'http://pt/480.m3u8'}])
    with pytest.raises(UnsupportedMedia, match='854x480'):
        provider.resolve(ASSET)
    with pytest.raises(ProviderError, match='Unknown asset'):
        provider.resolve(Asset('mux', 'uuid-1'))


def test_upload_needs_credentials(provider, monkeypatch, tmp_path):
    monkeypatch.delenv(USERNAME_ENV, raising=False)
    monkeypatch.delenv(PASSWORD_ENV, raising=False)
    with pytest.raises(ProviderAuthError, match=PASSWORD_ENV):
        provider.upload(tmp_path / 'x.mp4')


def test_url_is_required(monkeypatch):
    monkeypatch.delenv(URL_ENV, raising=False)
    with pytest.raises(ProviderError, match=URL_ENV):
        PeerTubeProvider()


@pytest.mark.skipif(not os.environ.get(URL_ENV), reason='needs a live PeerTube ($PEERTUBE_URL)')
# CI runs only 24 fps on pull requests (PEERTUBE_FPS=24) and all three on main.
@pytest.mark.parametrize('fps', [int(f) for f in os.environ.get('PEERTUBE_FPS', '24,30,60').split(',')])
def test_real_peertube_showcase(fps, tmp_path):
    spec = importlib.util.spec_from_file_location('showcase', ROOT / 'examples/showcase/run.py')
    showcase = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(showcase)
    output = tmp_path / f'peertube-{fps}.json'
    result = showcase.main(['--provider', 'peertube', '--fps', str(fps), '--probe',
                            '--lossless-upload', '--output', str(output)])
    # PeerTube re-encoded the upload: no served frame is pixel-identical to the snapshot.
    # (A plain remux upload can be stream-copied, which would test no transcode at all.)
    rendition = result['rendition']
    assert rendition['frames'] > 0 and rendition['identical_frames'] == 0
    probe = rendition['probe']
    assert (probe['width'], probe['height']) == (1280, 720)
    assert not probe['keyframe_every_second']
    for rows in result['reads'].values():
        assert all(r['exact'] and r['bytes'] < result['snapshot_bytes_local'] for r in rows)
    assert result['moments'] == {'sku-002': {'moment': 12.5, 'last_second': 12},
                                 'sku-005': {'moment': 16, 'last_second': 16}}
    assert result['sidecar_mismatch']['external']['error']
    assert result['sidecar_mismatch']['hybrid']['exact']
