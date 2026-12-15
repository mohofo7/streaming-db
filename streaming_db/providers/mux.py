"""Mux Video adapter: direct upload of a snapshot, then its public HLS playback URL.

Uses only the documented REST API (``api.mux.com/video/v1``) and playback host
(``stream.mux.com``). Credentials come from ``$MUX_TOKEN_ID`` / ``$MUX_TOKEN_SECRET`` on
every call and never appear in a message.

shortcut: public playback policy only; add signed playback (RS256 JWT ``?token=``) when a
showcase needs private assets.
"""
import base64
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .base import Asset, ProviderAuthError, ProviderError, Rendition, UnsupportedMedia

API = 'https://api.mux.com'
STREAM = 'https://stream.mux.com'
TOKEN_ID_ENV, TOKEN_SECRET_ENV = 'MUX_TOKEN_ID', 'MUX_TOKEN_SECRET'
# Public playback URLs carry no expiry; re-resolve hourly so a changed asset is noticed.
RESOLVE_TTL = 3600.0


class MuxProvider:
    name = 'mux'

    def __init__(self, video_quality: str | None = None, api: str = API, stream: str = STREAM,
                 poll_seconds: float = 5.0, timeout: float = 1800.0,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time):
        self.video_quality = video_quality  # None: the account default
        self.api, self.stream = api.rstrip('/'), stream.rstrip('/')
        self.poll_seconds, self.timeout = poll_seconds, timeout
        self.sleep, self.clock = sleep, clock

    def _auth(self) -> str:
        token_id, secret = os.environ.get(TOKEN_ID_ENV), os.environ.get(TOKEN_SECRET_ENV)
        if not token_id or not secret:
            raise ProviderAuthError(f'Set ${TOKEN_ID_ENV} and ${TOKEN_SECRET_ENV} to use Mux')
        return 'Basic ' + base64.b64encode(f'{token_id}:{secret}'.encode()).decode()

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        request = Request(f'{self.api}{path}', method=method,
                          data=None if body is None else json.dumps(body).encode(),
                          headers={'Authorization': self._auth(),
                                   'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)['data']
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise ProviderAuthError('Mux rejected the API credentials') from None
            raise ProviderError(f'Mux API {method} {path} failed: HTTP {exc.code}') from None
        except (URLError, OSError, ValueError, KeyError) as exc:
            raise ProviderError(f'Mux API {method} failed: {type(exc).__name__}') from None

    def _wait(self, path: str, done: Callable[[dict], bool]) -> dict:
        deadline = self.clock() + self.timeout
        while True:
            data = self._call('GET', path)
            if data.get('status') in ('errored', 'cancelled', 'timed_out'):
                detail = data.get('error') or data.get('errors')
                raise ProviderError(f'Mux reports {data["status"]}: {detail}')
            if done(data):
                return data
            if self.clock() >= deadline:
                raise ProviderError('Timed out waiting for Mux')
            self.sleep(self.poll_seconds)

    def upload(self, path: str | Path) -> Asset:
        """Upload an MP4, or a snapshot folder/``video.m3u8`` remuxed to MP4 without re-encode."""
        path = Path(path)
        if path.suffix == '.mp4':
            return self._upload_file(path)
        manifest = path / 'video.m3u8' if path.is_dir() else path
        if manifest.name != 'video.m3u8' or not manifest.is_file():
            raise ProviderError('Upload an MP4 or a snapshot folder')
        with tempfile.TemporaryDirectory(prefix='mux-upload-') as scratch:
            video = Path(scratch) / 'snapshot.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-i', str(manifest), '-c', 'copy',
                            '-movflags', '+faststart', str(video)], check=True, timeout=600)
            return self._upload_file(video)

    def _upload_file(self, video: Path) -> Asset:
        settings = {'playback_policies': ['public']}
        if self.video_quality:
            settings['video_quality'] = self.video_quality
        upload = self._call('POST', '/video/v1/uploads',
                            {'cors_origin': '*', 'new_asset_settings': settings})
        request = Request(upload['url'], data=video.read_bytes(), method='PUT',
                          headers={'Content-Type': 'video/mp4'})
        try:
            with urlopen(request, timeout=600):
                pass
        except (URLError, OSError) as exc:
            raise ProviderError(f'Mux upload PUT failed: {type(exc).__name__}') from None
        done = self._wait(f'/video/v1/uploads/{upload["id"]}', lambda d: d.get('asset_id'))
        asset_id = done['asset_id']
        self._wait(f'/video/v1/assets/{asset_id}', lambda d: d.get('status') == 'ready')
        return Asset(self.name, asset_id)

    def resolve(self, asset: Asset) -> Rendition:
        if asset.provider != self.name:
            raise ProviderError('Unknown asset')
        data = self._call('GET', f'/video/v1/assets/{asset.asset_id}')
        if data.get('status') != 'ready':
            raise ProviderError(f'Mux asset is {data.get("status")}, not ready')
        playback = next((p['id'] for p in data.get('playback_ids', [])
                         if p.get('policy') == 'public'), None)
        if playback is None:
            raise ProviderError('Mux asset has no public playback ID')
        video = next((t for t in data.get('tracks', []) if t.get('type') == 'video'), None)
        if video is None or (video.get('max_width'), video.get('max_height')) != (1280, 720):
            size = video and f'{video.get("max_width")}x{video.get("max_height")}'
            raise UnsupportedMedia(f'Mux video track is {size}, readers need 1280x720')
        # A re-ingest gets a new track ID, so a pinned reader notices it.
        rendition_id = f'{video["id"]}:{video.get("max_frame_rate")}'
        url = f'{self.stream}/{playback}.m3u8?max_resolution=720p'
        return Rendition(asset.asset_id, rendition_id, url, 'hls', self.clock() + RESOLVE_TTL)
