import shutil

import pytest

from scripts import read_scaling as rs
from scripts.provider_survival import make_cover
from streaming_db.index import CapacityExceeded, build_snapshot
from streaming_db.media import ReadStats
from streaming_db.store import VideoStore

needs_ffmpeg = pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='ffmpeg absent')


def test_records_for_deterministic():
    records = rs.records_for(5)
    assert records == rs.records_for(5)
    assert len(records) == 5
    assert all(len(v) == 32 for v in records.values())


def test_max_records_monotonic():
    n = rs.max_records(10, 'hybrid')
    assert n <= rs.max_records(20, 'hybrid')
    with pytest.raises(CapacityExceeded):
        build_snapshot(rs.records_for(n + 1), 10, 'hybrid')


@pytest.fixture(scope='module')
def cover10(tmp_path_factory):
    path = tmp_path_factory.mktemp('cover10') / 'cover.mp4'
    make_cover('testsrc', 4, path, seconds=10)
    return path


def point(cover, tmp_path, transport='hls'):
    return rs.run_point(cover, 10, 4, 'hybrid', transport, tmp_path, 3, 0)


@needs_ffmpeg
@pytest.mark.parametrize('transport', ['hls', 'mp4'])
def test_run_point_small(cover10, tmp_path, transport):
    result = point(cover10, tmp_path, transport)
    assert result['status'] == 'passed'
    assert len(result['lookups']) == 3
    for lookup in result['lookups']:
        assert lookup['exact']
        assert 0 < lookup['bytes'] < result['media_bytes']


@needs_ffmpeg
def test_run_point_wrong_value_fails(cover10, tmp_path, monkeypatch):
    monkeypatch.setattr(VideoStore, 'get', lambda self, key: b'x')
    result = point(cover10, tmp_path)
    assert result['status'] == 'failed'
    assert all(lookup['exact'] is False for lookup in result['lookups'])


@needs_ffmpeg
def test_run_point_scan_fails(cover10, tmp_path, monkeypatch):
    real = VideoStore.get

    def scanning(self, key):
        value = real(self, key)
        self.stats.segment_slots.append(4)  # slot 4 is unoccupied for 4 records in 10 slots
        return value
    monkeypatch.setattr(VideoStore, 'get', scanning)
    result = point(cover10, tmp_path)
    assert result['status'] == 'failed'
    assert all(lookup['status'] == 'failed' for lookup in result['lookups'])
