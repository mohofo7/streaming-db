import dataclasses
from pathlib import Path

import pytest

from streaming_db.dataset import Dataset
from streaming_db.providers import (
    Asset,
    NoSeek,
    ProviderAuthError,
    ProviderError,
    ProviderStore,
    RenditionChanged,
    UnsupportedMedia,
    URLExpired,
    open_dataset,
)
from streaming_db.providers.mock import CREDENTIAL_ENV, MockPlatform, MockProvider
from streaming_db.store import encode

KEY = 'mock-key-do-not-leak'
RECORDS = {'a': b'alpha', 'm': b'middle', 'z': b'last'}


@pytest.fixture(scope='module')
def snapshot(cover, tmp_path_factory):
    folder = tmp_path_factory.mktemp('provider') / 'snapshot'
    encode(cover, RECORDS, folder)
    return folder


@pytest.fixture(scope='module')
def other_snapshot(cover, tmp_path_factory):
    folder = tmp_path_factory.mktemp('provider-other') / 'snapshot'
    encode(cover, {'a': b'changed'}, folder)
    return folder


@pytest.fixture
def platform(monkeypatch):
    monkeypatch.setenv(CREDENTIAL_ENV, KEY)
    with MockPlatform(KEY) as platform:
        yield platform


@pytest.fixture
def provider(platform):
    return MockProvider(platform)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def test_get_through_mock_provider(provider, snapshot):
    store = ProviderStore(provider, provider.upload(snapshot))
    assert store.get('m') == b'middle'
    with pytest.raises(KeyError):
        store.get('missing')
    assert '/s/' in store.rendition.url and store.rendition.url.endswith('/video.m3u8')


def test_dataset_get_through_mock_provider(provider, cover, tmp_path):
    Dataset.create(tmp_path / 'ds', cover, {'user:1': b'{"name": "ada"}'})
    dataset = open_dataset(provider, provider.upload(tmp_path / 'ds'))
    assert dataset.get('user:1') == b'{"name": "ada"}'


def test_missing_credential_names_variable_only(provider, snapshot, monkeypatch):
    asset = provider.upload(snapshot)
    monkeypatch.delenv(CREDENTIAL_ENV)
    with pytest.raises(ProviderAuthError, match=CREDENTIAL_ENV):
        provider.resolve(asset)


def test_wrong_credential_is_rejected_without_leaking(provider, snapshot, monkeypatch):
    asset = provider.upload(snapshot)
    monkeypatch.setenv(CREDENTIAL_ENV, 'wrong-' + KEY)
    with pytest.raises(ProviderAuthError) as info:
        ProviderStore(provider, asset).get('a')
    assert KEY not in str(info.value) and KEY not in repr(provider.platform)


def test_tampered_signature_maps_to_auth_error(provider, snapshot):
    asset = provider.upload(snapshot)

    class Tampering:
        name = 'mock'

        def resolve(self, asset):
            rendition = provider.resolve(asset)
            parts = rendition.url.split('/')
            parts[5] = '0' * len(parts[5])
            return dataclasses.replace(rendition, url='/'.join(parts))

    with pytest.raises(ProviderAuthError, match='rejected'):
        ProviderStore(Tampering(), asset).get('a')


def test_expired_url_is_refreshed_once(provider, snapshot):
    clock = Clock(provider.platform.now())
    provider.platform.now = clock
    store = ProviderStore(provider, provider.upload(snapshot), clock=clock)
    assert store.get('a') == b'alpha'
    first = store.rendition.url
    clock.now += provider.platform.ttl + 1
    assert store.get('z') == b'last'
    assert store.rendition.url != first


def test_server_rejected_expiry_retries_once_then_fails(provider, snapshot):
    asset = provider.upload(snapshot)
    store = ProviderStore(provider, asset)
    # The platform signs URLs that are already dead but reports them as valid:
    # every read gets 410 and the store must give up after one re-resolve.
    provider.platform.ttl = -100
    calls = []
    original = provider.resolve
    provider.resolve = lambda a: calls.append(a) or dataclasses.replace(
        original(a), expires_at=float('inf'))
    with pytest.raises(URLExpired):
        store.get('m')
    assert len(calls) == 2


def test_provider_returning_expired_url_fails(provider, snapshot):
    provider.platform.ttl = 0
    with pytest.raises(URLExpired):
        ProviderStore(provider, provider.upload(snapshot)).get('a')


def test_changed_rendition_is_detected(provider, snapshot, other_snapshot):
    clock = Clock(provider.platform.now())
    provider.platform.now = clock
    asset = provider.upload(snapshot)
    store = ProviderStore(provider, asset, clock=clock)
    assert store.get('a') == b'alpha'
    provider.platform.store(asset.asset_id, other_snapshot)
    clock.now += provider.platform.ttl + 1
    with pytest.raises(RenditionChanged):
        store.get('a')


def test_pinned_rendition_must_match(provider, snapshot):
    with pytest.raises(RenditionChanged):
        ProviderStore(provider, provider.upload(snapshot), rendition_id='stale').get('a')


def test_unsupported_media(provider, snapshot):
    asset = provider.upload(snapshot)
    provider.platform.media[asset.asset_id] = 'webm'
    with pytest.raises(UnsupportedMedia):
        ProviderStore(provider, asset).get('a')


def test_no_seek(provider, snapshot):
    asset = provider.upload(snapshot)
    provider.platform.seekable[asset.asset_id] = False
    with pytest.raises(NoSeek):
        ProviderStore(provider, asset).get('a')


def test_unknown_asset(provider):
    with pytest.raises(ProviderError, match='Unknown asset'):
        provider.resolve(Asset('mock', 'nope'))


def test_lossless_upload_keeps_pixels_but_not_bytes(tmp_path):
    import importlib.util
    import subprocess
    from streaming_db.providers.base import as_mp4
    source = tmp_path / 'in.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=10:d=1',
                    '-pix_fmt', 'yuv420p', '-c:v', 'libx264', '-crf', '28', str(source)],
                   check=True)
    spec = importlib.util.spec_from_file_location(
        'showcase', Path(__file__).parent.parent / 'examples/showcase/run.py')
    showcase = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(showcase)
    with as_mp4(source, lossless=True) as video:
        assert video != source and video.read_bytes() != source.read_bytes()
        assert showcase.frame_hashes(video) == showcase.frame_hashes(source)
    with as_mp4(source) as video:
        assert video == source
