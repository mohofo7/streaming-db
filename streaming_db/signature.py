"""Signed origin marks: every two seconds of the video carry the creator's Ed25519 signature.

One signature covers the origin text, where the two seconds sit in the video, and the picture
itself: the mean brightness of each cell of a 40x15 grid over that time, in steps of STEP.
The steps are not in the mark. The reader measures them again from the pictures it was given,
so a mark copied onto other pictures does not verify. One mark bit per cell picks the rounding
that keeps the cell away from a step's edge, which is what lets a re-encoded copy pass.

What a match does and does not prove is measured in docs/signing.md.
"""
import base64
import binascii
import hashlib
import itertools
import struct
import subprocess
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path

import numpy as np
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .origin import CODEC, NoOrigin, _votes, origin_bytes
from .packet import BODY_SIZE, CODEWORD_SIZE, HEADER, MAX_PAYLOAD, IntegrityError
from .packet import decode_packet, encode_packet

KIND = 6
ROWS, COLUMNS = 15, 40  # cells of whole 8x8 blocks on the mark's grid: marks do not move them
CELLS = ROWS * COLUMNS
STEP = 12.0  # luma levels; a cell may drift by at least STEP / 4 before its step changes
SPAN = 2  # seconds that share one mark and signature
SIGNATURE = 64
MAX_SIGNED_ORIGIN = MAX_PAYLOAD - SIGNATURE - CELLS // 8  # UTF-8 bytes
ID = struct.Struct('>8s4sHH')  # video, key hint, number of this span, spans in the video
DOMAIN = b'streaming-db signed origin v1\0'


def generate_signing_key() -> bytes:
    """A new Ed25519 private key (32 bytes). Whoever has it can sign as you."""
    return Ed25519PrivateKey.generate().private_bytes_raw()


def public_key(signing_key: bytes) -> bytes:
    """The key to publish, so that others can check your videos."""
    return _private(signing_key).public_key().public_bytes_raw()


def parse_key(text: str) -> bytes:
    """Decode a base64 signing key or public key."""
    try:
        key = base64.b64decode(text.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError('Key must be base64 text') from exc
    if len(key) != 32:
        raise ValueError('Key must be 32 bytes')
    return key


def _private(key: bytes) -> Ed25519PrivateKey:
    if type(key) is not bytes or len(key) != 32:
        raise ValueError('Signing key must be 32 bytes')
    return Ed25519PrivateKey.from_private_bytes(key)


def _hint(public: bytes) -> bytes:
    return hashlib.sha256(public).digest()[:4]


def _cells(luma: np.ndarray) -> np.ndarray:
    """Mean of each cell of one frame."""
    height, width = luma.shape
    return luma.reshape(ROWS, height // ROWS, COLUMNS, width // COLUMNS).mean(
        (1, 3), dtype=np.float64).ravel()


def _steps(means: np.ndarray, shifted: np.ndarray) -> np.ndarray:
    return np.floor((means + shifted * STEP / 2) / STEP).astype(np.uint8)


def _message(identity: bytes, body: bytes, steps: np.ndarray) -> bytes:
    return DOMAIN + identity + body + steps.tobytes()


@dataclass(frozen=True)
class SignedOrigin:
    """Pass as `origin=` to `encode`: the text, signed into every SPAN seconds of the
    video. A last lone second stays unsigned."""
    text: str
    signing_key: bytes = field(repr=False)

    def __post_init__(self):
        origin_bytes(self.text, MAX_SIGNED_ORIGIN)
        _private(self.signing_key)

    def codeword(self, video: bytes, number: int, spans: int, frames) -> bytes:
        """The mark of one span, from its 1280x720 luma frames before marking."""
        means = np.mean([_cells(luma) for luma in frames], axis=0)
        shifted = np.abs(means % STEP - STEP / 2) > STEP / 4  # closer to a step's edge
        private = _private(self.signing_key)
        identity = ID.pack(video, _hint(private.public_key().public_bytes_raw()),
                           number, spans)
        body = np.packbits(shifted).tobytes() + self.text.encode()
        signature = private.sign(_message(identity, body, _steps(means, shifted)))
        return encode_packet(KIND, identity, signature + body)


@dataclass(frozen=True)
class Stretch:
    """Consecutive signed seconds: `start`..`end` in the checked file, in seconds, show
    second `original` onwards of the signed video."""
    start: float
    end: float
    original: int
    text: str
    video: str  # random ID the writer gave this encode
    video_seconds: int


@dataclass(frozen=True)
class SignatureCheck:
    """What the signature fits. It says nothing about any time outside `matched`, and only the
    coarse picture is signed: a skilled forger can change detail inside it (docs/signing.md)."""
    matched: tuple[Stretch, ...]
    changed: tuple[float, ...]  # times whose mark names this key but does not fit the picture
    other_key: bool  # some marks name another key
    duration: float  # seconds of the file that were checked

    @property
    def unbroken(self) -> bool:
        """One unbroken stretch, but for less than SPAN at each end, which a cut leaves."""
        return (len(self.matched) == 1 and self.matched[0].start < SPAN
                and self.duration - self.matched[0].end < SPAN)


@dataclass(frozen=True)
class _Mark:
    at: int  # first frame, judged by the votes
    grid: int  # first frame, judged by the other marks of the same video too
    codeword: bytes
    identity: bytes
    payload: bytes
    clarity: float = 0.0  # how well the frames at `at` agree with the mark

    @property
    def number(self) -> int:
        return ID.unpack(self.identity)[2]

    def numbered(self, number: int) -> bytes:
        video, hint, _, spans = ID.unpack(self.identity)
        return ID.pack(video, hint, number, spans)


VOTE_SCALE = 8  # votes are at most 15; kept as int8
MAX_CHECKED = 3600  # seconds of a file
NUDGES = (0, 1, -1, 2, -2)  # frames the measured start of a span may be off
# Bits no other mark shares, but by chance: the signature, checksum and Reed-Solomon bytes.
OWN = np.repeat(np.r_[np.zeros(HEADER.size), np.ones(SIGNATURE),
                      np.zeros(MAX_PAYLOAD - SIGNATURE),
                      np.ones(CODEWORD_SIZE - BODY_SIZE + 4)], 8).astype(np.float32)
DOUBTFUL = 6  # cells nearest a step's edge that are tried on both sides


LIMITS = ('-v', 'error', '-protocol_whitelist', 'file,pipe')


def frame_rate(path: Path) -> int:
    """Whole frames per second to read a local video at: its own rate, halved until 30 or less."""
    probe = subprocess.run([
        'ffprobe', *LIMITS, '-select_streams', 'v:0', '-show_entries', 'stream=avg_frame_rate',
        '-of', 'csv=p=0', str(path)], capture_output=True, text=True, timeout=60)
    try:
        rate = round(Fraction(probe.stdout.split()[0].strip(',')))
        if rate < 1:
            raise ValueError('No frame rate')
    except (IndexError, ValueError, ZeroDivisionError) as exc:
        raise NoOrigin(f'{path.name} is not a readable video') from exc
    while rate > 30:
        rate = (rate + 1) // 2
    return rate


def _read(video: str | Path) -> tuple[int, np.ndarray, np.ndarray]:
    """Frame rate, and each frame's votes and cell means."""
    path = Path(video).resolve(strict=True)
    rate = frame_rate(path)
    width, height = CODEC.base
    votes, cells = [], []
    with subprocess.Popen([
        'ffmpeg', *LIMITS, '-max_alloc', '67108864', '-t', str(MAX_CHECKED), '-i', str(path),
        '-map', '0:v:0', '-vf', f'fps={rate},scale={width}:{height}:flags=area:out_range=tv,'
        'format=yuv420p,extractplanes=y', '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1',
    ], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as decoder:
        while len(raw := decoder.stdout.read(width * height)) == width * height:
            frame = np.frombuffer(raw, np.uint8).reshape(height, width)
            votes.append(np.rint(_votes(frame) * VOTE_SCALE).astype(np.int8))
            cells.append(_cells(frame).astype(np.float32))
    if not votes:
        raise NoOrigin(f'{path.name} is not a readable video')
    if len(votes) >= MAX_CHECKED * rate:
        raise ValueError(f'{path.name} is too long to check; cut it below an hour')
    return rate, np.array(votes), np.array(cells)


def _bits(codeword: bytes) -> np.ndarray:
    return np.unpackbits(np.frombuffer(codeword, np.uint8))


def _decode(scores: np.ndarray, known: bytes = b'', tail: bytes = b'') -> tuple | None:
    """(codeword, identity, payload) of a signed mark. `known` and `tail` are bytes it must share
    with a mark already read: its header, and its text up to the end of the payload."""
    raw = np.packbits(scores > 0).tobytes()
    if known:
        end = HEADER.size + MAX_PAYLOAD
        raw = known + raw[len(known):end - len(tail)] + tail + raw[end:]
    try:
        packet = decode_packet(raw)
        if packet.kind != KIND or len(packet.payload) <= SIGNATURE + CELLS // 8:
            return None
        text = packet.payload[SIGNATURE + CELLS // 8:].decode()
    except (IntegrityError, UnicodeError):
        return None
    if not text.isprintable():
        return None
    return (encode_packet(KIND, packet.snapshot, packet.payload), packet.snapshot,
            packet.payload)


def _place(votes: np.ndarray, span: int, near: int, codeword: bytes) -> tuple[int, float]:
    """First of the `span` frames around `near` that agree most with a decoded mark, and how
    well they do."""
    low = near - span
    inside = votes[max(0, low):low + 3 * span].astype(np.float32)
    signs = _bits(codeword) * 2.0 - 1
    share = (inside @ (signs * OWN)) / (np.abs(inside) @ OWN + 1e-6)
    agreement = np.zeros(3 * span)  # nothing known about frames outside the file
    first = max(0, low) - low
    # Frames of other marks agree by chance only: less than nothing, so that a span the cut
    # left partial is placed partly outside the file.
    agreement[first:first + len(share)] = share - 0.2
    runs = np.convolve(agreement, np.ones(span), 'valid')
    return low + int(runs.argmax()), float(runs.max())


def _marks(votes: np.ndarray, span: int) -> list[_Mark]:
    found = {}
    for start in range(0, max(1, len(votes) - span // 2), max(1, span // 8)):
        if decoded := _decode(votes[start:start + span].sum(0, dtype=np.float32)):
            at, clarity = _place(votes, span, start, decoded[0])
            found.setdefault((decoded[0], round(at / span * 2)), _Mark(at, at, *decoded, clarity))
    # The spans of one piece of video lie on one grid. That corrects a place misjudged
    # because old marks shine through after a cut, and finds marks a re-encode damaged: they
    # share their text and video ID with the others, and filling those in leaves the
    # Reed-Solomon code more room for the rest.
    grids = {}
    for mark in found.values():
        grids.setdefault(mark.identity[:12], []).append(mark)
    result = []
    for marks in grids.values():
        places = [mark.at - mark.number * span for mark in marks]
        support = [sum(abs(place - other) <= 1 for other in places) for place in places]
        zero = places[max(range(len(marks)), key=lambda i: (support[i], marks[i].clarity))]
        # A place that no other mark shares is doubtful, unless it is far off: then it is a
        # piece of the video put somewhere else.
        marks = [replace(mark, grid=zero + mark.number * span)
                 if count == 1 and abs(place - zero) < span else mark
                 for mark, place, count in zip(marks, places, support)]
        sample = marks[0]
        head, tail = HEADER.size, HEADER.size + SIGNATURE + CELLS // 8
        inside = range(max(0, -(zero // span)), min(ID.unpack(sample.identity)[3],
                                                    (len(votes) - zero) // span))
        for number in inside:
            start = zero + number * span
            if any(abs(start - mark.grid) < span / 2 for mark in marks):
                continue
            known = sample.codeword[:6] + sample.numbered(number) + sample.codeword[22:head]
            window = votes[start:start + span]
            for part in (window, window[span // 2:], window[:span // 2], window[span // 4:]):
                if decoded := _decode(part.sum(0, dtype=np.float32), known,
                                      sample.codeword[tail:head + MAX_PAYLOAD]):
                    marks.append(_Mark(start, start, *decoded))
                    break
        result += marks
    return sorted(result, key=lambda mark: mark.grid)


def _complete(mark: _Mark, cells: np.ndarray, span: int) -> bool:
    """False for a span that a cut left partial."""
    slack = max(NUDGES)
    return -slack <= mark.grid <= len(cells) - span + slack


def _fits(mark: _Mark, cells: np.ndarray, span: int, public: Ed25519PublicKey) -> int | None:
    """The first of the frames for whose pictures the signature holds."""
    signature, body = mark.payload[:SIGNATURE], mark.payload[SIGNATURE:]
    shifted = np.unpackbits(np.frombuffer(body[:CELLS // 8], np.uint8))
    if not _complete(mark, cells, span):
        return None
    near = [place + nudge for place in (mark.grid, mark.at) for nudge in NUDGES]
    wide = range(mark.grid - span // 2, mark.grid + span // 2)  # for a mark judged by poor frames
    for start in dict.fromkeys([*near, *wide]):
        if start < 0 or start + span > len(cells):
            continue
        means = cells[start:start + span].mean(0, dtype=np.float64)
        steps = _steps(means, shifted).astype(np.int64)
        offset = (means + shifted * STEP / 2) % STEP
        doubtful = np.argsort(np.minimum(offset, STEP - offset))[:DOUBTFUL]
        other = np.where(offset < STEP / 2, -1, 1)
        for count in range(3 if start in near else 2):
            for flips in itertools.combinations(doubtful, count):
                tried = steps.copy()
                tried[list(flips)] += other[list(flips)]
                try:
                    public.verify(signature, _message(mark.identity, body,
                                                      tried.astype(np.uint8)))
                    return start
                except InvalidSignature:
                    pass
    return None


def check_signature(video: str | Path, public: bytes) -> SignatureCheck:
    """Check a local video file, or any clip cut from it and re-encoded, against a public key.

    Raises NoOrigin when it finds no signed mark at all. See docs/signing.md for what a
    match proves: the text, the place in the video and a coarse picture, not fine detail,
    colour or sound.
    """
    if type(public) is not bytes or len(public) != 32:
        raise ValueError('Public key must be 32 bytes')
    key = Ed25519PublicKey.from_public_bytes(public)
    rate, votes, cells = _read(video)
    span = rate * SPAN
    marks = _marks(votes, span)
    if not marks:
        raise NoOrigin(f'No signed origin found in {Path(video).name}')
    fitting, changed, other_key = {}, [], False
    for mark in marks:
        if ID.unpack(mark.identity)[1] != _hint(public):
            other_key = True
        elif (start := _fits(mark, cells, span, key)) is not None:
            fitting[start] = mark
        elif _complete(mark, cells, span):
            changed.append(max(0, mark.grid) / rate)
    matched, previous = [], None
    for start, mark in sorted(fitting.items()):
        video_id, _, number, spans = ID.unpack(mark.identity)
        begin = start / rate
        if (previous is not None and mark.identity == previous[1].numbered(
                previous[1].number + 1) and abs(start - previous[0] - span) <= 2):
            matched[-1] = replace(matched[-1], end=begin + SPAN)
        else:
            matched.append(Stretch(
                begin, begin + SPAN, number * SPAN,
                mark.payload[SIGNATURE + CELLS // 8:].decode(), video_id.hex(), spans * SPAN))
        previous = start, mark
    return SignatureCheck(tuple(matched), tuple(changed), other_key, len(cells) / rate)


def claimed_origin(video: str | Path) -> str:
    """The text of a signed video, without checking who signed it."""
    rate, votes, _ = _read(video)
    marks = _marks(votes, rate * SPAN)
    if not marks:
        raise NoOrigin(f'No origin mark found in {Path(video).name}')
    return marks[0].payload[SIGNATURE + CELLS // 8:].decode()
