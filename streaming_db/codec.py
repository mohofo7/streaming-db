from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np
from scipy.fft import dctn, idctn

from . import sync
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
    sync: bool = False  # add the crop/rescale pilot (streaming_db.sync) and realign on read

    def __post_init__(self):
        if CODEWORD_SIZE * 8 * self.lanes * self.repetitions > BLOCKS * len(self.pairs):
            raise ValueError('Profile needs more coefficient pairs than a frame has')


PROFILES = {
    'dct-v1': Profile('dct-v1', ((2, 3, 3, 2),), REPETITIONS, STRENGTH, 1),
    # Two mid-frequency pairs per block, two copies: 7 codewords per one-second window.
    # Picked from scripts/capacity_sweep.py: zero raw bit errors through x264 CRF 23.
    'dct-v2': Profile('dct-v2', ((2, 3, 3, 2), (1, 4, 4, 1)), 2, 32.0, 7),
    # dct-v1's exact layout plus the pilot: survives crop, pad and rescale. A plain dct-v1
    # reader still decodes an untouched dct-sync-v1 video.
    'dct-sync-v1': Profile('dct-sync-v1', ((2, 3, 3, 2),), REPETITIONS, STRENGTH, 1, sync=True),
}
IDENTITY = (1.0, 0.0, 1.0, 0.0)
LOCATE_FRAMES = 4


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
        self.geometry = None  # sync profiles: last geometry that decoded, reused per source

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
        if self.profile.sync:
            luma = sync.add_pilot(luma)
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

    def energy(self, luma: np.ndarray) -> float:
        """Mean data-pair magnitude: large only when the frame sits on the original grid."""
        return float(np.abs(self.scores(luma)).mean())

    def locate(self, frames: list[np.ndarray]) -> tuple[float, float, float, float]:
        """Estimate (scale_y, shift_y, scale_x, shift_x) of a cropped or rescaled window."""
        step = max(1, len(frames) // LOCATE_FRAMES)
        options = sync.candidates(np.stack(frames[::step][:LOCATE_FRAMES]))
        return max(options, key=lambda g: self.energy(sync.warp(frames[0], g)))

    def _geometries(self, frames):
        if not self.profile.sync:
            yield None
            return
        first = self.geometry or (IDENTITY if frames[0].shape == (HEIGHT, WIDTH) else None)
        if first is not None:
            yield first
        located = self.locate(frames)
        if located != first:
            yield located
        refined = self.refine(frames[0], located)
        if refined != located:
            yield refined

    def refine(self, luma: np.ndarray, geometry, rounds: int = 6):
        """Hill-climb the data-pair energy around a located geometry, for when scalers place
        pixel centres slightly differently than the pilot estimate assumes."""
        best = (self.energy(sync.warp(luma, geometry)), tuple(geometry))
        moves = [(0, 0, 0, d) for d in (-0.5, 0.5, -0.25, 0.25)] + \
                [(0, d, 0, 0) for d in (-0.5, 0.5, -0.25, 0.25)] + \
                [(0, 0, d, 0) for d in (-0.001, 0.001)] + [(d, 0, 0, 0) for d in (-0.001, 0.001)]
        for _ in range(rounds):
            g = best[1]
            options = [tuple(a * (1 + m) if i % 2 == 0 else a + m
                             for i, (a, m) in enumerate(zip(g, move))) for move in moves]
            step = max((self.energy(sync.warp(luma, o)), o) for o in options)
            if step[0] <= best[0]:
                break
            best = step
        return best[1]

    def window_bits(self, frames: Iterable[np.ndarray], geometry=None) -> bytes:
        """Hard-decided codeword bytes for all lanes, averaged over up to 24 frames."""
        total = np.zeros(CODEWORD_SIZE * 8 * self.lanes, dtype=np.float32)
        count = 0
        for frame in frames:
            if geometry is not None and geometry != IDENTITY:
                frame = sync.warp(frame, geometry)
            total += self.scores(frame)
            count += 1
            if count == MAX_DECODE_FRAMES:
                break
        if not count:
            raise ValueError('No frames to decode')
        return np.packbits(total > 0).tobytes()

    def decode_lanes(self, frames: Iterable[np.ndarray]) -> list[Packet | IntegrityError]:
        frames = list(frames)[:MAX_DECODE_FRAMES]
        if not frames:
            raise ValueError('No frames to decode')
        result = []
        # Sync profiles try the cheap geometry first and only locate the pilot when RS fails.
        for geometry in self._geometries(frames):
            raw = self.window_bits(frames, geometry)
            result = []
            for lane in range(self.lanes):
                try:
                    result.append(decode_packet(
                        raw[lane * CODEWORD_SIZE:(lane + 1) * CODEWORD_SIZE]))
                except IntegrityError as exc:
                    result.append(exc)
            if any(isinstance(r, Packet) for r in result):
                if geometry is not None:
                    self.geometry = geometry
                break
        return result

    def decode(self, frames: Iterable[np.ndarray]) -> Packet:
        if self.lanes != 1:
            raise ValueError('Multi-lane profiles decode with decode_lanes')
        result = self.decode_lanes(frames)[0]
        if isinstance(result, IntegrityError):
            raise result
        return result
