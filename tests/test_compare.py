"""Comparing a copy with the original: what is the same, and what is not (docs/signing.md)."""
import subprocess

import pytest

from streaming_db.__main__ import main
from streaming_db.compare import compare

X264 = ('-c:v', 'libx264', '-preset', 'veryfast', '-crf', '26', '-threads', '1')
# Two rising or falling tones with a pulse stand in for speech.
VOICE = "aevalsrc='(0.3*sin(2*PI*(200+60*t)*t)+0.2*sin(2*PI*(900-40*t)*t))*(0.6+0.4*sin(9*t))':d=8"
OTHER = "aevalsrc='(0.3*sin(2*PI*(700-50*t)*t)+0.2*sin(2*PI*(300+90*t)*t))*(0.6+0.4*sin(5*t))':d=8"


def ffmpeg(*args):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', *map(str, args)], check=True, timeout=60)


@pytest.fixture(scope='module')
def original(tmp_path_factory):
    path = tmp_path_factory.mktemp('compare') / 'original.mp4'
    ffmpeg('-f', 'lavfi', '-i', 'mandelbrot=size=1280x720:rate=12', '-f', 'lavfi', '-i', VOICE,
           '-t', '8', '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '16', '-pix_fmt',
           'yuv420p', path)
    return path


@pytest.fixture
def edit(original, tmp_path):
    def run(*args, video='null', before=()):
        target = tmp_path / 'copy.mp4'
        ffmpeg(*before, '-i', original, '-vf', video, *X264, *args, target)
        return compare(target, original)
    return run


def test_smaller_clip_is_the_same_and_knows_its_place(edit):
    result = edit('-c:a', 'aac', '-b:a', '64k', video='scale=640:360', before=('-ss', '2.5'))
    assert result.same
    part, = result.parts
    assert (part.start, part.original) == (0, 2.5)
    assert part.end == result.duration == 5.5


@pytest.mark.parametrize('video', ['fps=30', 'eq=brightness=0.02'])
def test_other_frame_rate_or_slight_brightness_is_the_same(edit, video):
    assert edit(video=video).same


def test_changed_area_is_found_in_place_and_time(edit):
    result = edit(video="drawbox=640:360:64:36:red:fill:enable='between(t,3,4.99)'")
    assert not result.same and len(result.parts) == 1 and not result.missing
    change, = result.different
    assert (change.start, change.end) == pytest.approx((3, 5), abs=0.5)
    assert change.area == pytest.approx((0.5, 0.5, 0.55, 0.55), abs=0.05)


def test_one_foreign_frame_is_found(edit):
    result = edit(video="drawbox=0:0:1280:360:white:fill:enable='between(n,40,40)'")
    change, = result.different
    assert change.start <= 40 / 12 < change.end  # reported to within about half a second
    assert change.end - change.start <= 1


def test_detail_is_compared_where_brightness_and_colour_agree(tmp_path):
    # Fine stripes across or down: every block has the same mean.
    for name, across in (('one', 'X'), ('two', 'Y'), ('none', None)):
        level = f'128+60*(2*mod(floor({across}/4),2)-1)' if across else '128'
        ffmpeg('-f', 'lavfi', '-i', 'color=gray:size=1280x720:rate=12:duration=2', '-vf',
               f"geq=lum='if(between(X,320,639)*between(Y,360,539),{level},128)':cb=128:cr=128",
               '-c:v', 'libx264', '-crf', '16', tmp_path / f'{name}.mp4')
    for copy, original in (('two', 'one'), ('one', 'none'), ('none', 'one')):
        change, = compare(tmp_path / f'{copy}.mp4', tmp_path / f'{original}.mp4').different
        assert change.area == pytest.approx((0.25, 0.5, 0.5, 0.75), abs=0.05)
    assert compare(tmp_path / 'one.mp4', tmp_path / 'one.mp4').same


def test_swapped_order_and_foreign_scene_are_reported(original, tmp_path):
    ffmpeg('-i', original, '-an', '-filter_complex',
           '[0:v]split[a][b];[a]trim=4:8,setpts=PTS-STARTPTS[x];[b]trim=0:4[y];[x][y]concat',
           *X264, tmp_path / 'swapped.mp4')
    result = compare(tmp_path / 'swapped.mp4', original)
    assert [(part.start, part.original) for part in result.parts] == [(0, 4), (4, 0)]
    assert not result.same

    ffmpeg('-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=12:duration=2', *X264,
           tmp_path / 'other.mp4')
    result = compare(tmp_path / 'other.mp4', original)
    assert result.missing == ((0, 2),) and not result.parts and not result.same


@pytest.mark.parametrize('sound, start, end', [
    ('volume=0', 0, 8), ("volume=0:enable='between(t,3,5)'", 3, 5)])
def test_muted_sound_is_reported(edit, sound, start, end):
    result = edit('-af', sound)
    assert not result.same and not result.different
    assert result.sound[0][0] == pytest.approx(start, abs=0.6)
    assert result.sound[-1][1] == pytest.approx(end, abs=0.6)


def test_other_sound_is_reported_and_quieter_or_late_sound_is_not(edit, original, tmp_path):
    assert edit('-af', 'volume=0.4,adelay=100').same
    ffmpeg('-i', original, '-f', 'lavfi', '-i', OTHER, '-map', '0:v', '-map', '1:a',
           '-c:v', 'copy', tmp_path / 'dubbed.mp4')
    result = compare(tmp_path / 'dubbed.mp4', original)
    assert result.sound and not result.different and not result.same


def test_command_line(original, tmp_path, capsys):
    assert main(['compare', str(original), str(original)]) == 0
    assert '0:00.0-0:08.0 shows 0:00.0-0:08.0 of the original' in capsys.readouterr().out
    fake = tmp_path / 'fake.mp4'
    ffmpeg('-i', original, '-an', '-vf', 'drawbox=640:360:128:72:red:fill', *X264, fake)
    assert main(['compare', str(fake), str(original)]) == 1
    output = capsys.readouterr().out
    assert 'different picture, 50-60% from the left' in output and 'different sound' in output
    (tmp_path / 'text.mp4').write_text('not a video')
    assert main(['compare', str(tmp_path / 'text.mp4'), str(original)]) == 1
    assert 'not a readable video' in capsys.readouterr().err
