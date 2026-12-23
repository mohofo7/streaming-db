import functools
import hashlib
import http.server
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import pytest

from streaming_db.dataset import CatalogError, Dataset, StaleHead, VersionedStore, WriterBusy
from streaming_db.store import VideoStore


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def _catalog(path):
    return json.loads((Path(path) / 'catalog.json').read_bytes())


def _write_catalog(path, catalog):
    value = dict(catalog)
    value.pop('checksum', None)
    value['checksum'] = hashlib.sha256(_canonical(value)).hexdigest()
    (Path(path) / 'catalog.json').write_bytes(_canonical(value))


def _version(path, number):
    return next(row for row in _catalog(path)['versions'] if row['version'] == number)


def _snapshot_hashes(path):
    result = {}
    for row in _catalog(path)['versions']:
        if row['path'] is None:
            continue
        folder = Path(path) / row['path']
        result[row['path']] = {
            item.relative_to(folder).as_posix(): hashlib.sha256(item.read_bytes()).hexdigest()
            for item in folder.rglob('*') if item.is_file()
        }
    return result


def _remember_snapshots(known, path):
    current = _snapshot_hashes(path)
    assert all(current[snapshot] == contents for snapshot, contents in known.items())
    known.update({snapshot: contents for snapshot, contents in current.items()
                  if snapshot not in known})


@contextmanager
def _serve_dataset(path, forbidden=()):
    requests = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            request_path = urlsplit(self.path).path
            requests.append(request_path)
            if any(request_path.startswith(prefix) for prefix in forbidden):
                self.send_error(403, 'Pinned snapshot only')
                return
            super().do_GET()

    server = http.server.ThreadingHTTPServer(
        ('127.0.0.1', 0),
        functools.partial(Handler, directory=str(Path(path).parent)),
    )
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f'http://127.0.0.1:{server.server_port}/{Path(path).name}/'
    try:
        yield base, requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


@pytest.mark.parametrize('mode', ['external', 'embedded', 'hybrid'])
def test_dataset_crud_pinning_rollback_and_snapshot_immutability(cover, tmp_path, mode):
    folder = tmp_path / 'dataset'
    original_cover = hashlib.sha256(cover.read_bytes()).hexdigest()
    dataset = Dataset.create(folder, cover, {'a': b'alpha', 'm': b'middle', 'z': b'last'},
                             mode=mode)
    assert dataset.head == 1
    assert len(dataset.dataset_id) == 32
    assert _catalog(folder)['cover']['sha256'] == original_cover
    assert hashlib.sha256((folder / _catalog(folder)['cover']['path']).read_bytes()).hexdigest() \
        == original_cover
    assert b'alpha' not in (folder / 'catalog.json').read_bytes()
    immutable = _snapshot_hashes(folder)

    started = time.monotonic()
    assert dataset.update('a', b'ALPHA') == 2
    update_seconds = time.monotonic() - started
    print(f'UPDATE_WALL_TIME_SECONDS={update_seconds:.3f}')
    _remember_snapshots(immutable, folder)
    assert dataset.create_record('c', b'charlie') == 3
    _remember_snapshots(immutable, folder)
    assert dataset.delete('m') == 4
    _remember_snapshots(immutable, folder)
    assert dataset.apply({'z': b'LAST', 'c': b'new'}, ['a']) == 5
    _remember_snapshots(immutable, folder)

    assert dataset.get('a', version=1) == b'alpha'
    assert dataset.get('m', version=1) == b'middle'
    assert dataset.get('a', version=2) == b'ALPHA'
    assert dataset.get('c', version=3) == b'charlie'
    assert dataset.get('m', version=3) == b'middle'
    with pytest.raises(KeyError):
        dataset.get('m', version=4)
    with pytest.raises(KeyError):
        dataset.get('a')
    assert dataset.get('c') == b'new'
    assert dataset.get('z') == b'LAST'
    assert dataset.keys(version=1) == ['a', 'm', 'z']
    assert dataset.keys(version=4) == ['a', 'c', 'z']
    assert dataset.keys() == ['c', 'z']
    assert _snapshot_hashes(folder) == immutable

    snapshot_count = len(list((folder / 'snapshots').iterdir()))
    assert dataset.rollback(1) == 6
    assert dataset.get('a') == b'alpha'
    assert dataset.get('m') == b'middle'
    assert dataset.get('z') == b'last'
    assert _version(folder, 6)['path'] == _version(folder, 1)['path']
    assert len(list((folder / 'snapshots').iterdir())) == snapshot_count
    assert all(_snapshot_hashes(folder)[path] == value for path, value in immutable.items())


def test_empty_versions_do_no_media_reads_and_can_be_repopulated(cover, tmp_path, monkeypatch):
    initially_empty = Dataset.create(tmp_path / 'initially-empty', cover, {})
    assert initially_empty.head == 1
    assert _version(tmp_path / 'initially-empty', 1)['path'] is None

    folder = tmp_path / 'empty-dataset'
    dataset = Dataset.create(folder, cover, {'only': b'value'})
    dataset.delete('only')
    assert dataset.head == 2
    assert dataset.keys() == []

    original_store = VideoStore

    def forbidden_store(*args, **kwargs):
        raise AssertionError('empty version must not open media')

    monkeypatch.setattr('streaming_db.dataset.VideoStore', forbidden_store)
    with pytest.raises(KeyError):
        dataset.get('only')
    with pytest.raises(KeyError):
        initially_empty.get('missing')
    monkeypatch.setattr('streaming_db.dataset.VideoStore', original_store)
    assert dataset.create_record('again', b'new value') == 3
    assert dataset.get('again') == b'new value'


@pytest.mark.parametrize('mode', ['embedded', 'hybrid'])
def test_http_pinned_get_never_reads_another_snapshot(cover, tmp_path, mode):
    folder = tmp_path / 'dataset'
    Dataset.create(folder, cover, {'a': b'alpha', 'm': b'middle', 'z': b'last'}, mode=mode)
    dataset = Dataset.open(folder)
    dataset.update('a', b'new alpha')
    pinned = _version(folder, 1)
    newer = _version(folder, 2)
    forbidden = (f'/dataset/{newer["path"]}/',)

    local_reader = VideoStore(
        folder / pinned['path'] / 'video.m3u8',
        mode='hybrid',
        expected=(bytes.fromhex(pinned['snapshot']), bytes.fromhex(pinned['root_digest'])),
    )
    assert local_reader.get('z') == b'last'
    required_segments = {
        f'/dataset/{pinned["path"]}/seg-{slot:06d}.ts'
        for slot in local_reader.stats.segment_slots
    }
    expected_paths = {
        '/dataset/catalog.json',
        f'/dataset/{pinned["path"]}/video.m3u8',
        f'/dataset/{pinned["path"]}/index.json',
        *required_segments,
    }
    with _serve_dataset(folder, forbidden) as (base, requests):
        remote = Dataset.open(base)
        assert remote.get('z', version=1) == b'last'
        assert set(requests) == expected_paths
        assert not any(path.startswith(forbidden[0]) for path in requests)


def test_pinned_embedded_video_is_readable_without_catalog(cover, tmp_path):
    folder = tmp_path / 'dataset'
    dataset = Dataset.create(folder, cover, {'a': b'alpha'}, mode='embedded')
    pinned = _version(folder, 1)
    (folder / 'catalog.json').unlink()
    assert VideoStore(folder / pinned['path'] / 'video.m3u8', mode='embedded').get('a') == b'alpha'
    assert dataset.head == 1


@pytest.mark.parametrize('corruption', ['missing', 'json', 'checksum', 'version', 'path'])
def test_catalog_corruption_raises_catalog_error(cover, tmp_path, corruption):
    folder = tmp_path / f'dataset-{corruption}'
    Dataset.create(folder, cover, {'a': b'alpha'})
    catalog_path = folder / 'catalog.json'
    if corruption == 'missing':
        catalog_path.unlink()
    elif corruption == 'json':
        catalog_path.write_bytes(b'{')
    elif corruption == 'checksum':
        data = _catalog(folder)
        data['head'] = 2
        catalog_path.write_bytes(_canonical(data))
    elif corruption == 'version':
        data = _catalog(folder)
        data['version'] = 77
        _write_catalog(folder, data)
    else:
        data = _catalog(folder)
        data['versions'][0]['path'] = '../outside'
        _write_catalog(folder, data)
    with pytest.raises(CatalogError):
        Dataset.open(folder)


def test_catalog_snapshot_identity_mismatch_is_stale_catalog(cover, tmp_path):
    folder = tmp_path / 'dataset'
    Dataset.create(folder, cover, {'a': b'alpha'}, mode='embedded')
    data = _catalog(folder)
    data['versions'][0]['snapshot'] = '0' * 32
    _write_catalog(folder, data)
    dataset = Dataset.open(folder)
    with pytest.raises(CatalogError, match='stale catalog'):
        dataset.get('a')


def test_writer_lock_stale_head_and_invalid_changes(cover, tmp_path):
    folder = tmp_path / 'dataset'
    dataset = Dataset.create(folder, cover, {'a': b'alpha'})
    lock = folder / '.writer.lock'
    lock.write_text(str(os.getpid()))
    with pytest.raises(WriterBusy):
        dataset.apply({'b': b'beta'})
    lock.unlink()
    with pytest.raises(StaleHead):
        dataset.apply({'b': b'beta'}, expected_head=2)
    with pytest.raises(ValueError):
        dataset.apply()
    with pytest.raises(ValueError):
        dataset.apply({'a': b'new'}, ['a'])
    with pytest.raises(ValueError):
        dataset.create_record('a', b'new')
    with pytest.raises(KeyError):
        dataset.update('missing', b'new')
    with pytest.raises(KeyError):
        dataset.delete('missing')
    assert dataset.head == 1


def test_encode_failure_does_not_publish_or_advance_head(cover, tmp_path, monkeypatch):
    from streaming_db import media, store

    folder = tmp_path / 'dataset'
    dataset = Dataset.create(folder, cover, {'a': b'alpha'})
    original_catalog = (folder / 'catalog.json').read_bytes()

    def fail_encode(*args, **kwargs):
        raise RuntimeError('injected encode failure')

    monkeypatch.setattr(store, 'encode_media', fail_encode)
    monkeypatch.setattr(media, 'encode_media', fail_encode)  # used by incremental writes
    with pytest.raises(RuntimeError, match='injected encode failure'):
        dataset.update('a', b'changed')
    assert dataset.head == 1
    assert (folder / 'catalog.json').read_bytes() == original_catalog
    assert dataset.get('a') == b'alpha'
    assert dataset.orphans() == []


def test_readback_mismatch_leaves_unpublished_snapshot_as_orphan(
        cover, tmp_path, monkeypatch):
    folder = tmp_path / 'dataset'
    dataset = Dataset.create(folder, cover, {'a': b'alpha'})
    original_catalog = (folder / 'catalog.json').read_bytes()
    original_get = VideoStore.get

    def wrong_readback(reader, key):
        if '/v000002-' in str(reader.source.manifest):
            return b'wrong'
        return original_get(reader, key)

    monkeypatch.setattr(VideoStore, 'get', wrong_readback)
    with pytest.raises(CatalogError, match='readback'):
        dataset.update('a', b'changed')
    assert dataset.head == 1
    assert (folder / 'catalog.json').read_bytes() == original_catalog
    assert dataset.get('a') == b'alpha'
    assert len(dataset.orphans()) == 1


def test_catalog_replace_failure_preserves_head_and_reports_orphan(
        cover, tmp_path, monkeypatch):
    from streaming_db import dataset as dataset_module

    folder = tmp_path / 'dataset'
    dataset = Dataset.create(folder, cover, {'a': b'alpha'})
    original_catalog = (folder / 'catalog.json').read_bytes()
    original_replace = os.replace

    def fail_catalog_replace(source, target):
        if Path(target) == folder / 'catalog.json':
            raise OSError('injected catalog replace failure')
        return original_replace(source, target)

    monkeypatch.setattr(dataset_module.os, 'replace', fail_catalog_replace)
    with pytest.raises(OSError, match='catalog replace'):
        dataset.update('a', b'changed')
    assert dataset.head == 1
    assert (folder / 'catalog.json').read_bytes() == original_catalog
    assert dataset.get('a') == b'alpha'
    assert len(dataset.orphans()) == 1
    assert not list(folder.glob('catalog.json.tmp-*'))


def test_url_datasets_are_read_only(cover, tmp_path):
    folder = tmp_path / 'dataset'
    Dataset.create(folder, cover, {'a': b'alpha'})
    with _serve_dataset(folder) as (base, _):
        dataset = Dataset.open(base)
        assert dataset.get('a') == b'alpha'
        with pytest.raises(PermissionError):
            dataset.apply({'a': b'changed'})


def test_versioned_store_is_a_protocol_only():
    assert issubclass(VersionedStore, Protocol)
    for name in ('head', 'versions', 'get', 'keys', 'apply', 'create_record',
                 'update', 'delete', 'rollback'):
        assert name in VersionedStore.__dict__
