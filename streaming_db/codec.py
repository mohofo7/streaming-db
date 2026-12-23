from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np
from reedsolo import ReedSolomonError
from scipy.fft import dctn, idctn

from . import sync
from .packet import CODEWORD_SIZE, IntegrityError, Packet, decode_packet

WIDTH, HEIGHT = 1280, 720
BLOCKS = WIDTH * HEIGHT // 64
REPETITIONS = 6
STRENGTH = 32.0
MAX_DECODE_FRAMES = 24
SAMPLES_PER_WINDOW = 8


@dataclass(frozen=True)
class Profile:
    """One fixed embedding layout; `lanes` Reed–Solomon codewords ride in every window."""
    name: str
    pairs: tuple[tuple[int, int, int, int], ...]  # (u1, v1, u2, v2): sign of c[u1,v1]-c[u2,v2]
    repetitions: int
    strength: float
    lanes: int
    sync: bool = False  # add the crop/rescale pilot (streaming_db.sync) and realign on read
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
    # dct-v1's exact layout plus the pilot: survives crop, pad and rescale. A plain dct-v1
    # reader still decodes an untouched dct-sync-v1 video.
    'dct-sync-v1': Profile('dct-sync-v1', ((2, 3, 3, 2),), REPETITIONS, STRENGTH, 1, sync=True),
    # Rendition-robust: three low/mid pairs on a 640x360 grid, five copies, one codeword.
    # Readable from 360p, 480p and 720p renditions (docs/renditions.md).
    'dct-rend-v1': Profile('dct-rend-v1', ((1, 2, 2, 1), (2, 3, 3, 2), (1, 3, 3, 1)),
                           5, 32.0, 1, scale=2),
}
IDENTITY = (1.0, 0.0, 1.0, 0.0)
LOCATE_FRAMES = 4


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


def _uncorrectable(item) -> bool:
    """Damaged codeword; an empty (filler) lane is valid Reed-Solomon and not worth a retry."""
    return isinstance(getattr(item, '__cause__', None), ReedSolomonError)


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
        self.geometry = None  # sync profiles: last geometry that decoded, reused per source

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

    def embed(self, luma: np.ndarray, codeword: bytes | list[bytes],
              strength: float | None = None) -> np.ndarray:
        """Embed one codeword (dct-v1) or a list of `lanes` codewords. `strength` overrides the
        profile's; readers only use the sign, so they need not know it."""
        codewords = [codeword] if isinstance(codeword, (bytes, bytearray)) else list(codeword)
        if len(codewords) != self.lanes or any(len(c) != CODEWORD_SIZE for c in codewords):
            raise ValueError('Expected one complete codeword per lane')
        if luma.shape != (HEIGHT, WIDTH) or luma.dtype != np.uint8:
            raise ValueError('Embedding requires 1280x720 uint8 luma')
        if self.profile.sync:
            luma = sync.add_pilot(luma)
        scale = self.profile.scale
        plane = luma.astype(np.float32)
        if scale > 1:
            plane = plane.reshape(HEIGHT // scale, scale, WIDTH // scale, scale).mean((1, 3))
        coeff = self._dct(plane)
        bits = np.unpackbits(np.frombuffer(b''.join(codewords), dtype=np.uint8))
        signs = np.repeat(bits, self.profile.repetitions).astype(np.float32) * 2 - 1
        a, b = coeff[self._a], coeff[self._b]
        adjustment = np.maximum(0, (strength or self.profile.strength) - signs * (a - b)) * signs / 2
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

    def _copies(self, luma: np.ndarray) -> np.ndarray:
        """Clipped coefficient difference of every copy, shaped (bits, copies)."""
        scale = self.profile.scale
        if scale > 1 and luma.shape == (HEIGHT, WIDTH):
            # A native 720p window (e.g. while detecting the profile): area-average to the grid.
            luma = np.rint(luma.reshape(HEIGHT // scale, scale, WIDTH // scale, scale)
                           .mean((1, 3))).astype(np.uint8)
        coeff = self._coefficients(luma)
        limit = self.profile.strength * 2
        diff = coeff[self._a] - coeff[self._b]
        return np.clip(diff, -limit, limit).reshape(-1, self.profile.repetitions)

    def scores(self, luma: np.ndarray) -> np.ndarray:
        return self._copies(luma).mean(1)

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

    def _split(self, raw: bytes) -> list[Packet | IntegrityError]:
        result = []
        for lane in range(self.lanes):
            try:
                result.append(decode_packet(raw[lane * CODEWORD_SIZE:(lane + 1) * CODEWORD_SIZE]))
            except IntegrityError as exc:
                result.append(exc)
        return result

    def _frame_mixes(self, frames, geometry):
        """Other ways to combine a window's frames, for when the plain average fails.

        A platform that starves a detailed scene leaves some frames clean and wrecks others,
        often with the previous window's data still showing through. Copies of a bit agree in
        a clean frame, so that agreement (no knowledge of the data needed) ranks the frames.
        """
        bits, agreement = [], []
        for frame in frames:
            if geometry is not None and geometry != IDENTITY:
                frame = sync.warp(frame, geometry)
            copies = self._copies(frame)
            power = float((copies ** 2).sum())
            pairs = float((copies.sum(1) ** 2).sum()) - power
            agreement.append(max(0.0, pairs / ((copies.shape[1] - 1) * power + 1e-6)))
            bits.append(copies.mean(1))
        bits, agreement = np.array(bits), np.array(agreement)
        half = len(bits) // 2
        for mix in (agreement[:, None] ** 2 * bits, bits, bits[[agreement.argmax()]],
                    bits[half:], bits[:half]):
            yield np.packbits(mix.sum(0) > 0).tobytes()

    def decode_lanes(self, frames: Iterable[np.ndarray],
                     thorough: bool = True) -> list[Packet | IntegrityError]:
        """Decode one window from all its frames. Averages a few evenly spaced frames first;
        `thorough` spends more work on lanes whose Reed-Solomon decoding fails."""
        window = list(frames)
        frames = [window[i] for i in np.linspace(
            0, len(window) - 1, min(SAMPLES_PER_WINDOW, len(window)), dtype=int)]
        if not frames:
            raise ValueError('No frames to decode')
        result = []
        # Sync profiles try the cheap geometry first and only locate the pilot when RS fails.
        for geometry in self._geometries(frames):
            raw = self.window_bits(frames, geometry)
            result = self._split(raw)
            if thorough and len(window) > 1 and any(map(_uncorrectable, result)):
                for mix in self._frame_mixes(window, geometry):
                    result = [new if _uncorrectable(old) and isinstance(new, Packet) else old
                              for old, new in zip(result, self._split(mix))]
                    if not any(map(_uncorrectable, result)):
                        break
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
