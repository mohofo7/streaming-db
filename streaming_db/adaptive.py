"""EXPERIMENTAL low-detectability embedding, off by default.

Nothing in the store, the media writer or the readers uses this module: it exists for the
detectability trade-off study (``scripts/detectability.py``, ``docs/detectability.md``).
Evaluated only on loopback x264 and a self-hosted PeerTube; never tuned against any
third-party platform. It is not a codec version and has no on-disk signalling yet.

Same coefficient pair and sign rule as ``dct-v1`` (``codec.DCTCodec``), plus four knobs that
each trade robustness or capacity for lower detectability:

* ``keyed``: block positions come from a secret key instead of the public seed 2026, so an
  attacker who reads the code cannot look at the marked blocks only.
* ``texture``: the margin of each block scales with its own AC energy (busy blocks get more,
  flat blocks less), the classic perceptual/steganalytic masking idea.
* ``compensation`` (alpha): only move ``alpha`` of the way to the margin, which leaves the
  "gap" in the coefficient-difference histogram partly filled (distortion compensation).
* ``bits_per_frame`` / ``repetitions``: fewer bits per frame or fewer copies touch fewer
  blocks; a packet then spans ``2040 / bits_per_frame`` one-second slots (less capacity).

With ``keyed=False, texture=False, compensation=1, strength=32, repetitions=6,
bits_per_frame=2040`` the output is bit-identical to ``dct-v1``.
"""
import hashlib

import numpy as np

from scipy.fft import dctn, idctn

from .codec import HEIGHT, WIDTH
from .packet import CODEWORD_SIZE

BLOCKS = WIDTH * HEIGHT // 64
CODEWORD_BITS = CODEWORD_SIZE * 8


class AdaptiveDCTCodec:
    """Standalone on purpose: shares no state with DCTCodec, so codec versions can evolve."""

    def __init__(self, key: bytes | None = None, strength: float = 32.0,
                 compensation: float = 1.0, texture: bool = False, repetitions: int = 6,
                 bits_per_frame: int = CODEWORD_BITS):
        if not 0 < compensation <= 1 or strength <= 0:
            raise ValueError('Need strength > 0 and 0 < compensation <= 1')
        if CODEWORD_BITS % bits_per_frame or bits_per_frame * repetitions > BLOCKS:
            raise ValueError('bits_per_frame must divide 2040 and fit the 14400 blocks')
        self.strength, self.compensation, self.texture = strength, compensation, texture
        self.repetitions, self.bits = repetitions, bits_per_frame
        if key is None:
            seed = 2026
        else:
            seed = int.from_bytes(hashlib.sha256(b'streaming-db adaptive v0' + key).digest()[:8], 'big')
        self.indices = np.random.default_rng(seed).permutation(BLOCKS)[:bits_per_frame * repetitions]

    def embed_bits(self, luma: np.ndarray, bits: np.ndarray) -> np.ndarray:
        if bits.shape != (self.bits,):
            raise ValueError(f'Expected {self.bits} bits')
        coeff = self._coefficients(luma)
        signs = np.repeat(bits.astype(np.float32), self.repetitions) * 2 - 1
        a, b = coeff[self.indices, 2, 3], coeff[self.indices, 3, 2]
        margin = np.full(len(self.indices), self.strength, dtype=np.float32)
        if self.texture:
            ac = np.sqrt((coeff[self.indices] ** 2).sum((1, 2)) - coeff[self.indices, 0, 0] ** 2
                         - a ** 2 - b ** 2)
            margin *= np.clip(ac / max(np.median(ac), 1e-3), 0.25, 3.0)
        adjustment = self.compensation * np.maximum(0, margin - signs * (a - b)) * signs / 2
        coeff[self.indices, 2, 3] += adjustment
        coeff[self.indices, 3, 2] -= adjustment
        return self._pixels(coeff)

    @staticmethod
    def _coefficients(luma: np.ndarray) -> np.ndarray:
        if luma.shape != (HEIGHT, WIDTH) or luma.dtype != np.uint8:
            raise ValueError('requires 1280x720 uint8 luma')
        blocks = luma.astype(np.float32).reshape(HEIGHT // 8, 8, WIDTH // 8, 8)
        return dctn(blocks.transpose(0, 2, 1, 3), axes=(-2, -1), norm='ortho').reshape(-1, 8, 8)

    @staticmethod
    def _pixels(coeff: np.ndarray) -> np.ndarray:
        blocks = idctn(coeff.reshape(HEIGHT // 8, WIDTH // 8, 8, 8), axes=(-2, -1), norm='ortho')
        frame = blocks.transpose(0, 2, 1, 3).reshape(HEIGHT, WIDTH)
        return np.clip(np.rint(frame), 0, 255).astype(np.uint8)

    def scores(self, luma: np.ndarray) -> np.ndarray:
        coeff = self._coefficients(luma)
        diff = coeff[self.indices, 2, 3] - coeff[self.indices, 3, 2]
        limit = self.strength * (6.0 if self.texture else 2.0)
        return np.clip(diff, -limit, limit).reshape(-1, self.repetitions).mean(1)

    def embed(self, luma: np.ndarray, codeword: bytes) -> np.ndarray:
        if self.bits != CODEWORD_BITS:
            raise ValueError('embed() takes a whole codeword; use embed_bits for split packets')
        return self.embed_bits(luma, np.unpackbits(np.frombuffer(codeword, dtype=np.uint8)))
