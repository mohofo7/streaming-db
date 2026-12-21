import shutil
import struct
import subprocess

import pytest

from streaming_db.media import HLSSource, MediaError, UnsupportedRandomAccess, _BoundedSource
from streaming_db.segmented import DASHSource, HLSPlaylistSource
from streaming_db.store import VideoStore, encode
from tests.test_mp4 import serve

RECORDS = {'a': b'alpha', 'm': b'middle', 'z': b'last'}


def _sidx_mpd(folder):
    """Hand-written on-demand MPD (SegmentBase + sidx) for a global-sidx fragmented MP4."""
    raw = (folder / 'video.mp4').read_bytes()
    offset = 0
    while True:
        size, kind = struct.unpack_from('>I4s', raw, offset)
        if kind == b'sidx':
            break
        offset += size
    (folder / 'video.mpd').write_text(f'''<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT18S">
 <Period>
  <AdaptationSet contentType="video" mimeType="video/mp4">
   <Representation id="low" bandwidth="900000" width="640" height="360">
    <BaseURL>low.mp4</BaseURL><SegmentBase indexRange="0-1"/>
   </Representation>
   <Representation id="hd" bandwidth="500000" width="1280" height="720">
    <BaseURL>video.mp4</BaseURL>
    <SegmentBase indexRange="{offset}-{offset + size - 1}">
     <Initialization range="0-{offset - 1}"/>
    </SegmentBase>
   </Representation>
  </AdaptationSet>
 </Period>
</MPD>
''')


H264 = ['-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '16', '-sc_threshold', '0']
FMP4_HLS = ['-f', 'hls', '-hls_segment_type', 'fmp4', '-hls_playlist_type', 'vod']

# name -> (ffmpeg output args, manifest); every variant has GOPs that do not line up with
# the one-second windows the records were written into.
VARIANTS = {
    'hls-fmp4-4s-bframes': ([*H264, '-g', '10', '-bf', '2', *FMP4_HLS, '-hls_time', '4',
                             'video.m3u8'], 'video.m3u8'),
    'hls-fmp4-open-gop': ([*H264, '-x264-params', 'keyint=10:open-gop=1:bframes=3',
                           *FMP4_HLS, '-hls_time', '4', 'video.m3u8'], 'video.m3u8'),
    'hls-ts-cut-between-keyframes': ([*H264, '-g', '6', '-bf', '0', '-f', 'segment',
                                      '-segment_time', '1.25', '-break_non_keyframes', '1',
                                      '-segment_list', 'video.m3u8', '-segment_list_type',
                                      'm3u8', 's%03d.ts'], 'video.m3u8'),
    'hls-byterange': ([*H264, '-g', '6', *FMP4_HLS, '-hls_time', '3', '-hls_flags',
                       'single_file', 'video.m3u8'], 'video.m3u8'),
    'hls-master': ([*H264, '-g', '6', *FMP4_HLS, '-hls_time', '3', 'hd.m3u8'], 'master.m3u8'),
    'hls-hevc': (['-c:v', 'libx265', '-preset', 'ultrafast', '-crf', '14', '-tag:v', 'hvc1',
                  '-x265-params', 'keyint=6:log-level=error', *FMP4_HLS, '-hls_time', '3',
                  'video.m3u8'], 'video.m3u8'),
    'hls-av1': (['-c:v', 'libsvtav1', '-preset', '12', '-crf', '25', '-g', '8',
                 '-svtav1-params', 'lp=2', *FMP4_HLS, '-hls_time', '2', 'video.m3u8'],
                'video.m3u8'),
    'dash-timeline': ([*H264, '-g', '6', '-f', 'dash', '-seg_duration', '3', 'video.mpd'],
                      'video.mpd'),
    'dash-vp9': (['-c:v', 'libvpx-vp9', '-crf', '20', '-b:v', '0', '-g', '6', '-deadline',
                  'realtime', '-cpu-used', '8', '-f', 'dash', '-dash_segment_type', 'mp4',
                  '-seg_duration', '2', 'video.mpd'], 'video.mpd'),
    'dash-segment-list': ([*H264, '-g', '6', '-f', 'dash', '-seg_duration', '3',
                           '-single_file', '1', 'video.mpd'], 'video.mpd'),
    'dash-sidx': ([*H264, '-g', '6', '-movflags',
                   '+frag_keyframe+empty_moov+default_base_moof+global_sidx', 'video.mp4'],
                  'video.mpd'),
}


@pytest.fixture(scope='module')
def renditions(cover, tmp_path_factory):
    root = tmp_path_factory.mktemp('renditions')
    snapshot = root / 'snapshot'
    encode(cover, RECORDS, snapshot)
    return root, snapshot


def _rendition(renditions, name):
    root, snapshot = renditions
    folder = root / name
    if not folder.exists():
        folder.mkdir()
        args, _ = VARIANTS[name]
        subprocess.run(['ffmpeg', '-v', 'error', '-i', snapshot / 'video.m3u8', '-an', *args],
                       check=True, timeout=120, cwd=folder)
        shutil.copy(snapshot / 'index.json', folder / 'index.json')
        if name == 'hls-master':
            (folder / 'master.m3u8').write_text(
                '#EXTM3U\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=9000000,RESOLUTION=640x360\nlow.m3u8\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\nhd.m3u8\n')
        if name == 'dash-sidx':
            _sidx_mpd(folder)
    return folder, VARIANTS[name][1]


def _media_paths(folder):
    return {'/' + p.name for p in folder.iterdir()
            if p.suffix in ('.ts', '.m4s', '.mp4') and not p.name.startswith('init')}


@pytest.mark.parametrize('name', VARIANTS)
@pytest.mark.parametrize('mode', ['hybrid', 'embedded'])
def test_last_record_reads_only_needed_segments(renditions, name, mode):
    folder, manifest = _rendition(renditions, name)
    with serve(folder) as (url, state):
        store = VideoStore(f'{url}/{manifest}', mode=mode)
        assert store.get('z') == b'last'
        source = store.source.inner
        assert isinstance(source, (HLSPlaylistSource, DASHSource))
        fetched = {t['path'] for t in state['transfers']} & _media_paths(folder)
        # Only segments that overlap a read window, or a few before it for keyframe preroll.
        allowed = set()
        for slot in source.stats.segment_slots:
            covering = [i for i, s in enumerate(source.segments)
                        if s.start < slot + 1 and s.start + s.duration > slot]
            for index in range(max(0, covering[0] - 3), covering[-1] + 1):
                allowed.add(source.segments[index].url.rsplit('/', 1)[1])
        assert fetched <= {'/' + name for name in allowed}
        media_bytes = sum(t['bytes'] for t in state['transfers'] if t['path'] in fetched)
        total_bytes = sum((folder / path[1:]).stat().st_size for path in _media_paths(folder))
        assert media_bytes < total_bytes  # never the whole rendition
    # A cold reader with everything else blocked still succeeds.
    paths = {t['path'] for t in state['transfers']}
    with serve(folder, allowed=paths) as (url, blocked):
        assert VideoStore(f'{url}/{manifest}', mode=mode).get('z') == b'last'
        assert not blocked['forbidden_hits']


def test_master_playlist_never_fetches_scaled_rendition(renditions):
    folder, _ = _rendition(renditions, 'hls-master')
    with serve(folder) as (url, state):
        assert VideoStore(f'{url}/master.m3u8').get('m') == b'middle'
    assert '/low.m3u8' not in {t['path'] for t in state['transfers']}


def test_master_playlist_without_720p_is_rejected(tmp_path):
    (tmp_path / 'master.m3u8').write_text(
        '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1920x1080\nfull.m3u8\n')
    with pytest.raises(UnsupportedRandomAccess, match='720p'):
        HLSPlaylistSource(tmp_path / 'master.m3u8')


def test_dash_without_720p_is_rejected(tmp_path):
    (tmp_path / 'v.mpd').write_text(
        '<MPD type="static"><Period><AdaptationSet contentType="video">'
        '<Representation width="1920" height="1080"/></AdaptationSet></Period></MPD>')
    with pytest.raises(UnsupportedRandomAccess, match='720p'):
        DASHSource(tmp_path / 'v.mpd')


@pytest.mark.parametrize('text, error', [
    ('#EXTM3U\n#EXTINF:4,\na.ts\n', 'complete HLS VOD'),
    ('#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k"\n#EXTINF:4,\na.ts\n#EXT-X-ENDLIST\n',
     'Encrypted'),
    ('#EXTM3U\n#EXTINF:4,\na.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:4,\nb.ts\n#EXT-X-ENDLIST\n',
     'Discontinuous'),
    ('#EXTM3U\n#EXTINF:4,\n../a.ts\n#EXT-X-ENDLIST\n', 'Unsafe'),
])
def test_unsupported_hls_is_rejected(tmp_path, text, error):
    (tmp_path / 'v.m3u8').write_text(text)
    with pytest.raises(MediaError, match=error):
        HLSPlaylistSource(tmp_path / 'v.m3u8')


@pytest.mark.parametrize('text, error', [
    ('<MPD type="dynamic"><Period/></MPD>', 'static'),
    ('<!DOCTYPE MPD [<!ENTITY a "b">]><MPD/>', 'DTD'),
    ('<MPD><Period/><Period/></MPD>', 'one DASH Period'),
])
def test_unsupported_dash_is_rejected(tmp_path, text, error):
    (tmp_path / 'v.mpd').write_text(text)
    with pytest.raises(MediaError, match=error):
        DASHSource(tmp_path / 'v.mpd')


def test_v1_one_second_ts_keeps_its_reader(renditions):
    _, snapshot = renditions
    store = VideoStore(snapshot / 'video.m3u8')
    assert type(store.source.inner) is HLSSource
    assert store.get('z') == b'last'


@pytest.mark.parametrize('location, ok', [
    ('https://stream.mux.com/b.m3u8', True),  # same origin
    ('https://manifest-oci-us-ashburn-1-vop1.edgemv.mux.com/r.m3u8?sig=x', True),
    ('https://chunk-oci-us-ashburn-1-vop1.edgemv.mux.com/0.m4s', True),
    ('http://chunk.edgemv.mux.com/0.m4s', False),  # plain HTTP
    ('https://chunk.edgemv.mux.com:8443/0.m4s', False),  # non-default port
    ('https://evilmux.com/0.m4s', False),
    ('https://mux.com.evil.example/0.m4s', False),
    ('https://user@chunk.mux.com/0.m4s', False),
])
def test_provider_hosts_extend_origin_only_for_https(location, ok):
    source = _BoundedSource('https://stream.mux.com/a.m3u8', hosts=('.mux.com',))
    if ok:
        source._check_origin(location)
    else:
        with pytest.raises(MediaError, match='Cross-origin'):
            source._check_origin(location)


def test_other_hosts_rejected_without_provider_hosts():
    with pytest.raises(MediaError, match='Cross-origin'):
        _BoundedSource('https://stream.mux.com/a.m3u8')._check_origin(
            'https://chunk.edgemv.mux.com/0.m4s')


def test_windows_drive_path_is_local_not_a_url():
    assert not _BoundedSource('C:\\data\\video.m3u8').remote
    with pytest.raises(UnsupportedRandomAccess):
        _BoundedSource('ftp://host/video.m3u8')
