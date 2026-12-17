"""dct-rend-v1: data written for 360p/480p/720p targets reads back from each rendition."""
import shutil
import subprocess

import numpy as np
import pytest

from streaming_db.codec import PROFILES, DCTCodec, profile_for_renditions
from streaming_db.index import Directory, build_snapshot
from streaming_db.media import UnsupportedRandomAccess
from streaming_db.packet import IntegrityError, encode_packet
from streaming_db.providers import Asset
from streaming_db.store import VideoStore, encode
from tests.test_mp4 import serve
from tests.test_peertube import video

RECORDS = {'a': b'alpha', 'm': b'middle', 'z': b'last'}
LADDER = {360: '640x360', 480: '854x480', 720: '1280x720'}


def test_profile_follows_lowest_target_rendition():
    assert profile_for_renditions([720]) == 'dct-v1'
    assert profile_for_renditions([720, 1080]) == 'dct-v1'
    assert profile_for_renditions([480, 720]) == 'dct-rend-v1'
    assert profile_for_renditions([360]) == 'dct-rend-v1'
    with pytest.raises(ValueError, match='below 360p'):
        profile_for_renditions([240, 720])
    with pytest.raises(ValueError):
        profile_for_renditions([])


def test_rend_profile_accepts_16_9_renditions_at_or_above_its_grid():
    rend, v1 = PROFILES['dct-rend-v1'], PROFILES['dct-v1']
    assert rend.base == (640, 360)
    assert all(rend.accepts(w, h) for w, h in [(640, 360), (854, 480), (852, 480),
                                                (1280, 720), (1920, 1080)])
    assert not rend.accepts(426, 240) and not rend.accepts(640, 480)
    assert v1.accepts(1280, 720) and not v1.accepts(854, 480)


def test_rend_codeword_survives_area_downscale_in_memory():
    codec = DCTCodec('dct-rend-v1')
    y, x = np.mgrid[:720, :1280]
    cover = (100 + 35 * np.sin(x / 50) + 20 * np.cos(y / 90)).astype('uint8')
    codeword = encode_packet(4, bytes(16), b'low renditions')
    marked = codec.embed(cover, codeword)
    grid = np.rint(marked.reshape(360, 2, 640, 2).mean((1, 3))).astype('uint8')
    assert codec.decode([grid]).payload == b'low renditions'
    assert codec.decode([marked]).payload == b'low renditions'  # 720p is averaged down
    assert codec.planes(854, 480) == ('scale=640:360:flags=area,format=gray', (640, 360))
    assert codec.planes(640, 360) == ('extractplanes=y', (640, 360))
    assert codec.planes(640, 480) is None


def test_sidecar_names_profile_and_rejects_unknown():
    layout = build_snapshot(RECORDS, 18, 'hybrid')
    directory = Directory.from_bytes(layout.directory.to_bytes())
    assert directory.profile == 'dct-v1'
    raw = layout.directory.to_bytes().replace(b'"dct-v1"', b'"dct-rend-v1"')
    assert Directory.from_bytes(raw).profile == 'dct-rend-v1'
    with pytest.raises(IntegrityError):
        Directory.from_bytes(raw.replace(b'dct-rend-v1', b'dct-nope-v9'))


@pytest.fixture(scope='module')
def ladder(cover, tmp_path_factory):
    """One snapshot per profile, each transcoded to a 360p/480p/720p HLS master playlist."""
    root = tmp_path_factory.mktemp('ladder')
    result = {}
    for name, targets in (('rend', (360, 480, 720)), ('v1', (720,))):
        snapshot = root / f'{name}-snapshot'
        encode(cover, RECORDS, snapshot, renditions=targets)
        folder = root / name
        folder.mkdir()
        master = ['#EXTM3U']
        for height, size in LADDER.items():
            subprocess.run(['ffmpeg', '-v', 'error', '-i', snapshot / 'video.m3u8', '-an',
                            '-vf', f'scale={size}', '-c:v', 'libx264', '-preset', 'veryfast',
                            '-crf', '23', '-g', '8', '-f', 'hls', '-hls_time', '2',
                            '-hls_playlist_type', 'vod', '-hls_segment_type', 'fmp4',
                            '-hls_fmp4_init_filename', f'init{height}.mp4',
                            '-hls_segment_filename', f'p{height}-%03d.m4s', f'p{height}.m3u8'],
                           check=True, timeout=120, cwd=folder)
            master += [f'#EXT-X-STREAM-INF:BANDWIDTH={height * 1000},RESOLUTION={size}',
                       f'p{height}.m3u8']
        (folder / 'master.m3u8').write_text('\n'.join(master) + '\n')
        shutil.copy(snapshot / 'index.json', folder / 'index.json')
        result[name] = folder
    return result


@pytest.mark.parametrize('height', [360, 480, 720])
@pytest.mark.parametrize('mode', ['hybrid', 'embedded'])
def test_rend_snapshot_reads_from_each_rendition(ladder, height, mode):
    with serve(ladder['rend']) as (url, state):
        store = VideoStore(f'{url}/master.m3u8', mode=mode, rendition=height)
        assert {key: store.get(key) for key in RECORDS} == RECORDS
        assert store.source.codec.profile.name == 'dct-rend-v1'
        fetched = {t['path'] for t in state['transfers'] if t['path'].endswith('.m4s')}
        assert fetched and all(p.startswith(f'/p{height}-') for p in fetched)


def test_v1_snapshot_still_reads_at_720p_and_refuses_lower(ladder):
    with serve(ladder['v1']) as (url, _):
        store = VideoStore(f'{url}/master.m3u8', mode='embedded')
        assert store.get('m') == b'middle'
        assert store.source.codec.profile.name == 'dct-v1'
        with pytest.raises(UnsupportedRandomAccess):
            VideoStore(f'{url}/master.m3u8', mode='external', rendition=360).get('m')


def test_missing_rendition_is_reported(ladder):
    with serve(ladder['rend']) as (url, _), pytest.raises(UnsupportedRandomAccess, match='540p'):
        VideoStore(f'{url}/master.m3u8', rendition=540)


def test_peertube_resolves_the_requested_height():
    from streaming_db.providers.peertube import PeerTubeProvider
    provider = PeerTubeProvider('http://pt', height=480)
    provider._call = lambda *args, **kwargs: video(files=[
        {'id': 7, 'width': 1280, 'height': 720, 'playlistUrl': 'http://pt/720.m3u8'},
        {'id': 6, 'width': 854, 'height': 480, 'playlistUrl': 'http://pt/480.m3u8'}])
    assert provider.resolve(Asset('peertube', 'uuid-1')).url == 'http://pt/480.m3u8'
