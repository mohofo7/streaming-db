"""Provider-neutral contract: an authorized asset ID becomes a transport URL.

Record, index and dataset code never sees a provider. A provider only answers
``upload(path) -> Asset`` and ``resolve(asset) -> Rendition``; ``ProviderStore``
and ``open_dataset`` check the rendition and hand its URL to the existing readers.
"""
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError

from ..dataset import Dataset
from ..media import MediaError
from ..packet import IntegrityError
from ..store import VideoStore

# Renditions the existing bounded readers can seek in.
SUPPORTED_MEDIA = ('hls-ts', 'hls', 'dash', 'mp4')
# Treat a URL this close to expiry as expired, so a read never starts on a dying URL.
EXPIRY_SKEW_SECONDS = 5.0


class ProviderError(MediaError):
    """A provider could not produce a usable transport URL."""


class ProviderAuthError(ProviderError):
    """Credentials are missing or rejected; the message never contains them."""


class URLExpired(ProviderError):
    """The signed transport URL is past its expiry."""


class RenditionChanged(ProviderError):
    """The provider now serves a different rendition than the one pinned."""


class UnsupportedMedia(ProviderError):
    """The rendition's media format is outside what the readers support."""


class NoSeek(ProviderError):
    """The rendition cannot be read at random positions."""


@dataclass(frozen=True)
class Asset:
    provider: str
    asset_id: str


@dataclass(frozen=True)
class Rendition:
    """One playable form of an asset at one moment.

    ``url`` is the HLS manifest, MP4 file or dataset ``catalog.json``. Any token must
    sit in the URL path, because relative segment URLs drop the query string.
    ``hosts`` names the provider's own CDN hosts (exact, or ``.suffix``) that the
    manifest may point playlists and segments at; the reader rejects any other origin.
    """
    asset_id: str
    rendition_id: str
    url: str
    media: str
    expires_at: float
    seekable: bool = True
    hosts: tuple[str, ...] = ()


class Provider(Protocol):
    name: str

    def upload(self, path: str | Path) -> Asset: ...

    def resolve(self, asset: Asset) -> Rendition: ...


@contextmanager
def as_mp4(path: str | Path, lossless: bool = False) -> Iterator[Path]:
    """An MP4 as is, or a snapshot folder/``video.m3u8`` remuxed to one MP4 without re-encode.

    ``lossless=True`` re-encodes with x264 at quantiser 0 instead: the decoded pixels stay
    identical, but the bitrate is far above any platform cap, so a platform that would
    stream-copy a normal upload (PeerTube does) has to run its own encoder."""
    path = Path(path)
    if path.suffix == '.mp4' and not lossless:
        yield path
        return
    source = path / 'video.m3u8' if path.is_dir() else path
    if not source.is_file() or source.name != 'video.m3u8' and source.suffix != '.mp4':
        raise ProviderError('Upload an MP4 or a snapshot folder')
    codec = ['-c:v', 'libx264', '-qp', '0', '-preset', 'ultrafast', '-an'] if lossless \
        else ['-c', 'copy']
    with tempfile.TemporaryDirectory(prefix='provider-upload-') as scratch:
        video = Path(scratch) / 'snapshot.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-i', str(source), *codec,
                        '-movflags', '+faststart', str(video)], check=True, timeout=600)
        yield video


def _checked(rendition: Rendition, pinned: str | None, now: float) -> Rendition:
    if pinned is not None and rendition.rendition_id != pinned:
        raise RenditionChanged('Provider serves a different rendition than the pinned one')
    if rendition.media not in SUPPORTED_MEDIA:
        raise UnsupportedMedia(f'Unsupported rendition media: {rendition.media}')
    if not rendition.seekable:
        raise NoSeek('Rendition does not allow random access')
    if now >= rendition.expires_at - EXPIRY_SKEW_SECONDS:
        raise URLExpired('Provider returned an already expired URL')
    return rendition


def _http_status(exc: BaseException) -> int | None:
    while exc is not None:
        if isinstance(exc, HTTPError):
            return exc.code
        exc = exc.__cause__ or exc.__context__
    return None


def _translate(exc: BaseException) -> ProviderError | None:
    status = _http_status(exc)
    if status == 410:
        return URLExpired('Transport URL expired during read')
    if status in (401, 403):
        return ProviderAuthError('Transport URL was rejected')
    return None


class ProviderStore:
    """A ``VideoStore`` over a provider asset, re-resolving an expired URL at most once.

    ``sidecar`` is a local or HTTP ``index.json`` for platforms that host only the video.
    The first rendition seen is pinned unless ``rendition_id`` is given; a later
    resolve that returns another rendition raises ``RenditionChanged``.
    """

    def __init__(self, provider: Provider, asset: Asset, rendition_id: str | None = None,
                 mode: str = 'hybrid', expected: tuple[bytes, bytes] | None = None,
                 clock: Callable[[], float] = time.time, sidecar: str | Path | None = None):
        self.provider, self.asset, self.sidecar = provider, asset, sidecar
        self.rendition_id = rendition_id
        self.mode, self.expected, self.clock = mode, expected, clock
        self.rendition: Rendition | None = None
        self._store: VideoStore | None = None

    def _open(self):
        rendition = _checked(self.provider.resolve(self.asset), self.rendition_id, self.clock())
        self.rendition_id = rendition.rendition_id
        try:
            store = VideoStore(rendition.url, sidecar=self.sidecar, mode=self.mode,
                               expected=self.expected, hosts=rendition.hosts)
        except IntegrityError as exc:
            raise (_translate(exc) or exc) from exc
        self.rendition, self._store = rendition, store

    def get(self, key: str) -> bytes:
        for attempt in (1, 2):
            try:
                if (self._store is None
                        or self.clock() >= self.rendition.expires_at - EXPIRY_SKEW_SECONDS):
                    self._open()
                try:
                    return self._store.get(key)
                except ProviderError:
                    raise
                except IntegrityError as exc:
                    raise (_translate(exc) or exc) from exc
            except URLExpired:
                if attempt == 2:
                    raise
                self._store = None  # one fresh resolve, then give up
        raise AssertionError('unreachable')


def open_dataset(provider: Provider, asset: Asset, rendition_id: str | None = None,
                 clock: Callable[[], float] = time.time) -> Dataset:
    """Open a dataset folder the provider hosts; its URL must point at ``catalog.json``.

    shortcut: no refresh once open, so reads must finish before the URL expires;
    add re-resolve like ``ProviderStore`` when real adapters land (Phase 7).
    """
    rendition = _checked(provider.resolve(asset), rendition_id, clock())
    try:
        return Dataset.open(rendition.url)
    except IntegrityError as exc:
        raise (_translate(exc) or exc) from exc
