"""Signed origins: what check_signature accepts and refuses (docs/signing.md)."""
import base64
import json
import subprocess

import numpy as np
import pytest

from streaming_db.__main__ import main
from streaming_db.dataset import Dataset
from streaming_db.origin import CODEC, NoOrigin, read_origin
from streaming_db.signature import (
    MAX_SIGNED_ORIGIN,
    SPAN,
    SignedOrigin,
    _marks,
    _read,
    check_signature,
    generate_signing_key,
    public_key,
)
from streaming_db.store import VideoStore, encode

KEY = bytes(range(32))
PUBLIC = public_key(KEY)
TEXT = 'Planets 3 · https://example.org/v/planets-3'
RECORDS = {'a:first': bytes(range(100)), 'z:last': b'last-window-data' * 4}


def ffmpeg(*args):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', *map(str, args)], check=True, timeout=60)


def cut(source, target, *args):
    ffmpeg('-i', source, '-an', *args, '-c:v', 'libx264', '-crf', '23', '-threads', '1', target)
    return target


@pytest.fixture(scope='module')
def signed(tmp_path_factory):
    folder = tmp_path_factory.mktemp('signed')
    cover = folder / 'cover.mp4'
    ffmpeg('-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=12:duration=11', '-c:v', 'libx264',
           '-threads', '1', '-preset', 'ultrafast', '-crf', '18', cover)
    return encode(cover, RECORDS, folder / 'snap', origin=SignedOrigin(TEXT, KEY))


def test_signed_video_matches_and_keeps_its_records(signed):
    result = check_signature(signed, PUBLIC)
    assert result.unbroken and not result.changed and not result.other_key
    part, = result.matched
    assert (part.start, part.end, part.original, part.text) == (0, 10, 0, TEXT)
    assert part.video_seconds == 10  # the eleventh second has no partner and stays unsigned
    store = VideoStore(signed)
    assert {key: store.get(key) for key in RECORDS} == RECORDS
    assert read_origin(signed) == TEXT


@pytest.mark.parametrize('size', ['1280:720', '640:360'])
def test_clip_says_which_part_of_the_original_it_shows(signed, tmp_path, size):
    clip = cut(signed, tmp_path / 'clip.mp4', '-ss', '2.5', '-t', '7', '-vf', f'scale={size}')
    result = check_signature(clip, PUBLIC)
    assert result.unbroken and not result.changed
    part, = result.matched
    assert part.original == 4 and part.start == pytest.approx(1.5, abs=0.2)


def test_signature_copied_onto_another_video_does_not_fit(signed, tmp_path):
    rate, votes, _ = _read(signed)
    raw = b''
    for mark in _marks(votes, rate * SPAN):
        frame = CODEC.embed(np.full((720, 1280), 90, np.uint8), mark.codeword)
        raw += (frame.tobytes() + bytes([128]) * (1280 * 360)) * rate * SPAN
    fake = tmp_path / 'fake.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'yuv420p', '-s',
                    '1280x720', '-r', str(rate), '-i', '-', '-c:v', 'libx264', '-threads', '1',
                    str(fake)], input=raw, check=True, timeout=60)
    result = check_signature(fake, PUBLIC)
    assert not result.matched and not result.unbroken and len(result.changed) == 5
    assert read_origin(fake) == TEXT  # the claim alone is there, which is why it needs checking


def test_covered_picture_is_reported_where_it_happens(signed, tmp_path):
    fake = cut(signed, tmp_path / 'fake.mp4', '-vf',
               "drawbox=x=300:y=200:w=200:h=150:color=black:t=fill:enable='between(t,4,6)'")
    result = check_signature(fake, PUBLIC)
    assert not result.unbroken
    assert 4 in [round(at) for at in result.changed]
    assert all(part.end <= 4.2 or part.start >= 5.8 for part in result.matched)


def test_reordered_pieces_are_not_one_unbroken_clip(signed, tmp_path):
    fake = tmp_path / 'fake.mp4'
    ffmpeg('-i', signed, '-an', '-filter_complex', '[0:v]split[a][b];[a]trim=6:10,setpts=PTS-'
           'STARTPTS[x];[b]trim=0:4,setpts=PTS-STARTPTS[y];[x][y]concat=n=2:v=1', '-c:v',
           'libx264', '-threads', '1', fake)
    result = check_signature(fake, PUBLIC)
    assert not result.unbroken
    assert [part.original for part in result.matched] == [6, 0]


def test_another_key_and_unsigned_videos(signed, cover):
    result = check_signature(signed, public_key(generate_signing_key()))
    assert result.other_key and not result.matched and not result.unbroken
    with pytest.raises(NoOrigin):
        check_signature(cover, PUBLIC)


def test_bad_input(cover, tmp_path):
    for text, key in (('', KEY), ('x' * (MAX_SIGNED_ORIGIN + 1), KEY), ('x', b'short'),
                      (None, KEY)):
        with pytest.raises(ValueError):
            SignedOrigin(text, key)
    assert '0001' not in repr(SignedOrigin('x', KEY)) and 'signing_key' not in repr(
        SignedOrigin('x', KEY))
    with pytest.raises(ValueError):
        check_signature(cover, b'short')
    with pytest.raises(ValueError, match='cannot sign'):
        Dataset.create(tmp_path / 'ds', cover, origin=SignedOrigin('x', KEY))
    assert not (tmp_path / 'ds').exists()


def test_cli_signs_and_checks(signed, tmp_path, capsys):
    key_file = tmp_path / 'sign.key'
    assert main(['signing-key', str(key_file)]) == 0
    public = json.loads(capsys.readouterr().out)['public_key']
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert public_key(base64.b64decode(key_file.read_text())) == base64.b64decode(public)
    assert main(['signing-key', str(key_file)]) == 1  # never overwritten

    key_file.write_text(base64.b64encode(KEY).decode())
    (tmp_path / 'records.json').write_text('{"a": "eA=="}')
    encode_args = ['encode', '--cover', str(signed.parent.parent / 'cover.mp4'), '--records',
                   str(tmp_path / 'records.json'), '--output', str(tmp_path / 'out'),
                   '--signing-key-file', str(key_file)]
    assert main(encode_args) == 1  # there is no text to sign
    assert main([*encode_args, '--origin', TEXT]) == 0
    capsys.readouterr()
    video = str(tmp_path / 'out' / 'video.m3u8')
    assert main(['origin', video, '--public-key', base64.b64encode(PUBLIC).decode()]) == 0
    out = capsys.readouterr().out
    assert f'0:00.0-0:10.0 signature fits: 0:00.0-0:10.0 of "{TEXT}"' in out
    assert 'can still be faked' in out
    assert main(['origin', video, '--public-key', public]) == 1
    assert 'another key' in capsys.readouterr().out
