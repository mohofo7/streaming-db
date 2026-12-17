"""Geometric sync for crop and rescale: a known periodic pilot, its estimator, and the warp back.

The pilot is one 128x128 tile of 8x8 pseudo-random ±1 cells (16 px each), repeated over the
1280x720 luma at ±AMPLITUDE/2. Cells start on multiples of 16, so inside every 8x8 block the
pilot is constant: it moves block DC only and never touches the AC pairs that carry data.

A platform that crops, pads or rescales maps an original coordinate x to x' = s * x + t per
axis (pixel-edge coordinates). The reader:
1. whitens the frames (local mean removed, clipped) and flattens their spectrum, so neither
   strong edges nor a periodic cover can outvote the pilot's many spectral lines;
2. shortlists scales from the period lattice in the autocorrelation (shift-invariant);
3. lets a matched filter against the known tile pick and polish (sy, sx), and read t modulo
   one period from the filter's peak;
4. leaves the whole-period ambiguity to the caller, which keeps the candidate that makes the
   data pairs strongest (DCTCodec.locate).
"""

import numpy as np
from scipy.fft import irfft2, rfft2
from scipy.ndimage import affine_transform, map_coordinates, uniform_filter

WIDTH, HEIGHT = 1280, 720
CELL = 16
PERIOD = 128
AMPLITUDE = 4.0
# Received/original size ratios searched: 0.25 (1/4 downscale) .. 1.6 (a 37% crop, upscaled).
MIN_SCALE, MAX_SCALE = 0.25, 1.6
# How far the original edge may move, as a share of the received size, before we give up.
MAX_SHIFT = 0.3
CLIP = 3.0
SPECTRAL_CLIP = 3.0
PAIRS = 6  # scale pairs the matched filter polishes

TILE = np.random.default_rng(0x5D81).choice((-1.0, 1.0), (PERIOD // CELL, PERIOD // CELL))


def pilot() -> np.ndarray:
    """The pilot as float32 luma offsets, HEIGHT x WIDTH."""
    cells = np.kron(TILE, np.ones((CELL, CELL)))
    reps = (-(-HEIGHT // PERIOD), WIDTH // PERIOD)
    return (np.tile(cells, reps)[:HEIGHT, :WIDTH] * AMPLITUDE / 2).astype(np.float32)


PILOT = pilot()


def add_pilot(luma: np.ndarray) -> np.ndarray:
    return np.clip(np.rint(luma.astype(np.float32) + PILOT), 0, 255).astype(np.uint8)


def whiten(frame: np.ndarray, scale: float = 1.0) -> np.ndarray:
    """Local-mean removal and clipping, so strong image edges cannot outvote the pilot."""
    frame = frame.astype(np.float32)
    size = max(3, round(2 * CELL * scale) | 1)
    detail = frame - uniform_filter(frame, size, mode='nearest')
    spread = np.median(np.abs(detail)) * 1.5 + 1e-3
    return np.clip(detail / spread, -CLIP, CLIP)


def _flatten(spectrum: np.ndarray) -> np.ndarray:
    """Divide each frequency by its neighbourhood's mean magnitude and cap the result.

    The pilot is a lattice of many sharp spectral lines; a strongly periodic cover adds a few.
    Capped, every line counts about the same, so the pilot's many lines outvote the cover's."""
    magnitude = np.abs(spectrum)
    local = uniform_filter(magnitude, 9, mode='wrap') + 1e-9
    flat = spectrum / local
    return flat * np.minimum(1.0, SPECTRAL_CLIP / (np.abs(flat) + 1e-9))


def _autocorrelation(white: np.ndarray) -> np.ndarray:
    h, w = white.shape
    spectrum = _flatten(rfft2(white - white.mean(), (2 * h, 2 * w)))
    return irfft2(np.abs(spectrum) ** 2, (2 * h, 2 * w))


def _unbiased(acf: np.ndarray, h: int, w: int) -> np.ndarray:
    """Positive-lag quadrant over overlap area, so long lags do not fade."""
    return acf[:h, :w] / np.outer(h - np.arange(h), w - np.arange(w))


def _lattice(acf: np.ndarray, sy: float, sx: float) -> float:
    """How well the lattice of pilot periods (k * PERIOD * sy, m * PERIOD * sx) fits the
    autocorrelation: peaks minus the half-period troughs around them, so the image's own
    smooth correlation cancels. sy or sx may be None for one axis alone."""
    h, w = acf.shape
    py = PERIOD * sy if sy else None
    px = PERIOD * sx if sx else None
    ky = np.arange(0, int(h * 0.6 // py) + 1) * py if py else np.zeros(1)
    kx = np.arange(0, int(w * 0.6 // px) + 1) * px if px else np.zeros(1)
    y, x = (a.ravel() for a in np.meshgrid(ky, kx, indexing='ij'))
    keep = (y > 0) | (x > 0)
    y, x = y[keep], x[keep]
    if not len(y):
        return -np.inf

    def at(yy, xx):
        return map_coordinates(acf, [np.abs(yy), np.abs(xx)], order=1, mode='constant')
    troughs = []
    if py:
        troughs += [at(y + py / 2, x), at(y - py / 2, x)]
    if px:
        troughs += [at(y, x + px / 2), at(y, x - px / 2)]
    return float((at(y, x) - sum(troughs) / len(troughs)).mean())


def _best(scores: np.ndarray, grid: np.ndarray, count: int) -> list[float]:
    peaks = [i for i in range(1, len(grid) - 1)
             if scores[i] >= scores[i - 1] and scores[i] >= scores[i + 1]]
    return [float(grid[i]) for i in sorted(peaks, key=lambda i: -scores[i])[:count]]


def _template(h: int, w: int, sy: float, sx: float) -> np.ndarray:
    """The received image of the periodic pilot with shift 0, at received pixel centres."""
    ys = (((np.arange(h) + 0.5) / sy) % PERIOD // CELL).astype(int)
    xs = (((np.arange(w) + 0.5) / sx) % PERIOD // CELL).astype(int)
    return TILE[ys[:, None], xs[None, :]]


def _match(spectrum: np.ndarray, h: int, w: int, sy: float, sx: float):
    """(z-score, ty, tx): matched-filter peak against the known tile, shift modulo one period."""
    corr = irfft2(spectrum * np.conj(rfft2(_template(h, w, sy, sx), workers=-1)), (h, w),
                  workers=-1)
    py, px = min(h, int(np.ceil(PERIOD * sy)) + 1), min(w, int(np.ceil(PERIOD * sx)) + 1)
    folded = corr[:py, :px]
    iy, ix = np.unravel_index(np.argmax(folded), folded.shape)
    patch = corr[np.ix_([(iy + d) % h for d in (-1, 0, 1)], [(ix + d) % w for d in (-1, 0, 1)])]

    def vertex(a, b, c):
        denom = a - 2 * b + c
        return 0.5 * (a - c) / denom if denom else 0.0
    z = (folded[iy, ix] - corr.mean()) / (corr.std() + 1e-9)
    return float(z), iy + vertex(*patch[:, 1]), ix + vertex(*patch[1, :])


def candidates(frames) -> list[tuple[float, float, float, float]]:
    """Plausible (scale_y, shift_y, scale_x, shift_x), most likely first."""
    frames = [np.asarray(f, dtype=np.float32) for f in (frames if np.ndim(frames) == 3
                                                         else [frames])]
    h, w = frames[0].shape
    white = sum(whiten(f) for f in frames)
    acf = _unbiased(_autocorrelation(white), h, w)
    grid = np.exp(np.arange(np.log(MIN_SCALE), np.log(MAX_SCALE), 0.002))
    # x has the most periods: its comb alone shortlists sx (and half/double, which a comb
    # confuses). For each, the 2D lattice, which also uses off-axis peaks, shortlists sy.
    xs = _best(np.array([_lattice(acf, None, s) for s in grid]), grid, 6)
    xs = {s * f for s in xs for f in (1 / 2, 1, 2) if MIN_SCALE <= s * f <= MAX_SCALE}
    pairs = [(sy, sx) for sx in xs
             for sy in _best(np.array([_lattice(acf, s, sx) for s in grid]), grid, 3)]
    # A comb fires at multiples of the true period too, and periodic content biases it by a
    # few per cent. So the best lattice pairs, and their 1/2 and 1/3 scales, go to the matched
    # filter against the known tile, which content cannot fake, and it polishes from ±3 %.
    pairs = sorted(pairs, key=lambda p: -_lattice(acf, *p))[:10]
    # y has few periods (720 px), so its comb is the weaker one. Platforms keep the aspect
    # ratio roughly, so also try sy near each sx; polishing walks the last few per cent.
    pairs += [(sx * r, sx) for sx in xs for r in (0.92, 1.0, 1.08) if sx * r >= MIN_SCALE]
    pairs = {(sy * a, sx * b) for sy, sx in pairs for a in (1, 1 / 2, 1 / 3)
             for b in (1, 1 / 2, 1 / 3) if sy * a >= MIN_SCALE and sx * b >= MIN_SCALE}
    spectrum = _flatten(rfft2(white))
    # On 720p-class frames the search runs 2x2-averaged (pilot cells stay >= 8 px); only the
    # final polish and the shift need full resolution.
    h2, w2 = h // 2, w // 2
    small = _flatten(rfft2(white[:h2 * 2, :w2 * 2].reshape(h2, 2, w2, 2).mean((1, 3))))

    if h >= 600:  # 720p-class frames: a scale under 0.5 would mean mostly padding
        pairs = {p for p in pairs if min(p) >= 0.5}
    coarse_ok = h >= 600

    def z(sy, sx, coarse):
        if coarse and coarse_ok:
            return _match(small, h2, w2, sy / 2, sx / 2)[0]
        return _match(spectrum, h, w, sy, sx)[0]

    def polish(sy, sx, steps, coarse):
        best = (z(sy, sx, coarse), sy, sx)
        for step in steps:
            for _ in range(3):  # walk while a neighbour on this step is better
                _, y, x = best
                best = max([best] + [(z(y * a, x * b, coarse), y * a, x * b)
                                     for a, b in ((1 + step, 1), (1 - step, 1),
                                                  (1, 1 + step), (1, 1 - step))])
                if best[1:] == (y, x):
                    break
        return best

    ranked = sorted(((z(sy, sx, True), sy, sx) for sy, sx in pairs), reverse=True)[:PAIRS]
    _, sy, sx = max(polish(sy, sx, (0.03, 0.015, 0.0075), True) for _, sy, sx in ranked)
    best, sy, sx = polish(sy, sx, (0.004, 0.002, 0.001, 0.0005, 0.00025), False)
    # A tile at twice the true period still lines up with every other cell, and on some
    # scalers it wins by a hair. Keep strong half-scale alternatives: the data pairs decide.
    scales = [(sy, sx)] + [(y, x) for y, x in ((sy / 2, sx), (sy, sx / 2), (sy / 2, sx / 2))
                           if min(y, x) >= MIN_SCALE and z(y, x, False) >= 0.5 * best]

    def shifts(t, period, size):
        out = [t + k * period for k in range(-int(size // period) - 1, int(size // period) + 2)]
        return sorted((x for x in out if abs(x) <= MAX_SHIFT * size + period / 2), key=abs)
    out = []
    for sy, sx in scales:
        _, ty, tx = _match(spectrum, h, w, sy, sx)
        out += [(sy, y, sx, x) for y in shifts(ty, PERIOD * sy, h)
                for x in shifts(tx, PERIOD * sx, w)]
    return out

def warp(frame: np.ndarray, geometry) -> np.ndarray:
    """Resample a received frame back onto the original 1280x720 grid (uint8).

    Pixels the platform cropped away become mid-grey, which scores zero for every pair."""
    sy, ty, sx, tx = geometry[:4]
    # Original pixel centre (i + 0.5) lands on received edge coordinate s * (i + 0.5) + t,
    # which is received pixel index s * i + (s / 2 + t - 0.5).
    out = affine_transform(np.asarray(frame, dtype=np.float32), (sy, sx),
                           offset=(sy / 2 + ty - 0.5, sx / 2 + tx - 0.5),
                           output_shape=(HEIGHT, WIDTH), order=1, mode='constant', cval=128.0)
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)

