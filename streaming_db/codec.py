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
    # Analysis grid is 1280x720 / scale: scale 2 puts 8x8 blocks on a 640x360 grid
    # (16x16 at 720p), so the mark survives a platform's lower renditions.
    scale: int = 1

    @property
    def base(self) -> tuple[int, int]:
        return WIDTH // self.scale, HEIGHT // self.scale

    @property
    def blocks(self) -> int:
        return BLOCKS // self.scale ** 2

    def accepts(self, width: int, height: int) -> bool:
        """Whether a decoded rendition of this size can be read (after area scaling)."""
        if self.scale == 1:
            return (width, height) == (WIDTH, HEIGHT)
        # Any 16:9 rendition at or above the analysis grid; non-square pixels are rejected.
        return height >= HEIGHT // self.scale and abs(width * 9 - height * 16) <= height // 10

    def __post_init__(self):
        if self.scale not in (1, 2):
            raise ValueError('Profile scale must be 1 or 2')
        if CODEWORD_SIZE * 8 * self.lanes * self.repetitions > self.blocks * len(self.pairs):
            raise ValueError('Profile needs more coefficient pairs than a frame has')


PROFILES = {
    'dct-v1': Profile('dct-v1', ((2, 3, 3, 2),), REPETITIONS, STRENGTH, 1),
    # Two mid-frequency pairs per block, two copies: 7 codewords per one-second window.
    # Picked from scripts/capacity_sweep.py: zero raw bit errors through x264 CRF 23.
    'dct-v2': Profile('dct-v2', ((2, 3, 3, 2), (1, 4, 4, 1)), 2, 32.0, 7),
    # Rendition-robust: three low/mid pairs on a 640x360 grid, five copies, one codeword.
    # Readable from 360p, 480p and 720p renditions (paper/results/renditions-*.json).
    'dct-rend-v1': Profile('dct-rend-v1', ((1, 2, 2, 1), (2, 3, 3, 2), (1, 3, 3, 1)),
                           5, 32.0, 1, scale=2),
}


def profile_for(profile: str | None = None, renditions=None) -> str:
    """The encode profile: `profile` if given (checked against `renditions`), else the one
    `renditions` (target stream heights) need, else dct-v1."""
    if profile is None:
        return profile_for_renditions(renditions) if renditions is not None else 'dct-v1'
    if profile not in PROFILES:
        raise ValueError(f'Unknown codec profile {profile}')
    unreadable = [h for h in renditions or () if not PROFILES[profile].accepts(h * 16 // 9, h)]
    if unreadable:
        raise ValueError(f'Profile {profile} cannot be read from {unreadable[0]}p')
    return profile


def profile_for_renditions(heights) -> str:
    """Encode profile whose data stays readable from every target rendition height."""
    heights = sorted({int(h) for h in heights})
    if not heights:
        raise ValueError('Name at least one target rendition')
    if heights[0] >= HEIGHT:
        return 'dct-v1'
    if heights[0] >= HEIGHT // 2:
        return 'dct-rend-v1'
    raise ValueError(f'No profile reads renditions below {HEIGHT // 2}p')


class DCTCodec:
    """720p luma 8x8 DCT sign codec; dct-v1 (one codeword, six copies) is the default."""

    def __init__(self, profile: str | Profile = 'dct-v1'):
        self.profile = PROFILES[profile] if isinstance(profile, str) else profile
        self.lanes = self.profile.lanes
        self.base = self.profile.base
        blocks = self.profile.blocks
        bits = CODEWORD_SIZE * 8 * self.lanes
        # Positions index (pair, block) as pair * blocks + block, so dct-v1 keeps its block order.
        self.indices = np.random.default_rng(2026).permutation(
            blocks * len(self.profile.pairs))[:bits * self.profile.repetitions]
        self._blocks = self.indices % blocks
        pairs = np.array(self.profile.pairs)[self.indices // blocks]
        self._a = (self._blocks, pairs[:, 0], pairs[:, 1])
        self._b = (self._blocks, pairs[:, 2], pairs[:, 3])

    def _coefficients(self, luma: np.ndarray) -> np.ndarray:
        width, height = self.base
        if luma.shape != (height, width) or luma.dtype != np.uint8:
            raise ValueError(f'{self.profile.name} profile requires {width}x{height} uint8 luma')
        return self._dct(luma.astype(np.float32))

    def _dct(self, plane: np.ndarray) -> np.ndarray:
        height, width = plane.shape
        blocks = plane.reshape(height // 8, 8, width // 8, 8).transpose(0, 2, 1, 3)
        return dctn(blocks, axes=(-2, -1), norm='ortho').reshape(-1, 8, 8)

    def _idct(self, coeff: np.ndarray, height: int, width: int) -> np.ndarray:
        blocks = idctn(coeff.reshape(height // 8, width // 8, 8, 8), axes=(-2, -1), norm='ortho')
        return blocks.transpose(0, 2, 1, 3).reshape(height, width)

    def embed(self, luma: np.ndarray, codeword: bytes | list[bytes]) -> np.ndarray:
        """Embed one codeword (dct-v1) or a list of `lanes` codewords."""
        codewords = [codeword] if isinstance(codeword, (bytes, bytearray)) else list(codeword)
        if len(codewords) != self.lanes or any(len(c) != CODEWORD_SIZE for c in codewords):
            raise ValueError('Expected one complete codeword per lane')
        if luma.shape != (HEIGHT, WIDTH) or luma.dtype != np.uint8:
            raise ValueError('Embedding requires 1280x720 uint8 luma')
        scale = self.profile.scale
        plane = luma.astype(np.float32)
        if scale > 1:
            plane = plane.reshape(HEIGHT // scale, scale, WIDTH // scale, scale).mean((1, 3))
        coeff = self._dct(plane)
        bits = np.unpackbits(np.frombuffer(b''.join(codewords), dtype=np.uint8))
        signs = np.repeat(bits, self.profile.repetitions).astype(np.float32) * 2 - 1
        a, b = coeff[self._a], coeff[self._b]
        adjustment = np.maximum(0, self.profile.strength - signs * (a - b)) * signs / 2
        if scale == 1:
            coeff[self._a] += adjustment
            coeff[self._b] -= adjustment
            frame = self._idct(coeff, HEIGHT, WIDTH)
        else:
            # Area-averaging the result back to the grid returns grid + delta exactly.
            delta = np.zeros_like(coeff)
            np.add.at(delta, self._a, adjustment)
            np.add.at(delta, self._b, -adjustment)
            delta = self._idct(delta, *plane.shape)
            frame = luma + np.repeat(np.repeat(delta, scale, 0), scale, 1)
        return np.clip(np.rint(frame), 0, 255).astype(np.uint8)

    def planes(self, width: int, height: int) -> tuple[str, tuple[int, int]] | None:
        """FFmpeg -vf chain that turns a width x height rendition into luma on this profile's
        grid, and the grid size; None when the profile cannot read that rendition."""
        if not self.profile.accepts(width, height):
            return None
        grid = self.base
        if (width, height) == grid:
            return 'extractplanes=y', grid
        return f'scale={grid[0]}:{grid[1]}:flags=area,format=gray', grid

    def scores(self, luma: np.ndarray) -> np.ndarray:
        scale = self.profile.scale
        if scale > 1 and luma.shape == (HEIGHT, WIDTH):
            # A native 720p window (e.g. while detecting the profile): area-average to the grid.
            luma = np.rint(luma.reshape(HEIGHT // scale, scale, WIDTH // scale, scale)
                           .mean((1, 3))).astype(np.uint8)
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
