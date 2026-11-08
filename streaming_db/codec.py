from collections.abc import Iterable

import numpy as np
from scipy.fft import dctn, idctn

from .packet import CODEWORD_SIZE, Packet, decode_packet

WIDTH, HEIGHT = 1280, 720
REPETITIONS = 6
STRENGTH = 32.0
MAX_DECODE_FRAMES = 24


class DCTCodec:
    """Fixed v1 profile: 720p luma, six spatial copies, independent temporal windows."""

    def __init__(self):
        self.indices = np.random.default_rng(2026).permutation(WIDTH * HEIGHT // 64)[
            :CODEWORD_SIZE * 8 * REPETITIONS
        ]

    def _coefficients(self, luma: np.ndarray) -> np.ndarray:
        if luma.shape != (HEIGHT, WIDTH) or luma.dtype != np.uint8:
            raise ValueError('v1 profile requires 1280x720 uint8 luma')
        blocks = luma.astype(np.float32).reshape(HEIGHT // 8, 8, WIDTH // 8, 8)
        blocks = blocks.transpose(0, 2, 1, 3)
        return dctn(blocks, axes=(-2, -1), norm='ortho').reshape(-1, 8, 8)

    def embed(self, luma: np.ndarray, codeword: bytes) -> np.ndarray:
        if len(codeword) != CODEWORD_SIZE:
            raise ValueError('Expected one complete codeword')
        coeff = self._coefficients(luma)
        signs = np.repeat(np.unpackbits(np.frombuffer(codeword, dtype=np.uint8)), REPETITIONS)
        signs = signs.astype(np.float32) * 2 - 1
        a, b = coeff[self.indices, 2, 3], coeff[self.indices, 3, 2]
        adjustment = np.maximum(0, STRENGTH - signs * (a - b)) * signs / 2
        coeff[self.indices, 2, 3] += adjustment
        coeff[self.indices, 3, 2] -= adjustment
        blocks = idctn(coeff.reshape(HEIGHT // 8, WIDTH // 8, 8, 8),
                       axes=(-2, -1), norm='ortho')
        frame = blocks.transpose(0, 2, 1, 3).reshape(HEIGHT, WIDTH)
        return np.clip(np.rint(frame), 0, 255).astype(np.uint8)

    def scores(self, luma: np.ndarray) -> np.ndarray:
        coeff = self._coefficients(luma)
        diff = coeff[self.indices, 2, 3] - coeff[self.indices, 3, 2]
        return np.clip(diff, -STRENGTH * 2, STRENGTH * 2).reshape(-1, REPETITIONS).mean(1)

    def decode(self, frames: Iterable[np.ndarray]) -> Packet:
        total = np.zeros(CODEWORD_SIZE * 8, dtype=np.float32)
        count = 0
        for frame in frames:
            total += self.scores(frame)
            count += 1
            if count == MAX_DECODE_FRAMES:
                break
        if not count:
            raise ValueError('No frames to decode')
        return decode_packet(np.packbits(total > 0).tobytes())
