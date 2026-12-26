"""The origin mark: one short text in every frame, so any piece cut from the video still has it.

Records live in numbered one-second windows behind an index, and a cut breaks both. The origin
mark has its own coefficient pairs and the same bits in every frame, so reading it needs no
index, no window alignment and no original frame rate: frames from anywhere add up.
"""
import subprocess
from pathlib import Path

import numpy as np

from .codec import DCTCodec, Profile
from .packet import CODEWORD_SIZE, MAX_PAYLOAD, IntegrityError, decode_packet, encode_packet

MAX_ORIGIN = MAX_PAYLOAD  # UTF-8 bytes
KIND = 5
# On the 640x360 grid, so 480p and 360p reposts still carry it, with pairs no record profile
# on that grid uses. Not in codec.PROFILES: it never carries records.
CODEC = DCTCodec(Profile('origin', ((2, 4, 4, 2), (1, 4, 4, 1)), 3, 20.0, 1, scale=2))
CHUNK = 60  # frames added up before each attempt
VOTE = 5.0  # cap on one coefficient pair's say, so that strong picture detail cannot shout


class NoOrigin(IntegrityError):
    """The video carries no readable origin mark."""


def origin_bytes(text: str, limit: int = MAX_ORIGIN) -> bytes:
    if not isinstance(text, str) or not text or not text.isprintable():
        raise ValueError('Origin must be non-empty printable text')
    raw = text.encode()
    if len(raw) > limit:
        raise ValueError(f'Origin must be at most {limit} UTF-8 bytes, not {len(raw)}')
    return raw


def origin_codeword(text: str) -> bytes:
    return encode_packet(KIND, bytes(16), origin_bytes(text))


def _votes(frame: np.ndarray) -> np.ndarray:
    """One frame's say on every bit. A re-encode wrecks some frames and spares others; the
    three copies of a bit agree in a spared frame, so that agreement is the frame's weight."""
    copies = np.clip(CODEC._copies(frame), -VOTE, VOTE)
    votes, power = copies.sum(1), (copies ** 2).sum()
    agreement = ((votes ** 2).sum() - power) / ((copies.shape[1] - 1) * power + 1e-6)
    return max(0.0, agreement) ** 2 * votes


def _decode(scores: np.ndarray) -> str | None:
    try:
        packet = decode_packet(np.packbits(scores > 0).tobytes())
        text = packet.payload.decode()
    except (IntegrityError, UnicodeError):
        return None
    # The text comes from an untrusted video and is likely to reach a terminal.
    return text if packet.kind == KIND and text.isprintable() and text else None


def read_origin(video: str | Path) -> str:
    """The origin text of a local video file, or of any clip cut from it and re-encoded.

    The text says what the writer claimed, not who the writer was. A signed one is read too,
    but only `signature.check_signature` checks it.
    """
    path = Path(video).resolve(strict=True)
    width, height = CODEC.base
    size = width * height
    total = np.zeros(CODEWORD_SIZE * 8, dtype=np.float64)
    with subprocess.Popen([
        'ffmpeg', '-v', 'error', '-max_alloc', '67108864', '-protocol_whitelist', 'file,pipe',
        '-i', str(path), '-map', '0:v:0', '-vf',
        f'scale={width}:{height}:flags=area,format=gray',
        '-fps_mode', 'passthrough', '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1',
    ], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as decoder:
        try:
            while raw := decoder.stdout.read(size * CHUNK):
                frames = np.frombuffer(raw, np.uint8, len(raw) // size * size)
                chunk = np.zeros_like(total)
                for frame in frames.reshape(-1, height, width):
                    chunk += _votes(frame)
                total += chunk
                # One clean stretch is enough; a long poor one adds up instead.
                for scores in (chunk, total):
                    if text := _decode(scores):
                        return text
        finally:
            decoder.kill()
    from .signature import claimed_origin  # imports this module

    return claimed_origin(path)
