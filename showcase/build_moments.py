"""Build the recipe video behind showcase/public/moments.html.

    pip install pillow
    python showcase/build_moments.py OUT_DIR    # then copy OUT_DIR/recipe.mp4 to public/media/

Every step of the recipe is a record tied to the second in which the drawing shows it. The
script checks that each one reads back exactly from the finished file. The records are not
encrypted on purpose, so that any visitor's browser can read them.
"""
import argparse
import math
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'showcase')]
from build_mux import HEIGHT, WIDTH, render  # noqa: E402

from streaming_db.dataset import Dataset  # noqa: E402
from streaming_db.model import ModelSchema, ModelStore  # noqa: E402
from streaming_db.providers.base import as_mp4  # noqa: E402
from streaming_db.store import VideoStore  # noqa: E402

SECONDS = 44


@dataclass
class Step:
    name: str
    at: float  # second of the video
    amount: float | None  # for four people
    unit: str
    tip: str


SCHEMA = ModelSchema(Step, 'name', moment='at')
STEPS = [
    Step('Flour', 7.0, 200.0, 'g', 'Sift it, so there are no lumps.'),
    Step('Milk', 11.0, 250.0, 'ml', 'Pour slowly and keep stirring.'),
    Step('Eggs', 15.0, 2.0, '', 'Crack them into the middle.'),
    Step('Butter', 19.0, 30.0, 'g', 'Melted, not hot.'),
    Step('Whisk', 23.0, None, '', 'Stop when it is just smooth.'),
    Step('Fry', 28.0, 60.0, 'ml each', 'Medium heat, about two minutes.'),
    Step('Flip', 33.0, None, '', 'Turn it when bubbles open on top.'),
    Step('Serve', 38.0, 8.0, 'pancakes', 'Stack them and add syrup.'),
]
FIELD, SHADE, WHITE, PAPER = (44, 52, 214), (30, 36, 160), (244, 244, 240), (222, 222, 232)
CREAM, YOLK, BROWN, INK = (250, 236, 200), (248, 186, 60), (206, 134, 62), (22, 22, 34)
SYRUP, STEEL = (140, 70, 24), (178, 182, 206)
X, RIM = 860, 400  # the bowl sits right of centre: the page puts its card on the left


def ease(t, start, length):
    """0 before `start`, 1 after `start + length`, smooth in between."""
    u = min(max((t - start) / length, 0), 1)
    return u * u * (3 - 2 * u)


def draw(t):
    from PIL import Image, ImageDraw  # only building needs Pillow
    s = 2  # supersample
    image = Image.new('RGB', (WIDTH * s, HEIGHT * s), FIELD)
    pen = ImageDraw.Draw(image)

    def oval(x, y, rx, ry, color):
        pen.ellipse([v * s for v in (x - rx, y - ry, x + rx, y + ry)], fill=color)

    def shape(points, color, x=0, y=0, angle=0):
        c, n = math.cos(angle), math.sin(angle)
        pen.polygon([((x + px * c - py * n) * s, (y + px * n + py * c) * s) for px, py in points],
                    fill=color)

    def box(w, h):
        return [(-w, -h), (w, -h), (w, h), (-w, h)]

    pen.rectangle([0, 600 * s, WIDTH * s, HEIGHT * s], fill=SHADE)
    at = {step.name: step.at for step in STEPS}
    slide = ease(t, at['Fry'] - 1.4, 1.2) * 900  # the bowl leaves, the pan arrives
    if slide < 900:
        x = X + slide
        level = sum(ease(t, at[name] + 0.8, 2) for name in ('Flour', 'Milk', 'Eggs', 'Butter')) / 4
        pen.rectangle([v * s for v in (x - 90, RIM + 188, x + 90, RIM + 206)], fill=PAPER)
        pen.chord([v * s for v in (x - 240, RIM - 200, x + 240, RIM + 200)], 0, 180, fill=WHITE)
        oval(x, RIM, 240, 62, WHITE)
        oval(x, RIM, 226, 54, STEEL)
        if level:
            stir = ease(t, at['Whisk'], 1)
            rx, ry, y = 130 + 80 * level, 20 + 24 * level, RIM + 30 - 24 * level
            oval(x, y, rx, ry, CREAM if t > at['Milk'] else WHITE)
            for i in range(2):  # yolks, until the whisk breaks them
                drop = ease(t, at['Eggs'] + 0.3 * i, 0.9)
                if 1 == drop and stir < 1:
                    oval(x - 60 + 110 * i, y, 34 * (1 - stir), 15 * (1 - stir), YOLK)
            melt = ease(t, at['Butter'] + 0.9, 3)
            if t > at['Butter'] + 0.9 and stir < 1:
                oval(x, y + 8, 30 + 60 * melt, 8 + 8 * melt, YOLK)
            if stir:
                for i in range(3):
                    turn = t * 7 - i * 0.7
                    oval(x + math.cos(turn) * rx * .6, y + math.sin(turn) * ry * .6, 26, 7, WHITE)

        def visit(name, stay):  # 0 outside, 1 in place over the bowl
            return ease(t, at[name], 0.7) - ease(t, at[name] + stay, 0.7)

        near = visit('Flour', 2.6)
        if near:
            tilt = near * 2.2
            if 0.8 < t - at['Flour'] < 2.7:
                for i in range(26):
                    fall = (t * 1.6 + i * 0.37) % 1
                    oval(x + 6 + math.sin(i * 2.4) * (12 + 34 * fall), 170 + fall * 220,
                         7 + i % 3 * 3, 7 + i % 3 * 3, WHITE)
            shape([(-58, -80), (58, -80), (66, 80), (-66, 80)], CREAM, x + 100, -140 + near * 250,
                  -tilt)
            shape(box(50, 26), BROWN, x + 100, -140 + near * 250, -tilt)
        near = visit('Milk', 2.6)
        if near:
            y0 = -160 + near * 270
            if 0.8 < t - at['Milk'] < 2.7:
                pen.rectangle([v * s for v in (x - 9, 150, x + 9, RIM + 20)], fill=WHITE)
            shape([(-46, -60), (46, -60), (46, 90), (-46, 90)], WHITE, x + 120, y0, -1.9 * near)
            shape([(-22, -110), (22, -110), (46, -60), (-46, -60)], WHITE, x + 120, y0,
                  -1.9 * near)
            shape(box(46, 24), STEEL, x + 120, y0, -1.9 * near)
        for i in range(2):
            fall = ease(t, at['Eggs'] + 0.3 * i, 0.9)
            if 0 < fall < 1:
                oval(x - 60 + 110 * i, -60 + fall * 460, 34, 44, CREAM)
                oval(x - 60 + 110 * i, -52 + fall * 460, 16, 18, YOLK)
        fall = ease(t, at['Butter'], 0.9)
        if 0 < fall < 1:
            shape(box(46, 26), YOLK, x, -60 + fall * 450, 0.5 - fall)
            shape([(-46, -26), (46, -26), (36, -40), (-36, -40)], CREAM, x, -60 + fall * 450,
                  0.5 - fall)
        near = ease(t, at['Whisk'], 0.7)
        if near:
            wx, wy = x + math.cos(t * 7) * 90 * near, -260 + near * 480 + math.sin(t * 7) * 14
            shape(box(11, 110), INK, wx + 40, wy - 90, 0.35)
            for w in (46, 26, 8):
                pen.ellipse([v * s for v in (wx - w, wy, wx + w, wy + 170)], outline=STEEL,
                            width=7 * s)
    if slide > 0:
        serve = ease(t, at['Serve'] - 1, 0.9)
        x, y = X - 900 + slide + serve * 900, 470
        if serve < 1:
            shape(box(170, 17), INK, x + 380, y + 6, -0.05)
            oval(x, y + 14, 252, 78, INK)
            oval(x, y, 252, 76, (52, 54, 74))
            oval(x, y + 4, 214, 60, INK)
            grow = ease(t, at['Fry'], 1.2)
            if 0 < t - at['Fry'] < 1.1:
                pen.rectangle([v * s for v in (x - 8, 0, x + 8, y)], fill=CREAM)
            up = min(max((t - at['Flip']) / 1.4, 0), 1)
            lift, spin = 4 * up * (1 - up) * 300, up * math.pi
            done = t > at['Flip'] + 0.7
            if grow:
                color = BROWN if done else CREAM
                ry = 40 * grow * abs(math.cos(spin)) + 7
                oval(x, y - lift + 10, 156 * grow, ry, SYRUP if done else BROWN)
                oval(x, y - lift, 156 * grow, ry, color)
                if not done and not lift:
                    for i in range(9):
                        if t > at['Fry'] + 1.8 + i * 0.3:
                            oval(x + math.cos(i * 2.4) * (24 + 11 * i),
                                 y + math.sin(i * 2.4) * (6 + 3 * i), 9, 4, YOLK)
        near = ease(t, at['Serve'] - 0.6, 0.8)
        if near:
            px = X - 900 + near * 900
            oval(px, 566, 270, 48, PAPER)
            oval(px, 556, 270, 46, WHITE)
            top = 540
            for i in range(6):
                fall = ease(t, at['Serve'] + i * 0.22, 0.45)
                if fall:
                    top = 540 - i * 30
                    y = top - (1 - fall) * 400
                    oval(px + (-1) ** i * 6, y + 12, 170, 40, SYRUP)
                    oval(px + (-1) ** i * 6, y, 170, 40, BROWN)
            pour = ease(t, at['Serve'] + 2, 1.6)
            if pour:
                if t < at['Serve'] + 3.6:
                    pen.rectangle([v * s for v in (px - 6, 0, px + 6, top)], fill=SYRUP)
                oval(px, top - 4, 40 + 100 * pour, 10 + 20 * pour, SYRUP)
                for dx, length in ((-120, 90), (-30, 130), (70, 70), (128, 110)):
                    pen.rounded_rectangle([v * s for v in (px + dx - 9, top, px + dx + 9,
                                                           top + 20 + length * pour)],
                                          radius=9 * s, fill=SYRUP)
                shape(box(30, 20), YOLK, px, top - 24)
                shape([(-30, -20), (30, -20), (22, -30), (-22, -30)], CREAM, px, top - 24)
    return image.resize((WIDTH, HEIGHT), Image.LANCZOS)


def build(out):
    out.mkdir(parents=True)
    cover, video = out / 'cover.mp4', out / 'recipe.mp4'
    render(draw, SECONDS, cover)
    records = {SCHEMA.key(step.name): SCHEMA.encode(step) for step in STEPS}
    dataset = Dataset.create(out / 'data', cover, records,
                             moments={SCHEMA.key(step.name): step.at for step in STEPS})
    if ModelStore.open(dataset, SCHEMA, key=None).between(0, SECONDS) != STEPS:
        raise SystemExit('The steps did not read back in order')
    snapshot = out / 'data' / dataset.versions()[-1]['path']
    with as_mp4(snapshot) as remuxed:
        video.write_bytes(Path(remuxed).read_bytes())
    store = VideoStore(snapshot / 'video.m3u8', mode='embedded')  # as the page reads it
    if store.scan() != records:
        raise SystemExit(f'{video} loses records')
    for entry in store.directory().entries:
        print(f'{entry.key:8} moment {entry.moment:g} s, stored in second {entry.start}')
    return video


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('out', type=Path, help='new folder for the built files')
    video = build(parser.parse_args().out)
    print(video, video.stat().st_size, 'bytes')


if __name__ == '__main__':
    main()
