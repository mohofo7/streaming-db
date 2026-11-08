import numpy as np
import pytest
import subprocess

from streaming_db.codec import DCTCodec
from streaming_db.packet import encode_packet


def test_spatially_redundant_packet_survives_pixel_quantization():
    codec = DCTCodec()
    y, x = np.mgrid[:720, :1280]
    cover = (100 + 35 * np.sin(x / 50) + 20 * np.cos(y / 90)).astype('uint8')
    before = cover.copy()
    codeword = encode_packet(4, bytes(16), b'data is in the pixels')
    marked = codec.embed(cover, codeword)
    assert np.array_equal(cover, before)
    assert codec.decode([marked]).payload == b'data is in the pixels'
    assert np.mean((cover.astype(float) - marked) ** 2) < 50


def test_codec_rejects_wrong_frame_size_and_no_frames():
    codec = DCTCodec()
    with pytest.raises(ValueError):
        codec.embed(np.zeros((360, 640), dtype='uint8'), bytes(255))
    with pytest.raises(ValueError):
        codec.decode([])


@pytest.mark.parametrize('crf', [18, 23, 28])
def test_packet_survives_h264_compression(tmp_path, crf):
    codec = DCTCodec()
    y, x = np.mgrid[:720, :1280]
    codeword = encode_packet(4, bytes(16), bytes(range(128)))
    frames = [codec.embed((110 + 35 * np.sin(x / 40 + i / 10)
                          + 25 * np.cos(y / 60)).astype('uint8'), codeword)
              for i in range(8)]
    video = tmp_path / 'marked.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'gray',
                    '-s', '1280x720', '-r', '8', '-i', 'pipe:0', '-c:v', 'libx264',
                    '-threads', '1', '-pix_fmt', 'yuv420p', '-crf', str(crf), str(video)],
                   input=b''.join(f.tobytes() for f in frames), check=True, timeout=30)
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-threads', '1', '-i', str(video),
                          '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1'],
                         capture_output=True, check=True, timeout=30).stdout
    decoded = np.frombuffer(raw, dtype='uint8').reshape(-1, 720, 1280)
    assert codec.decode(decoded).payload == bytes(range(128))
