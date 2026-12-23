import http.server
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Optional

import pytest

from streaming_db.dataset import Dataset
from streaming_db.model import (
    CorruptMedia, DatasetBackend, DuplicatePrimaryKey, EncryptedRecord, MissingRecord,
    ModelDatabase, ModelSchema, ModelStore, UnknownVersion, WrongKey, generate_key,
)


@dataclass(frozen=True)
class VideoRecord:
    id: str
    title: str
    duration: int
    published: bool


@contextmanager
def _serve_pinned_version(folder, allowed, missing):
    transfers = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path in allowed:
                status = 200
                body = (folder / self.path.lstrip('/')).read_bytes()
            else:
                status = 404 if self.path in missing else 403
                body = b''
            self.send_response(status)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            transferred = self.wfile.write(body)
            transfers.append((self.path, status, transferred))

    with http.server.HTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/', transfers
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize('mode', ['external', 'embedded', 'hybrid'])
def test_model_crud_and_cold_pinned_http_read(cover, tmp_path, mode):
    folder = tmp_path / 'models'
    dataset = Dataset.create(folder, cover, mode=mode)
    schema = ModelSchema(VideoRecord, 'id', version=1)
    model = ModelStore(schema, DatasetBackend(dataset), key=None)
    other = VideoRecord('a', 'Earlier record', 15, True)
    original = VideoRecord('z', 'Crème brûlée', 80, False)
    updated = replace(original, duration=105, published=True)

    assert model.create(other) == 2
    assert model.create(original) == 3
    assert model.get(original.id) == original
    assert model.update(updated) == 4
    assert model.get(original.id) == updated
    assert model.delete(original.id) == 5

    reopened = ModelStore(schema, DatasetBackend(Dataset.open(folder)), key=None)
    with pytest.raises(MissingRecord):
        reopened.get(original.id)
    assert reopened.get(other.id) == other
    assert reopened.get(original.id, version=3) == original
    assert reopened.get(original.id, version=4) == updated

    catalog = folder / 'catalog.json'
    before_rejected_writes = catalog.read_bytes()
    with pytest.raises(DuplicatePrimaryKey):
        reopened.create(other)
    with pytest.raises(MissingRecord):
        reopened.update(updated)
    with pytest.raises(MissingRecord):
        reopened.delete(original.id)
    assert catalog.read_bytes() == before_rejected_writes
    with pytest.raises(UnknownVersion):
        reopened.get(other.id, version=6)

    pinned = dataset.versions()[2]['path']
    # Two short records fit in one leaf. The first write took the last HLS segment, and the
    # second record sits right before it.
    slots = (0, 2, 16) if mode == 'embedded' else (16,)
    allowed = {'/catalog.json', f'/{pinned}/video.m3u8'}
    allowed.update(f'/{pinned}/seg-{slot:06d}.ts' for slot in slots)
    sidecar = f'/{pinned}/index.json'
    if mode != 'embedded':
        allowed.add(sidecar)
    missing = {sidecar} if mode == 'embedded' else set()

    with _serve_pinned_version(folder, allowed, missing) as (base, transfers):
        remote = ModelStore(schema, DatasetBackend(Dataset.open(base)), key=None)
        assert remote.get(original.id, version=3) == original

    # The embedded dataset may probe for a sidecar before following its in-video index.
    successes = sorted((path, count) for path, status, count in transfers if status == 200)
    assert successes == sorted((path, (folder / path.lstrip('/')).stat().st_size)
                               for path in allowed)
    failures = [(path, status, count) for path, status, count in transfers if status != 200]
    if failures:
        assert mode == 'embedded' and failures == [(sidecar, 404, 0)]
    transferred = sum(count for _, _, count in transfers)
    full_media = sum(part.stat().st_size for part in (folder / pinned).glob('*.ts'))
    assert 0 < transferred < full_media / 2

    (folder / pinned / 'seg-000016.ts').unlink()
    with pytest.raises(CorruptMedia):
        reopened.get(original.id, version=3)


@dataclass(frozen=True)
class Channel:
    id: str
    title: str


@dataclass(frozen=True)
class Episode:
    id: int
    channel: str
    aired: datetime
    rating: Optional[float]
    tags: list[str]


@pytest.mark.parametrize('mode', ['external', 'embedded', 'hybrid'])
def test_two_models_batch_pinned_and_bounded_http_read(cover, tmp_path, mode):
    folder = tmp_path / 'library'
    channels = ModelSchema(Channel, 'id', name='channel')
    episodes = ModelSchema(Episode, 'id', name='ep')
    key = generate_key()
    db = ModelDatabase.open(Dataset.create(folder, cover, mode=mode), [channels, episodes],
                            key=key)
    first = [Channel('news', 'Newsroom'), Channel('arts', 'Arts desk')]
    shows = [Episode(n, 'news', datetime(2026, 12, n, tzinfo=timezone.utc), n / 4,
                     [f't{n}', 'daily']) for n in range(1, 6)]
    with db.session() as session:
        for record in first + shows:
            session.create(record)
    assert session.version == 2
    assert db.backend.dataset.versions()[1]['records'] == 7

    with db.session() as session:
        session.update(Channel('news', 'Newsroom Live'))
        session.delete(Episode, 1)
        session.create(Episode(6, 'arts', datetime(2026, 12, 6), None, []))
    assert session.version == 3

    reopened = ModelDatabase.open(folder, [channels, episodes], key=key)
    assert reopened.store(Channel).keys() == ['arts', 'news']
    assert reopened.store(Episode).keys() == [2, 3, 4, 5, 6]
    assert reopened.store(Channel).get('news').title == 'Newsroom Live'
    assert reopened.store(Channel).get('news', version=2) == first[0]
    assert reopened.store(Episode).get(1, version=2) == shows[0]
    with pytest.raises(MissingRecord):
        reopened.store(Episode).get(1)
    # The video holds only ciphertext: no key or a wrong key cannot read a record.
    with pytest.raises(EncryptedRecord):
        ModelDatabase.open(folder, [channels, episodes], key=None).store(Channel).get('news')
    with pytest.raises(WrongKey):
        ModelDatabase.open(folder, [channels, episodes],
                           key=generate_key()).store(Channel).get('news')

    catalog = folder / 'catalog.json'
    before = catalog.read_bytes()
    with pytest.raises(DuplicatePrimaryKey):
        with reopened.session() as session:
            session.put(Channel('sport', 'Sport'))
            session.create(Episode(2, 'news', datetime(2026, 1, 1), None, []))
    assert catalog.read_bytes() == before

    served = {'/' + path.relative_to(folder).as_posix()
              for path in folder.rglob('*') if path.is_file()}
    pinned = db.backend.dataset.versions()[1]['path']
    with _serve_pinned_version(folder, served, set()) as (base, transfers):
        remote = ModelDatabase.open(base, [channels, episodes], key=key)
        assert remote.store(Episode).get(1, version=2) == shows[0]
        with pytest.raises(PermissionError):
            remote.store(Channel).create(Channel('x', 'x'))
    assert all(path.startswith(('/catalog.json', f'/{pinned}/')) for path, _, _ in transfers)
    segments = [count for path, status, count in transfers
                if path.endswith('.ts') and status == 200]
    full_media = sum(part.stat().st_size for part in (folder / pinned).glob('*.ts'))
    # A cold pinned get reads the catalog, one playlist, and a few index/data segments.
    assert 0 < len(segments) <= 4
    assert sum(count for _, _, count in transfers) < full_media / 2
