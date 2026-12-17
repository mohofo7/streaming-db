"""PeerTube adapter: upload a snapshot to a (self-hosted) instance, read its HLS rendition.

PeerTube is open source (AGPL) and runs in Docker, so CI can stand up a real platform
that re-encodes uploads with its own x264 profile and serves HLS (fMP4, byte ranges). It
stream-copies an upload that passes its quick-transcode check; ``lossless_upload=True`` forces
its encoder.
Uses only the documented REST API (``/api/v1``). Credentials come from
``$PEERTUBE_USERNAME`` / ``$PEERTUBE_PASSWORD`` on every upload and never appear in a
message. Reads use public videos, so ``resolve`` needs no credentials.
"""
import json
import os
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .base import Asset, ProviderAuthError, ProviderError, Rendition, UnsupportedMedia, as_mp4

URL_ENV, USERNAME_ENV, PASSWORD_ENV = 'PEERTUBE_URL', 'PEERTUBE_USERNAME', 'PEERTUBE_PASSWORD'
PUBLISHED = 1
FAILED_STATES = {7, 8, 11}  # transcoding failed, move to object storage / file system failed
HLS = 1  # streamingPlaylists[].type
# Static playlist URLs carry no expiry; re-resolve hourly so a changed video is noticed.
RESOLVE_TTL = 3600.0


class PeerTubeProvider:
    name = 'peertube'

    def __init__(self, url: str | None = None, poll_seconds: float = 2.0,
                 timeout: float = 900.0, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time, height: int = 720,
                 lossless_upload: bool = False):
        url = url or os.environ.get(URL_ENV)
        if not url:
            raise ProviderError(f'Pass url= or set ${URL_ENV}')
        self.url = url.rstrip('/')
        self.poll_seconds, self.timeout = poll_seconds, timeout
        self.sleep, self.clock = sleep, clock
        self.height = height  # rendition to resolve; below 720 needs dct-rend-v1 data
        # PeerTube stream-copies an upload its quick-transcode check accepts; a lossless
        # upload never passes that check, so the served rendition is PeerTube's own encode.
        self.lossless_upload = lossless_upload

    def _call(self, method: str, path: str, data: bytes | None = None,
              headers: dict | None = None, auth_step: bool = False) -> dict:
        request = Request(f'{self.url}{path}', data=data, method=method, headers=headers or {})
        try:
            with urlopen(request, timeout=600) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code in (401, 403) or (auth_step and exc.code == 400):
                raise ProviderAuthError('PeerTube rejected the credentials') from None
            raise ProviderError(f'PeerTube {method} {path} failed: HTTP {exc.code}') from None
        except (URLError, OSError, ValueError) as exc:
            raise ProviderError(f'PeerTube {method} {path} failed: {type(exc).__name__}') from None

    def _token(self) -> str:
        username, password = os.environ.get(USERNAME_ENV), os.environ.get(PASSWORD_ENV)
        if not username or not password:
            raise ProviderAuthError(f'Set ${USERNAME_ENV} and ${PASSWORD_ENV} to upload')
        client = self._call('GET', '/api/v1/oauth-clients/local')
        form = urlencode({'client_id': client['client_id'],
                          'client_secret': client['client_secret'],
                          'grant_type': 'password', 'username': username,
                          'password': password}).encode()
        token = self._call('POST', '/api/v1/users/token', form,
                           {'Content-Type': 'application/x-www-form-urlencoded'},
                           auth_step=True)
        return token['access_token']

    def upload(self, path: str | Path) -> Asset:
        """Upload an MP4, or a snapshot folder/``video.m3u8`` remuxed to MP4 without re-encode,
        as a public video, then wait until PeerTube has transcoded and published it."""
        auth = {'Authorization': f'Bearer {self._token()}'}
        channel = self._call('GET', '/api/v1/users/me', headers=auth)['videoChannels'][0]['id']
        with as_mp4(path, lossless=self.lossless_upload) as video:
            boundary = secrets.token_hex(16)
            fields = {'channelId': str(channel), 'name': f'streaming-db {video.stem}',
                      'privacy': '1'}  # 1 = public
            body = b''.join(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                .encode() for k, v in fields.items())
            body += (f'--{boundary}\r\nContent-Disposition: form-data; name="videofile"; '
                     f'filename="{video.name}"\r\nContent-Type: video/mp4\r\n\r\n').encode()
            body += video.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
        created = self._call('POST', '/api/v1/videos/upload', body, {
            **auth, 'Content-Type': f'multipart/form-data; boundary={boundary}'})
        asset = Asset(self.name, created['video']['uuid'])
        deadline = self.clock() + self.timeout
        while True:
            video = self._video(asset)
            state = video['state']
            if state['id'] in FAILED_STATES:
                raise ProviderError(f'PeerTube reports {state.get("label")}')
            if state['id'] == PUBLISHED and _hls_files(video):
                return asset
            if self.clock() >= deadline:
                raise ProviderError('Timed out waiting for PeerTube to publish the video')
            self.sleep(self.poll_seconds)

    def _video(self, asset: Asset) -> dict:
        if asset.provider != self.name:
            raise ProviderError('Unknown asset')
        return self._call('GET', f'/api/v1/videos/{asset.asset_id}')

    def resolve(self, asset: Asset) -> Rendition:
        video = self._video(asset)
        if video['state']['id'] != PUBLISHED:
            raise ProviderError(f'PeerTube video is {video["state"].get("label")}, not published')
        files = _hls_files(video)
        if not files:
            raise ProviderError('PeerTube video has no HLS rendition')
        best = next((f for f in files if f.get('height') == self.height), None)
        if best is None:
            sizes = ', '.join(f'{f.get("width")}x{f.get("height")}' for f in files)
            raise UnsupportedMedia(f'PeerTube renditions are {sizes}, no {self.height}p')
        # The per-resolution playlist, not the master: no variant guessing. A re-transcode
        # gives a new file ID, so a pinned reader notices it.
        rendition_id = f'{best["id"]}:{best.get("fps")}'
        return Rendition(asset.asset_id, rendition_id, best['playlistUrl'], 'hls',
                         self.clock() + RESOLVE_TTL)


def _hls_files(video: dict) -> list[dict]:
    return [f for p in video.get('streamingPlaylists', []) if p.get('type') == HLS
            for f in p.get('files', []) if f.get('hasVideo', True) and f.get('playlistUrl')]
