"""The origin mark read back from clips (docs/clips.md)."""
import json
import subprocess

import pytest

from streaming_db.__main__ import main
from streaming_db.dataset import CatalogError, Dataset, _catalog_with_checksum
from streaming_db.origin import MAX_ORIGIN, NoOrigin, origin_codeword, read_origin
from streaming_db.store import VideoStore, encode

ORIGIN = 'Planets, episode 3 · https://example.org/v/planets-3'
RECORDS = {'a:first': bytes(range(128)), 'z:last': b'last-window-data' * 8}


def clip(manifest, target, start, seconds, *args):
    """Cut between window boundaries and re-encode, like a repost."""
    subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(start), '-i', str(manifest), '-t',
                    str(seconds), '-an', *args, '-c:v', 'libx264', '-threads', '1', str(target)],
                   check=True, timeout=60)
    return target


@pytest.fixture(scope='module')
def marked(cover, tmp_path_factory):
    return encode(cover, RECORDS, tmp_path_factory.mktemp('origin') / 'snap', origin=ORIGIN)


def test_records_stay_exact_next_to_the_mark(marked):
    for mode in ('embedded', 'external'):
        store = VideoStore(marked, mode=mode)
        assert {key: store.get(key) for key in RECORDS} == RECORDS
    assert read_origin(marked) == ORIGIN


@pytest.mark.parametrize('name,start,seconds,args', [
    ('short.mp4', 7.37, 2, ['-crf', '26']),
    ('small.mp4', 3.61, 6, ['-vf', 'scale=640:360', '-crf', '26']),
    ('retimed.mkv', 5.13, 6, ['-vf', 'scale=854:480,fps=30', '-crf', '26']),
])
def test_clip_cut_off_the_second_still_says_where_it_came_from(marked, tmp_path, name, start,
                                                               seconds, args):
    assert read_origin(clip(marked, tmp_path / name, start, seconds, *args)) == ORIGIN


def test_mark_is_found_after_an_unmarked_intro(marked, cover, tmp_path):
    joined = tmp_path / 'joined.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-t', '7', '-i', str(cover), '-ss', '4.3', '-t', '9',
                    '-i', str(marked), '-filter_complex', '[0:v][1:v]concat=n=2:v=1', '-c:v',
                    'libx264', '-threads', '1', str(joined)], check=True, timeout=60)
    assert read_origin(joined) == ORIGIN


def test_unmarked_video_and_non_video_have_no_origin(cover, tmp_path):
    (tmp_path / 'note.txt').write_text('not a video')
    for path in (cover, tmp_path / 'note.txt'):
        with pytest.raises(NoOrigin):
            read_origin(path)


@pytest.mark.parametrize('text', ['', 'two\nlines', '\x1b[31mred', 'é' * (MAX_ORIGIN // 2 + 1), 7])
def test_origin_must_be_short_printable_text(text, cover, tmp_path):
    with pytest.raises(ValueError):
        origin_codeword(text)
    with pytest.raises(ValueError):
        encode(cover, RECORDS, tmp_path / 'out', origin=text)
    with pytest.raises(ValueError):
        Dataset.create(tmp_path / 'ds', cover, origin=text)
    assert not (tmp_path / 'out').exists() and not (tmp_path / 'ds').exists()


def test_dataset_keeps_the_origin_in_rewritten_seconds(cover, tmp_path):
    Dataset.create(tmp_path / 'ds', cover, RECORDS, origin=ORIGIN)
    dataset = Dataset.open(tmp_path / 'ds')
    before = dataset.versions()[-1]['path']
    dataset.apply(puts={'m': b'new'})
    after = dataset.versions()[-1]['path']
    changed = [p for p in sorted((tmp_path / 'ds' / after).glob('*.ts'))
               if p.read_bytes() != (tmp_path / 'ds' / before / p.name).read_bytes()]
    assert 0 < len(changed) < 18  # spliced, not a full encode
    assert all(read_origin(segment) == ORIGIN for segment in changed)
    dataset.rollback(1)
    catalog = json.loads((tmp_path / 'ds' / 'catalog.json').read_text())
    assert catalog['origin'] == ORIGIN
    with pytest.raises(CatalogError):
        _catalog_with_checksum({**catalog, 'origin': 'two\nlines'})


def test_cli_writes_and_prints_the_origin(cover, tmp_path, capsys):
    (tmp_path / 'records.json').write_text('{"a": "eA=="}')
    assert main(['encode', '--cover', str(cover), '--records', str(tmp_path / 'records.json'),
                 '--output', str(tmp_path / 'out'), '--origin', ORIGIN]) == 0
    capsys.readouterr()
    assert main(['origin', str(tmp_path / 'out' / 'video.m3u8')]) == 0
    assert capsys.readouterr().out == ORIGIN + '\n'
    assert main(['origin', str(cover)]) == 1


def test_origin_and_moments_live_in_one_dataset(cover, tmp_path):
    dataset = Dataset.create(tmp_path / 'ds', cover, {'a': b'1'}, moments={'a': 9}, origin=ORIGIN)
    dataset.apply(puts={'b': b'2'}, moments={'b': 14})
    assert dataset.moments() == {'a': 9, 'b': 14}
    assert dataset.records() == {'a': b'1', 'b': b'2'}
    assert read_origin(tmp_path / 'ds' / dataset.versions()[-1]['path'] / 'video.m3u8') == ORIGIN
