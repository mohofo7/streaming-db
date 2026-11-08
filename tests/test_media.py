import pytest

from streaming_db.media import HLSSource, MediaError, UnsupportedRandomAccess


def playlist(*lines):
    return '\n'.join(['#EXTM3U', '#EXT-X-TARGETDURATION:1', *lines, '#EXT-X-ENDLIST'])


def test_vod_manifest_is_timed_not_a_database_index(tmp_path):
    path = tmp_path / 'video.m3u8'
    path.write_text(playlist('#EXTINF:1.000,', 'seg-000000.ts',
                             '#EXTINF:1.000,', 'seg-000001.ts'))
    source = HLSSource(path)
    assert len(source.segments) == 2
    assert source.stats.bytes_received == path.stat().st_size


@pytest.mark.parametrize('text', [
    '#EXTM3U\n#EXTINF:1,\na.ts',
    playlist('#EXTINF:1,', 'https://example.com/a.ts'),
    playlist('#EXTINF:1,', '../a.ts'),
    playlist('#EXTINF:1,', 'file:///etc/passwd'),
    playlist('#EXTINF:2,', 'a.ts'),
    playlist('#EXT-X-KEY:METHOD=AES-128,URI="key"', '#EXTINF:1,', 'a.ts'),
    playlist('#EXT-X-STREAM-INF:BANDWIDTH=1000', 'a.m3u8'),
    playlist('#EXTINF:1,', 'a.ts', '#EXT-X-DISCONTINUITY', '#EXTINF:1,', 'b.ts'),
])
def test_unsupported_or_unsafe_manifest_is_rejected(tmp_path, text):
    path = tmp_path / 'bad.m3u8'
    path.write_text(text)
    with pytest.raises((MediaError, UnsupportedRandomAccess)):
        HLSSource(path)


def test_missing_file_and_symlink_escape_are_rejected(tmp_path):
    path = tmp_path / 'video.m3u8'
    path.write_text(playlist('#EXTINF:1,', 'a.ts'))
    source = HLSSource(path)
    with pytest.raises(MediaError):
        source.packet(0)
    (tmp_path / 'a.ts').symlink_to('/etc/passwd')
    with pytest.raises(MediaError):
        source.packet(0)


def test_request_budget_allows_bounded_fallback_for_max_size_record(tmp_path):
    path = tmp_path / 'video.m3u8'
    path.write_text(playlist('#EXTINF:1,', 'a.ts'))
    (tmp_path / 'a.ts').write_bytes(b'x')
    source = HLSSource(path)
    source.begin_read()
    # Two attempts of a 25-window record plus index/identity reads fit, not an unbounded scan.
    for _ in range(64):
        assert source.fetch(str(tmp_path / 'a.ts'), 10) == b'x'
    with pytest.raises(MediaError):
        source.fetch(str(tmp_path / 'a.ts'), 10)
