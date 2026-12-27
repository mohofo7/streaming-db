"""Compare a copy or a clip with the original, block by block and second by second.

A signature only pins a coarse picture (signature.py). With the original at hand, the picture
can be compared in 80x45 blocks, in brightness and colour, then in its fine detail, and so can the
sound. The marks do not matter here: they leave every block's mean alone and add little detail, so
the unmarked cover serves as original too.
"""
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .origin import NoOrigin
from .signature import LIMITS, frame_rate

ROWS, COLUMNS = 45, 80
WIDTH, HEIGHT = 640, 360
FINE = (HEIGHT // 2, WIDTH // 2)
TILES = (20, 40)  # fine detail is compared in 9x8 samples each, 36x32 pixels at 720p
MAX_COMPARED = 600  # seconds of each file
# Limits in luma or chroma levels; docs/signing.md has the measurements behind them.
SUDDEN = 48  # one block of one frame
LASTING = 20  # one block, averaged over half a second
DETAIL = 15  # one tile's detail that the original does not have, averaged over half a second
STRONG = 20  # one tile's detail in the original that no re-encode takes away
KEPT = 0.5  # share of such detail that must be left
FOUND = 40  # typical difference of a coarse picture that is still the same scene
RATE = 8000  # sound samples per second
LAG = RATE // 5  # sound may be this much early or late
ALIKE = 0.6  # correlation of one second of sound
SILENT = 60  # typical 16-bit sample


@dataclass(frozen=True)
class Part:
    """`start`..`end` in the copy, in seconds, shows the original from `original` on."""
    start: float
    end: float
    original: float


@dataclass(frozen=True)
class Difference:
    """A stretch of the copy whose picture differs, and the area: left, top, right and bottom
    as fractions of the picture."""
    start: float
    end: float
    area: tuple[float, float, float, float]


@dataclass(frozen=True)
class Comparison:
    parts: tuple[Part, ...]  # where the copy follows the original, in the copy's order
    different: tuple[Difference, ...]  # changed pictures inside those parts
    missing: tuple[tuple[float, float], ...]  # stretches of the copy found nowhere in the original
    sound: tuple[tuple[float, float], ...]  # stretches with other sound
    duration: float

    @property
    def same(self) -> bool:
        """One unbroken piece of the original, in picture and sound."""
        return len(self.parts) == 1 and not (self.different or self.missing or self.sound)


def _pictures(path: Path, rate: int, scratch) -> tuple[np.ndarray, np.ndarray]:
    """Block means of every frame, (frames, Y/U/V, rows, columns), and its brightness at half
    the grid's size, kept in the file `scratch` because it is large."""
    size = WIDTH * HEIGHT
    frames = []
    with subprocess.Popen([
        'ffmpeg', *LIMITS, '-max_alloc', '67108864', '-t', str(MAX_COMPARED), '-i', str(path),
        '-map', '0:v:0', '-vf', f'fps={rate},scale={WIDTH}:{HEIGHT}:flags=area:out_range=tv,'
        'format=yuv420p', '-f', 'rawvideo', 'pipe:1',
    ], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as decoder:
        while len(raw := decoder.stdout.read(size * 3 // 2)) == size * 3 // 2:
            frame = np.frombuffer(raw, np.uint8)
            luma = frame[:size].reshape(1, ROWS, 8, COLUMNS, 8).mean((2, 4))
            chroma = frame[size:].reshape(2, ROWS, 4, COLUMNS, 4).mean((2, 4))
            frames.append(np.rint(np.concatenate([luma, chroma])).astype(np.uint8))
            scratch.write(np.rint(frame[:size].reshape(FINE[0], 2, FINE[1], 2).mean((1, 3))).astype(
                np.uint8).tobytes())
    if not frames:
        raise NoOrigin(f'{path.name} is not a readable video')
    if len(frames) >= MAX_COMPARED * rate:
        raise ValueError(f'{path.name} is too long to compare; cut it below 10 minutes')
    scratch.flush()
    return np.array(frames), np.memmap(scratch, np.uint8, 'r', shape=(len(frames), *FINE))


def _sound(path: Path) -> np.ndarray:
    """Mono samples from the start of the video on; empty without sound."""
    result = subprocess.run([
        'ffmpeg', *LIMITS, '-t', str(MAX_COMPARED), '-i', str(path), '-map', '0:a:0', '-af',
        f'aresample={RATE}:async=1:first_pts=0,lowpass=2000', '-ac', '1', '-f', 's16le', 'pipe:1',
    ], stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
    return np.frombuffer(result.stdout[:len(result.stdout) // 2 * 2], '<i2').astype(np.float32)


def _shifts(copy: np.ndarray, original: np.ndarray, rate: int) -> list[int | None]:
    """For every second of the copy, how many frames later the original shows it.

    The shift that explains most of the copy goes first, so that a still scene, which fits many
    shifts, joins its neighbours."""
    def coarse(pictures):
        luma = pictures[:, 0].reshape(len(pictures), 9, 5, 16, 5)
        return luma.mean((2, 4), dtype=np.float32).reshape(len(pictures), -1)

    copy, original = coarse(copy), coarse(original)
    step = max(1, rate // 4)
    # A last bit below half a second belongs to the second before it.
    seconds = range(0, max(1, len(copy) - rate // 2 + 1), rate)
    size = len(copy) + len(original)
    distance = np.full((len(seconds), size), np.inf, np.float32)  # column: shift + len(copy)
    power = (original ** 2).sum(1)
    for row, first in enumerate(seconds):
        places = range(first, min(first + rate, len(copy)), step)
        total, count = np.zeros(size, np.float32), np.zeros(size, np.float32)
        for place in places:
            low = len(copy) - place
            total[low:low + len(original)] += np.maximum(
                0, power - 2 * original @ copy[place] + (copy[place] ** 2).sum())
            count[low:low + len(original)] += 1
        ready = count == len(places)
        distance[row, ready] = np.sqrt(total[ready] / len(places) / copy.shape[1])
    best = distance.min(1)
    result = [None] * len(seconds)
    left = best < FOUND
    while left.any():
        near = distance[left] <= best[left, None] + 2
        cost = np.where(near, distance[left], 0).sum(0)
        votes = near.sum(0)
        shift = int(np.lexsort((cost, -votes))[0])
        for row in np.flatnonzero(left & (distance[:, shift] <= best + 2)):
            result[row] = shift - len(copy)
            left[row] = False
    return result


def _join(flags: np.ndarray) -> list[tuple[int, int]]:
    """Runs of true values as (first, after last)."""
    edges = np.flatnonzero(np.diff(np.r_[False, flags, False]))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist()))


def _other_detail(copy: np.ndarray, original: np.ndarray) -> np.ndarray:
    """Tiles whose detail was added or taken away. Compression makes detail fainter, which is
    no change, but it neither adds much nor removes strong detail."""
    def tiles(frames):
        height, width = FINE[0] // TILES[0], FINE[1] // TILES[1]
        tile = frames.mean(0, dtype=np.float32).reshape(TILES[0], height, TILES[1], width)
        return tile - tile.mean((1, 3), keepdims=True)

    seen, real = tiles(copy), tiles(original)
    strength = (real ** 2).mean((1, 3), keepdims=True)
    kept = (seen * real).mean((1, 3), keepdims=True) / (strength + 1)
    added = ((seen - np.clip(kept, 0, 1.2) * real) ** 2).mean((1, 3)) > DETAIL ** 2
    return added | ((strength > STRONG ** 2) & (kept < KEPT))[:, 0, :, 0]


def _changes(copies, originals, first: int, last: int, shift: int, rate: int) -> np.ndarray:
    """(frames, rows, columns) of the blocks that differ in the copy's frames first..last."""
    (copy, fine_copy), (original, fine_original) = copies, originals
    off = np.empty((last - first, *copy.shape[1:]), np.float32)
    matched = np.empty(last - first, int)
    for row, place in enumerate(range(first, last)):
        # Another frame rate leaves frames half a step early or late, or one too many.
        choices = [min(max(place + step, 0), len(original) - 1)
                   for step in (shift, shift - 1, shift + 1)]
        nearest = [copy[place] - original[at].astype(np.float32) for at in choices]
        choice = int(np.argmin([np.abs(other).mean() for other in nearest]))
        off[row], matched[row] = nearest[choice], choices[choice]
    changed = (np.abs(off) > SUDDEN).any(1)
    window = min(len(off), max(1, rate // 2))
    total = np.cumsum(np.concatenate([np.zeros_like(off[:1]), off]), 0, dtype=np.float64)
    lasting = (np.abs(total[window:] - total[:-window]) > LASTING * window).any(1)
    for delay in range(window):
        changed[delay:delay + len(lasting)] |= lasting
    starts = {*range(0, len(off) - window, max(1, window // 2)), len(off) - window}
    for start in starts:
        span = slice(start, start + window)
        other = _other_detail(fine_copy[first:last][span], fine_original[matched[span]])
        for row, column in np.argwhere(other):
            top, bottom = row * ROWS // TILES[0], -(-(row + 1) * ROWS // TILES[0])
            changed[span, top:bottom, column * 2:column * 2 + 2] = True
    return changed


def _other_sound(copy: np.ndarray, original: np.ndarray, start: float, end: float,
                 later: float) -> list[tuple[float, float]]:
    """Seconds of copy[start:end] that do not sound like the original `later` seconds on."""
    result = []
    original = np.pad(original, LAG)
    for at in np.arange(start, end - 0.5, 0.5):
        until = min(at + 1, end)
        heard = copy[int(at * RATE):int(until * RATE)]
        low = int((at + later) * RATE)  # LAG samples early, because of the padding
        real = original[max(0, low):max(0, low + len(heard) + 2 * LAG)]
        if not len(heard) or len(real) < len(heard):
            loud = [np.sqrt((part ** 2).mean()) > SILENT for part in (heard, real) if len(part)]
            if any(loud):
                result.append((at, until))
            continue
        heard = heard - heard.mean()
        power = np.convolve(real ** 2, np.ones(len(heard), np.float32), 'valid')
        if max(np.sqrt((heard ** 2).mean()), np.sqrt(np.median(power) / len(heard))) <= SILENT:
            continue
        size = 1 << (len(real) + len(heard)).bit_length()
        product = np.fft.irfft(np.fft.rfft(real, size) * np.conj(np.fft.rfft(heard, size)),
                               size)[:len(power)]
        alike = product / np.sqrt(np.maximum(power, 1) * max(1.0, float((heard ** 2).sum())))
        if alike.max() < ALIKE:
            result.append((at, until))
    return result


def _merged(spans: list[tuple[float, float]]) -> tuple[tuple[float, float], ...]:
    result = []
    for start, end in sorted(spans):
        if result and start <= result[-1][1]:
            result[-1] = result[-1][0], max(float(end), result[-1][1])
        else:
            result.append((float(start), float(end)))
    return tuple(result)


def compare(video: str | Path, original: str | Path) -> Comparison:
    """Compare a local copy or clip with a local original, which must come from a source you
    trust. Finds the clip in the original by its pictures, so neither needs a mark.

    Very small or faint changes can go unnoticed (docs/signing.md)."""
    path, source = Path(video).resolve(strict=True), Path(original).resolve(strict=True)
    rate = frame_rate(source)
    with tempfile.TemporaryFile() as one, tempfile.TemporaryFile() as other:
        return _compare(_pictures(path, rate, one), _pictures(source, rate, other),
                        _sound(path), _sound(source), rate)


def _compare(copies, originals, copy_sound, real_sound, rate: int) -> Comparison:
    copy, real = copies[0], originals[0]
    shifts = _shifts(copy, real, rate)
    parts, different, missing, sound = [], [], [], []
    row = 0
    while row < len(shifts):
        after = row + 1
        while after < len(shifts) and shifts[after] == shifts[row]:
            after += 1
        first, last, shift = row * rate, after * rate, shifts[row]
        if after == len(shifts):
            last = len(copy)
        row = after
        if shift is None:
            missing.append((first / rate, last / rate))
            continue
        parts.append(Part(first / rate, last / rate, (first + shift) / rate))
        blocks = _changes(copies, originals, first, last, shift, rate)
        for begin, end in _join(blocks.any((1, 2))):
            rows, columns = (np.flatnonzero(blocks[begin:end].any(axis)) for axis in
                             ((0, 2), (0, 1)))
            different.append(Difference((first + begin) / rate, (first + end) / rate, (
                float(columns[0] / COLUMNS), float(rows[0] / ROWS),
                float((columns[-1] + 1) / COLUMNS), float((rows[-1] + 1) / ROWS))))
        if len(copy_sound) or len(real_sound):
            sound += _other_sound(copy_sound, real_sound, first / rate, last / rate, shift / rate)
    return Comparison(tuple(parts), tuple(different), _merged(missing), _merged(sound),
                      len(copy) / rate)
