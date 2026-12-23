"""Build the video behind the live Mux page (showcase/public/mux.html), and upload it.

    pip install pillow
    python showcase/build_mux.py OUT_DIR             # OUT_DIR/planets.mp4, nothing leaves the machine
    MUX_TOKEN_ID=... MUX_TOKEN_SECRET=... \\
        python showcase/build_mux.py OUT_DIR --upload

--upload sends that file to Mux, reads every record back from the Mux stream with the Python
reader, and only then writes the public playback ID to public/media/mux.json. The records are
stored without encryption on purpose, so that any visitor's browser can read them.
"""
import argparse
import json
import math
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from streaming_db.model import MAX_VALUE, ModelSchema  # noqa: E402
from streaming_db.providers.base import as_mp4  # noqa: E402
from streaming_db.store import VideoStore, encode  # noqa: E402

CONFIG = ROOT / 'showcase' / 'public' / 'media' / 'mux.json'
SECONDS, FPS, WIDTH, HEIGHT = 20, 24, 1280, 720


@dataclass
class Planet:
    name: str
    radius_km: float
    year_days: float
    rings: bool


SCHEMA = ModelSchema(Planet, 'name')
# Mean radius: JPL planetary physical parameters. Orbit period and rings: NASA NSSDC fact sheet.
PLANETS = [
    Planet('Mercury', 2439.4, 88.0, False), Planet('Venus', 6051.8, 224.7, False),
    Planet('Earth', 6371.0, 365.2, False), Planet('Mars', 3389.5, 687.0, False),
    Planet('Jupiter', 69911.0, 4331.0, True), Planet('Saturn', 58232.0, 10747.0, True),
    Planet('Uranus', 25362.0, 30589.0, True), Planet('Neptune', 24622.0, 59800.0, True),
]
RECORDS = {SCHEMA.key(p.name): SCHEMA.encode(p, max_size=MAX_VALUE) for p in PLANETS}

FIELD, LINE, WHITE = (44, 52, 214), (122, 128, 236), (244, 244, 240)
COLORS = [(190, 190, 196), (240, 208, 140), (120, 196, 240), (236, 112, 84),
          (232, 184, 140), (240, 216, 160), (160, 228, 228), (120, 150, 250)]


def draw(t):
    """One frame: the eight planets on their orbits, seen at a tilt. Not to scale."""
    from PIL import Image, ImageDraw  # only building needs Pillow
    s = 2  # supersample
    image = Image.new('RGB', (WIDTH * s, HEIGHT * s), FIELD)
    pen = ImageDraw.Draw(image)
    cx, cy = WIDTH * s / 2, HEIGHT * s / 2

    def disc(x, y, r, color):
        pen.ellipse((x - r, y - r, x + r, y + r), fill=color)

    disc(cx, cy, 34 * s, WHITE)
    for i, planet in enumerate(PLANETS):
        a = (88 + i * 68) * s
        b = a * 0.52
        pen.ellipse((cx - a, cy - b, cx + a, cy + b), outline=LINE, width=2 * s)
        angle = i * 2.4 + t * 2 * math.pi / (6 * (planet.year_days / 88) ** 0.35)
        x, y = cx + a * math.cos(angle), cy + b * math.sin(angle)
        r = 4.2 * (planet.radius_km / 1000) ** 0.42 * s
        if planet.name == 'Saturn':
            pen.ellipse((x - r * 1.9, y - r * .55, x + r * 1.9, y + r * .55),
                        outline=WHITE, width=4 * s)
        disc(x, y, r, COLORS[i])
    return image.resize((WIDTH, HEIGHT), Image.LANCZOS)


def render(draw, seconds, cover):
    """Write `draw(t)` for every frame as a BT.709 H.264 cover."""
    ffmpeg = subprocess.Popen(
        ['ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{WIDTH}x{HEIGHT}',
         '-r', str(FPS), '-i', '-', '-vf', 'scale=out_color_matrix=bt709:out_range=tv',
         '-c:v', 'libx264', '-crf', '12', '-preset', 'fast', '-pix_fmt', 'yuv420p',
         '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', str(cover)],
        stdin=subprocess.PIPE)
    for n in range(seconds * FPS):
        ffmpeg.stdin.write(draw(n / FPS).tobytes())
    ffmpeg.stdin.close()
    if ffmpeg.wait():
        raise SystemExit('ffmpeg failed')


def build(out):
    out.mkdir(parents=True)
    cover, video = out / 'cover.mp4', out / 'planets.mp4'
    render(draw, SECONDS, cover)
    with as_mp4(encode(cover, RECORDS, out / 'snapshot')) as remuxed:
        video.write_bytes(Path(remuxed).read_bytes())
    return video


def upload(video):
    from streaming_db.providers.mux import MuxProvider
    provider = MuxProvider()
    asset = provider.upload(video)
    rendition = provider.resolve(asset)
    # Embedded mode: everything comes from the stream, as on the page.
    store = VideoStore(rendition.url, mode='embedded', hosts=rendition.hosts)
    wrong = [key for key, value in RECORDS.items() if store.get(key) != value]
    if wrong:
        raise SystemExit(f'Asset {asset.asset_id} loses {wrong}; mux.json not changed')
    playback = Path(urlsplit(rendition.url).path).stem
    CONFIG.write_text(json.dumps({'playback_id': playback,
                                  'uploaded': time.strftime('%Y-%m-%d', time.gmtime())}) + '\n')
    print(f'{len(RECORDS)}/{len(RECORDS)} records read back from Mux asset {asset.asset_id}')
    print(f'playback ID {playback} written to {CONFIG}')


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('out', type=Path, help='new folder for the built files')
    parser.add_argument('--upload', action='store_true', help='upload to Mux and write mux.json')
    args = parser.parse_args()
    video = args.out / 'planets.mp4'
    if not (args.upload and video.exists()):
        build(args.out)
    print(video, video.stat().st_size, 'bytes')
    if args.upload:
        upload(video)


if __name__ == '__main__':
    main()
