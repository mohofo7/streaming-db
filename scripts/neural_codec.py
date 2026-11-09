"""Experimental VideoSeal tile codec for issue #4; needs the opt-in torch install, never dct-v1."""
import hashlib
from pathlib import Path

import numpy as np

from streaming_db.codec import HEIGHT, WIDTH
from streaming_db.packet import CODEWORD_SIZE

PROFILE = 'videoseal-1.0-tile8-experimental'
DEFAULT_STRENGTH = 0.2  # upstream v1.0 model card scaling_w
WEIGHTS_URL = 'https://dl.fbaipublicfiles.com/videoseal/y_256b_img.jit'
WEIGHTS_SHA256 = '5c7a4581c36fc6090aafdcfb3999123bae5172a4847f22e2da4e7fd1a39d1e1b'
UPSTREAM_COMMIT = '870ca7fb33578b90f14c602016b6c2788096226e'
ROWS, COLS, BITS = 2, 4, 256
TILE_H, TILE_W = HEIGHT // ROWS, WIDTH // COLS
TILES = ROWS * COLS
STEP = 4  # upstream videoseal_step_size: one residual reused for 4 frames, never across windows
CODEWORD_BITS = CODEWORD_SIZE * 8
PIXELS = WIDTH * HEIGHT


def yuv_to_rgb(frame):
    """Flat yuv420p (BT.601 limited, FFmpeg default) to float RGB in [0, 1], shape (H, W, 3)."""
    y = frame[:PIXELS].reshape(HEIGHT, WIDTH).astype(np.float32) - 16
    chroma = frame[PIXELS:].reshape(2, HEIGHT // 2, WIDTH // 2).astype(np.float32) - 128
    u, v = (np.repeat(np.repeat(c, 2, 0), 2, 1) for c in chroma)
    rgb = np.stack([1.164 * y + 1.596 * v, 1.164 * y - 0.392 * u - 0.813 * v,
                    1.164 * y + 2.017 * u], axis=-1)
    return np.clip(rgb / 255, 0, 1)


def rgb_to_luma(rgb):
    return 16 + 255 * (0.257 * rgb[..., 0] + 0.504 * rgb[..., 1] + 0.098 * rgb[..., 2])


def to_tiles(rgb):
    return np.ascontiguousarray(rgb.reshape(ROWS, TILE_H, COLS, TILE_W, 3)
                                .transpose(0, 2, 4, 1, 3).reshape(TILES, 3, TILE_H, TILE_W))


def from_tiles(tiles):
    return tiles.reshape(ROWS, COLS, 3, TILE_H, TILE_W).transpose(0, 3, 1, 4, 2).reshape(
        HEIGHT, WIDTH, 3)


def messages(codeword):
    if len(codeword) != CODEWORD_SIZE:
        raise ValueError('Expected one complete codeword')
    bits = np.unpackbits(np.frombuffer(codeword, np.uint8))
    return np.concatenate([bits, np.zeros(TILES * BITS - CODEWORD_BITS, np.uint8)]).reshape(
        TILES, BITS).astype(np.float32)


def verify_weights(path, expected=None):
    expected = expected or WEIGHTS_SHA256
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    if expected is None or digest != expected:
        raise ValueError(f'Weights hash {digest} does not match pinned {expected}')
    return digest


class VideoSealTileCodec:
    """Eight independent 256-bit image-mode calls per frame carry one 255-byte codeword."""
    pix_fmt = 'yuv420p'
    frame_shape = (PIXELS * 3 // 2,)

    def __init__(self, weights, model=None, expected_sha256=None, strength=DEFAULT_STRENGTH):
        if not 0 < strength <= 1:
            raise ValueError('strength must be in (0, 1]')
        if model is None:
            self.weights_sha256 = verify_weights(weights, expected_sha256)
            import torch
            model = torch.jit.load(str(weights), map_location='cpu').eval()
        if hasattr(model, 'blender'):
            model.blender.scaling_w = float(strength)
        self.model, self.strength = model, strength
        self.profile = f'{PROFILE}-s{strength:g}'

    def _call(self, name, tiles, *args):
        import torch
        with torch.no_grad():
            out = getattr(self.model, name)(torch.from_numpy(tiles), *map(torch.from_numpy, args))
        return (out['imgs_w'] if isinstance(out, dict) else out).numpy()

    def embed_window(self, frames, codeword):
        msgs = messages(codeword)
        for start in range(0, len(frames), STEP):
            rgb = yuv_to_rgb(frames[start])
            marked = from_tiles(self._call('embed', to_tiles(rgb.astype(np.float32)), msgs))
            delta = rgb_to_luma(np.clip(marked, 0, 1)) - rgb_to_luma(rgb)
            for frame in frames[start:start + STEP]:
                luma = frame[:PIXELS].reshape(HEIGHT, WIDTH)
                luma[:] = np.clip(np.rint(luma + delta), 0, 255).astype(np.uint8)

    def scores(self, frame):
        preds = self._call('detect', to_tiles(yuv_to_rgb(frame).astype(np.float32)))
        return preds.reshape(TILES, -1)[:, 1:BITS + 1].reshape(-1)[:CODEWORD_BITS]
