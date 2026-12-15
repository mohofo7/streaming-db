"""Local mock platform: serves uploaded folders over HTTP with signed, expiring URLs.

The token sits in the path (``/s/<expires>/<signature>/<asset>/<file>``) so relative
segment URLs keep it. Tests can expire URLs, swap renditions and change what the
platform reports, to drive every ``ProviderError`` case without a real provider.
"""
import functools
import hashlib
import hmac
import http.server
import os
import secrets
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .base import Asset, ProviderAuthError, ProviderError, Rendition

CREDENTIAL_ENV = 'STREAMING_DB_MOCK_API_KEY'


class MockPlatform:
    """The platform side: storage, signing secret, HTTP server and its clock."""

    def __init__(self, api_key: str, ttl: float = 300.0):
        self._api_key = api_key
        self._secret = secrets.token_bytes(32)
        self.ttl = ttl
        self.now = time.time  # tests replace this to move platform time
        self.media: dict[str, str] = {}
        self.seekable: dict[str, bool] = {}
        self.renditions: dict[str, tuple[str, Path]] = {}
        self._root = Path(tempfile.mkdtemp(prefix='mock-platform-'))
        handler = functools.partial(_Handler, platform=self)
        self._server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base = f'http://127.0.0.1:{self._server.server_port}'

    def __repr__(self):
        return f'MockPlatform({self.base})'

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        shutil.rmtree(self._root, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def authorize(self, credential: str | None):
        if credential is None or not hmac.compare_digest(credential, self._api_key):
            raise ProviderAuthError('Mock platform rejected the credential')

    def store(self, asset_id: str, folder: str | Path, media: str = 'hls-ts'):
        """Store ``folder`` as the asset's current rendition, replacing any older one."""
        rendition_id = uuid.uuid4().hex
        target = self._root / asset_id / rendition_id
        shutil.copytree(folder, target)
        self.renditions[asset_id] = (rendition_id, target)
        self.media[asset_id] = media
        self.seekable.setdefault(asset_id, True)
        return rendition_id

    def sign(self, asset_id: str, expires: int) -> str:
        message = f'{expires}/{asset_id}'.encode()
        return hmac.new(self._secret, message, hashlib.sha256).hexdigest()

    def entry(self, asset_id: str) -> str:
        folder = self.renditions[asset_id][1]
        return 'catalog.json' if (folder / 'catalog.json').exists() else 'video.m3u8'


class _Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, platform: MockPlatform, **kwargs):
        self.platform = platform
        super().__init__(*args, **kwargs)

    def log_message(self, *args):
        pass

    def translate_path(self, path):
        return self._target or '/nonexistent'

    def do_GET(self):
        self._target = None
        parts = unquote(urlsplit(self.path).path).split('/')
        # ['', 's', expires, signature, asset, *file]
        if len(parts) < 6 or parts[1] != 's' or not parts[2].isdigit():
            return self.send_error(404)
        expires, signature, asset_id, rest = int(parts[2]), parts[3], parts[4], parts[5:]
        if not hmac.compare_digest(signature, self.platform.sign(asset_id, expires)):
            return self.send_error(403, 'Bad signature')
        if self.platform.now() >= expires:
            return self.send_error(410, 'URL expired')
        if asset_id not in self.platform.renditions or any(p in ('', '.', '..') for p in rest):
            return self.send_error(404)
        folder = self.platform.renditions[asset_id][1]
        self._target = str(folder.joinpath(*rest))
        return super().do_GET()


class MockProvider:
    """The client side: implements ``Provider`` against a ``MockPlatform``.

    The credential is read from ``credential_env`` on every call and is never stored,
    logged or put in a message.
    """
    name = 'mock'

    def __init__(self, platform: MockPlatform, credential_env: str = CREDENTIAL_ENV):
        self.platform, self.credential_env = platform, credential_env

    def _authorize(self):
        credential = os.environ.get(self.credential_env)
        if not credential:
            raise ProviderAuthError(f'Set ${self.credential_env} to use the mock provider')
        self.platform.authorize(credential)

    def upload(self, path: str | Path) -> Asset:
        self._authorize()
        folder = Path(path)
        if folder.name == 'video.m3u8':
            folder = folder.parent
        if not folder.is_dir():
            raise ProviderError('Upload a snapshot or dataset folder')
        asset_id = uuid.uuid4().hex
        self.platform.store(asset_id, folder)
        return Asset(self.name, asset_id)

    def resolve(self, asset: Asset) -> Rendition:
        self._authorize()
        if asset.provider != self.name or asset.asset_id not in self.platform.renditions:
            raise ProviderError('Unknown asset')
        rendition_id = self.platform.renditions[asset.asset_id][0]
        expires = int(self.platform.now() + self.platform.ttl)
        signature = self.platform.sign(asset.asset_id, expires)
        url = (f'{self.platform.base}/s/{expires}/{signature}/{asset.asset_id}/'
               f'{self.platform.entry(asset.asset_id)}')
        return Rendition(asset.asset_id, rendition_id, url, self.platform.media[asset.asset_id],
                         float(expires), self.platform.seekable[asset.asset_id])
