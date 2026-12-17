from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np
from scipy.fft import dctn, idctn

from .packet import CODEWORD_SIZE, IntegrityError, Packet, decode_packet

WIDTH, HEIGHT = 1280, 720
BLOCKS = WIDTH * HEIGHT // 64
REPETITIONS = 6
STRENGTH = 32.0
MAX_DECODE_FRAMES = 24


@dataclass(frozen=True)
class Profile:
    """One fixed embedding layout; `lanes` Reed–Solomon codewords ride in every window."""
    name: str
    pairs: tuple[tuple[int, int, int, int], ...]  # (u1, v1, u2, v2): sign of c[u1,v1]-c[u2,v2]
    repetitions: int
    strength: float
    lanes: int

    def __post_init__(self):
        if CODEWORD_SIZE * 8 * self.lanes * self.repetitions > BLOCKS * len(self.pairs):
            raise ValueError('Profile needs more coefficient pairs than a frame has')


PROFILES = {
    'dct-v1': Profile('dct-v1', ((2, 3, 3, 2),), REPETITIONS, STRENGTH, 1),
    # Two mid-frequency pairs per block, two copies: 7 codewords per one-second window.
    # Picked from scripts/capacity_sweep.py: zero raw bit errors through x264 CRF 23.
    'dct-v2': Profile('dct-v2', ((2, 3, 3, 2), (1, 4, 4, 1)), 2, 32.0, 7),
}


class DCTCodec:
    """720p luma 8x8 DCT sign codec; dct-v1 (one codeword, six copies) is the default."""

    def __init__(self, profile: str | Profile = 'dct-v1'):
        self.profile = PROFILES[profile] if isinstance(profile, str) else profile
        self.lanes = self.profile.lanes
        bits = CODEWORD_SIZE * 8 * self.lanes
        # Positions index (pair, block) as pair * BLOCKS + block, so dct-v1 keeps its block order.
        self.indices = np.random.default_rng(2026).permutation(
            BLOCKS * len(self.profile.pairs))[:bits * self.profile.repetitions]
        self._blocks = self.indices % BLOCKS
        pairs = np.array(self.profile.pairs)[self.indices // BLOCKS]
        self._a = (self._blocks, pairs[:, 0], pairs[:, 1])
        self._b = (self._blocks, pairs[:, 2], pairs[:, 3])

    def _coefficients(self, luma: np.ndarray) -> np.ndarray:
        if luma.shape != (HEIGHT, WIDTH) or luma.dtype != np.uint8:
            raise ValueError(f'{self.profile.name} profile requires 1280x720 uint8 luma')
        blocks = luma.astype(np.float32).reshape(HEIGHT // 8, 8, WIDTH // 8, 8)
        blocks = blocks.transpose(0, 2, 1, 3)
        return dctn(blocks, axes=(-2, -1), norm='ortho').reshape(-1, 8, 8)

    def embed(self, luma: np.ndarray, codeword: bytes | list[bytes]) -> np.ndarray:
        """Embed one codeword (dct-v1) or a list of `lanes` codewords."""
        codewords = [codeword] if isinstance(codeword, (bytes, bytearray)) else list(codeword)
        if len(codewords) != self.lanes or any(len(c) != CODEWORD_SIZE for c in codewords):
            raise ValueError('Expected one complete codeword per lane')
        coeff = self._coefficients(luma)
        bits = np.unpackbits(np.frombuffer(b''.join(codewords), dtype=np.uint8))
        signs = np.repeat(bits, self.profile.repetitions).astype(np.float32) * 2 - 1
        a, b = coeff[self._a], coeff[self._b]
        adjustment = np.maximum(0, self.profile.strength - signs * (a - b)) * signs / 2
        coeff[self._a] += adjustment
        coeff[self._b] -= adjustment
        blocks = idctn(coeff.reshape(HEIGHT // 8, WIDTH // 8, 8, 8),
                       axes=(-2, -1), norm='ortho')
        frame = blocks.transpose(0, 2, 1, 3).reshape(HEIGHT, WIDTH)
        return np.clip(np.rint(frame), 0, 255).astype(np.uint8)

    def scores(self, luma: np.ndarray) -> np.ndarray:
        coeff = self._coefficients(luma)
        limit = self.profile.strength * 2
        diff = coeff[self._a] - coeff[self._b]
        return np.clip(diff, -limit, limit).reshape(-1, self.profile.repetitions).mean(1)

    def window_bits(self, frames: Iterable[np.ndarray]) -> bytes:
        """Hard-decided codeword bytes for all lanes, averaged over up to 24 frames."""
        total = np.zeros(CODEWORD_SIZE * 8 * self.lanes, dtype=np.float32)
        count = 0
        for frame in frames:
            total += self.scores(frame)
            count += 1
            if count == MAX_DECODE_FRAMES:
                break
        if not count:
            raise ValueError('No frames to decode')
        return np.packbits(total > 0).tobytes()

    def decode_lanes(self, frames: Iterable[np.ndarray]) -> list[Packet | IntegrityError]:
        raw = self.window_bits(frames)
        result = []
        for lane in range(self.lanes):
            try:
                result.append(decode_packet(raw[lane * CODEWORD_SIZE:(lane + 1) * CODEWORD_SIZE]))
            except IntegrityError as exc:
                result.append(exc)
        return result

    def decode(self, frames: Iterable[np.ndarray]) -> Packet:
        if self.lanes != 1:
            raise ValueError('Multi-lane profiles decode with decode_lanes')
        return decode_packet(self.window_bits(frames))
