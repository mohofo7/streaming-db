import subprocess

import numpy as np
import pytest

from streaming_db import sync
from streaming_db.codec import IDENTITY, DCTCodec
from streaming_db.packet import IntegrityError, encode_packet

PAYLOAD = bytes(range(150))


def _frames(count=4):
    codec = DCTCodec('dct-sync-v1')
    y, x = np.mgrid[:720, :1280]
    codeword = encode_packet(2, bytes(16), PAYLOAD)
    return [codec.embed((110 + 35 * np.sin(x / 40 + i / 10) + 25 * np.cos(y / 60)
                         + 20 * np.sin((x + y) / 7)).astype('uint8'), codeword)
            for i in range(count)]


def _platform(frames, vf, tmp_path):
    """Encode with x264, apply an ffmpeg crop/scale chain, return decoded luma frames."""
    video = tmp_path / 'out.mkv'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'gray',
                    '-s', '1280x720', '-r', '4', '-i', 'pipe:0', '-vf', vf, '-c:v', 'libx264',
                    '-threads', '1', '-pix_fmt', 'yuv420p', '-crf', '23', str(video)],
                   input=b''.join(f.tobytes() for f in frames), check=True, timeout=60)
    size = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=width,height',
                           '-of', 'csv=p=0', str(video)], capture_output=True, text=True,
                          check=True).stdout.strip()
    w, h = map(int, size.split(','))
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(video), '-f', 'rawvideo',
                          '-pix_fmt', 'gray', 'pipe:1'], capture_output=True, check=True).stdout
    return list(np.frombuffer(raw, np.uint8).reshape(-1, h, w))


def test_pilot_is_block_dc_only():
    blocks = sync.PILOT.reshape(90, 8, 160, 8)
    assert np.all(blocks.max(axis=(1, 3)) == blocks.min(axis=(1, 3)))


def test_untouched_sync_video_reads_with_plain_dct_v1_and_without_locating():
    frames = _frames(2)
    assert DCTCodec().decode(frames).payload == PAYLOAD
    codec = DCTCodec('dct-sync-v1')
    codec.locate = None  # identity must succeed first
    assert codec.decode(frames).payload == PAYLOAD
    assert codec.geometry == IDENTITY


@pytest.mark.parametrize('vf', [
    'crop=1248:688:16:16,scale=1280:720:flags=bicubic',
    'crop=1100:620:100:60,scale=854:480:flags=bicubic',
    'scale=640:360:flags=bicubic',
])
def test_crop_and_rescale_realign(tmp_path, vf):
    received = _platform(_frames(), vf, tmp_path)
    if received[0].shape == (720, 1280):
        with pytest.raises(IntegrityError):
            DCTCodec().decode(received)
    codec = DCTCodec('dct-sync-v1')
    located = codec.locate(received)  # reported on failure: FFmpeg builds scale differently
    assert codec.decode(received).payload == PAYLOAD, (located, codec.geometry)
    assert codec.geometry != IDENTITY


def test_geometry_estimate_matches_the_crop(tmp_path):
    received = _platform(_frames(), 'crop=1248:688:16:16,scale=1280:720', tmp_path)
    sy, ty, sx, tx = DCTCodec('dct-sync-v1').locate(received)
    assert sy == pytest.approx(720 / 688, abs=0.002) and sx == pytest.approx(1280 / 1248, abs=0.002)
    assert ty == pytest.approx(-16 * 720 / 688, abs=1) and tx == pytest.approx(-16 * 1280 / 1248, abs=1)


@pytest.mark.parametrize('mode', ['embedded', 'external'])
def test_store_reads_records_after_platform_crops_and_rescales(cover, tmp_path, mode):
    from streaming_db.store import VideoStore, encode
    records = {'a:first': bytes(range(128)), 'z:last': b'last-window-data' * 8}
    playlist = encode(cover, records, tmp_path / 'snap', profile='dct-sync-v1')
    cropped = tmp_path / 'cropped'
    cropped.mkdir()
    subprocess.run(['ffmpeg', '-v', 'error', '-i', str(playlist), '-an',
                    '-vf', 'crop=1248:688:16:16,scale=1280:720:flags=bicubic',
                    '-c:v', 'libx264', '-threads', '1', '-crf', '23', '-g', '4',
                    '-keyint_min', '4', '-sc_threshold', '0', '-f', 'hls', '-hls_time', '1',
                    '-hls_playlist_type', 'vod', '-hls_segment_filename',
                    str(cropped / 'seg-%06d.ts'), str(cropped / 'video.m3u8')],
                   check=True, timeout=120)
    (cropped / 'index.json').write_bytes((playlist.parent / 'index.json').read_bytes())
    store = VideoStore(cropped / 'video.m3u8', mode=mode)
    for key, value in records.items():
        assert store.get(key) == value
    assert store.source.profile == 'dct-sync-v1'


def test_estimate_survives_a_scaler_with_another_pixel_centre(tmp_path):
    # FFmpeg versions place resampled pixel centres differently; a half-pixel slip must not
    # throw the estimator off (FFmpeg 8 in CI did, before the aspect-ratio candidates).
    from scipy.ndimage import shift
    received = _platform(_frames(), 'crop=1100:620:100:60,scale=854:480:flags=bicubic', tmp_path)
    moved = [np.clip(shift(f.astype(float), (0.5, 0.5), order=3), 0, 255).astype(np.uint8)
             for f in received]
    codec = DCTCodec('dct-sync-v1')
    truth = (480 / 620, -60 * 480 / 620 + 0.5, 854 / 1100, -100 * 854 / 1100 + 0.5)
    bits = np.unpackbits(np.frombuffer(encode_packet(2, bytes(16), PAYLOAD), np.uint8))

    def errors(geometry):
        raw = codec.window_bits(moved, geometry)
        return int(np.sum(np.unpackbits(np.frombuffer(raw, np.uint8)) != bits))
    located = codec.locate(moved)
    report = {'located': located, 'truth': truth, 'errors_located': errors(located),
              'errors_truth': errors(truth)}
    try:
        payload = codec.decode(moved).payload
    except IntegrityError:
        payload = None
    assert payload == PAYLOAD, report
