"""js/streaming-db.js reads what the Python package writes."""
import base64
import http.server
import json
import shutil
import subprocess
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from streaming_db import index
from streaming_db.codec import PROFILES, DCTCodec
from streaming_db.crypto import generate_key, hide_key, seal
from streaming_db.dataset import Dataset
from streaming_db.index import build_snapshot
from streaming_db.media import locate
from streaming_db.model import ModelDatabase, ModelSchema
from streaming_db.packet import CODEWORD_SIZE, encode_packet
from streaming_db.providers.base import as_mp4

ROOT = Path(__file__).resolve().parents[1]
VERSIONS = getattr(index, 'TREE_VERSIONS', (2, 3))  # every paged index this writer knows
needs_node = pytest.mark.skipif(shutil.which('node') is None, reason='needs Node.js')


@dataclass
class Author:
    name: str
    born: int


@dataclass
class Post:
    id: int
    title: str
    body: bytes
    score: float
    draft: bool
    at: datetime
    seen: datetime
    tags: list[str]
    note: str | None
    link: str | None
    big: int
    author: Author


POSTS = ModelSchema(Post, 'id', name='post')
AUTHORS = ModelSchema(Author, 'name', name='author')
POST = Post(-7, 'Grüße 🎬', b'\x00\xff', 2.5, True, datetime(1969, 12, 31, 23, 59, 59, 250),
            datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc), ['a', 'b'], None, 'x', -2**70,
            Author('Ada', -300))
POST_JSON = {'id': -7, 'title': 'Grüße 🎬', 'body': [0, 255], 'score': 2.5, 'draft': True,
             'at': POST.at.isoformat(), 'seen': POST.seen.isoformat(), 'tags': ['a', 'b'],
             'note': None, 'link': 'x', 'big': f'{-2**70}n', 'author': {'name': 'Ada', 'born': -300}}
JS_POST = """{ name: 'post', primaryKey: 'id', fields: {
  id: 'int', title: 'str', body: 'bytes', score: 'float', draft: 'bool', at: 'datetime',
  seen: 'datetime', tags: ['str'], note: lib.optional('str'), link: lib.optional('str'),
  big: 'int', author: { name: 'str', born: 'int' } } }"""
JS_AUTHOR = "{ name: 'author', primaryKey: 'name', fields: { name: 'str', born: 'int' } }"


def read(tmp_path, records, script, *, profile='dct-v1', version=3, windows=20, scale=1,
         damage=lambda packets: None, **layout_options):
    """Run `script` on a video of still seconds that hold `records`."""
    codec, lanes = DCTCodec(profile), PROFILES[profile].lanes
    layout = build_snapshot(records, windows * lanes, 'embedded', version, **layout_options)
    packets = {slot: encode_packet(p.kind, p.snapshot, p.payload)
               for slot, p in layout.packets.items()}
    damage(packets)
    cover = np.random.default_rng(1).integers(90, 160, (45, 80), dtype=np.uint8)
    cover = np.kron(cover, np.ones((16, 16), dtype=np.uint8))
    seconds = {}
    for slot, codeword in packets.items():
        window, lane = locate(slot, lanes, windows)
        seconds.setdefault(window, [bytes(CODEWORD_SIZE)] * lanes)[lane] = codeword
    files = []
    for window in range(windows):
        luma = codec.embed(cover, seconds[window]) if window in seconds else cover
        files.append(tmp_path / f'{window}.luma')
        files[-1].write_bytes(luma.tobytes())
    job = tmp_path / 'job.json'
    job.write_text(json.dumps({'frames': list(map(str, files)), 'scale': scale,
                               'script': script}))
    # Node can deadlock on exit while a background compile runs (nodejs/node#54918).
    done = subprocess.run(['node', '--single-threaded', str(ROOT / 'tests/browser_reader.mjs'),
                           str(job)], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def rows(key=None, hide=False):
    result = {}
    for schema, record in [(POSTS, POST), (AUTHORS, Author('Ada', 1815)),
                           (AUTHORS, Author('Ben', 1900))]:
        name = schema.key(getattr(record, schema.primary_key))
        name = hide_key(key, name) if hide else name
        data = schema.encode(record)
        result[name] = seal(key, name, data) if key else data
    return result


@needs_node
@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('profile,scale', [('dct-v1', 1), ('dct-v2', 1), ('dct-sync-v1', 1),
                                           ('dct-rend-v1', 1), ('dct-rend-v1', 2)])
def test_every_codec_and_index_version(tmp_path, profile, scale, version):
    out = read(tmp_path, rows(), f"""
        const db = lib.openVideo(video), posts = db.model({JS_POST}), authors = db.model({JS_AUTHOR});
        video.currentTime = 4.5;
        const post = await posts.get(-7);
        return {{ post, back: video.currentTime, missing: await posts.get(8) ?? null,
          keys: [await posts.keys(), await authors.keys()],
          old: await authors.query((a) => a.born < 1850) }};""",
               profile=profile, scale=scale, version=version)
    assert out == {'post': POST_JSON, 'back': 4.5, 'missing': None, 'keys': [[-7], ['Ada', 'Ben']],
                   'old': [{'name': 'Ada', 'born': 1815}]}


@needs_node
@pytest.mark.parametrize('hide', [False, True])
def test_encrypted_records(tmp_path, hide):
    key = generate_key()
    out = read(tmp_path, rows(key, hide), f"""
        const model = (key, hideKeys = {json.dumps(hide)}) => lib.openVideo(video, {{ key, hideKeys }}).model({JS_AUTHOR});
        const key = {json.dumps(base64.b64encode(key).decode())};
        const good = model(key);
        return {{ ada: await good.get('Ada'), keys: (await good.keys()).sort(),
          wrong: await caught(() => model(new Uint8Array(32)).query()),
          none: await caught(() => model(null, false).query()),
          mixed: await caught(() => model(key, {json.dumps(not hide)}).query()),
          short: await caught(() => model('abcd')) }};""")
    assert out == {'ada': {'name': 'Ada', 'born': 1815}, 'keys': ['Ada', 'Ben'],
                   'wrong': 'wrong-key', 'none': 'hidden-keys' if hide else 'encrypted',
                   'mixed': 'hidden-keys', 'short': 'usage'}


@needs_node
@pytest.mark.parametrize('profile', ['dct-v1', 'dct-v2'])
def test_reads_while_playing_and_across_index_pages(tmp_path, profile):
    schema = ModelSchema(Author, 'name')
    people = [Author(f'{i:02}-' + 'x' * 25 + '🎬' * (i % 2), i) for i in range(16)]
    records = {schema.key(p.name): schema.encode(p) for p in people}
    out = read(tmp_path, records, """
        const db = lib.openVideo(video), seen = [], repaired = [];
        db.addEventListener('packet', (e) => repaired.push(e.detail.repaired));
        const stop = db.model({ primaryKey: 'name', fields: { name: 'str', born: 'int' } })
          .watch((person, { seconds }) => seen.push([person.born, seconds.length]));
        await play(video);
        stop();
        return { seen: seen.sort((a, b) => a[0] - b[0]), index: db.index.seconds,
          visited: video.visited.size, repaired: repaired.every((n) => n === 0) };""",
               profile=profile, windows=40)
    assert out['seen'] == [[i, 1] for i in range(16)]
    assert out['index'] == 40 and out['repaired']
    layout = build_snapshot(records, 40 * PROFILES[profile].lanes, 'embedded', 3)
    used = {locate(slot, PROFILES[profile].lanes, 40)[0] for slot in layout.packets}
    assert len(used) <= out['visited'] < 40  # seconds the index calls empty are not decoded


@needs_node
def test_long_records_and_damage(tmp_path):
    records = {'big': bytes(range(256)) * 16, 'lost': b'gone', 'ok': b'fine'}
    layout = build_snapshot(records, 40, 'embedded', 3)
    at = {e.key: e.start for e in layout.directory.entries}

    def damage(packets):
        packets[0] = bytes(255 - b for b in packets[0])                     # one bootstrap copy
        packets[at['lost']] = bytes(255 - b for b in packets[at['lost']])
        packets[at['ok']] = bytes(16) + packets[at['ok']][16:]              # 16 bytes: repairable
        assert len(records['big']) == 4096
    out = read(tmp_path, records, """
        const db = lib.openVideo(video);
        const big = await db.get('big'), ok = await db.get('ok');
        return { big: big.value, seconds: big.seconds.length, ok: ok.value,
          lost: await caught(() => db.get('lost')), none: await db.get('zzz') ?? null };""",
               windows=40, damage=damage)
    assert bytes(out['big']) == records['big'] and out['seconds'] == 25
    assert bytes(out['ok']) == b'fine'
    assert out['lost'] == 'unreadable' and out['none'] is None


@needs_node
def test_reads_a_file_past_64_kib(tmp_path):
    post = replace(POST, body=np.random.default_rng(2).bytes(70_000))
    out = read(tmp_path, {POSTS.key(post.id): POSTS.encode(post)}, f"""
        return (await lib.openVideo(video).model({JS_POST}).get(-7));""",
               profile='dct-v2', version=4, windows=64)
    assert out == POST_JSON | {'body': list(post.body)}


@needs_node
def test_wrong_schema_or_picture_size_fails_loudly(tmp_path):
    out = read(tmp_path, rows(), """
        const model = (schema) => lib.openVideo(video).model({ name: 'author', primaryKey: 'name', ...schema });
        const right = { name: 'str', born: 'int' };
        const result = {
          extra: await caught(() => model({ fields: { ...right, died: 'int' } }).get('Ada')),
          fewer: await caught(() => model({ fields: { name: 'str' } }).get('Ada')),
          version: await caught(() => model({ fields: right, version: 2 }).get('Ada')),
          type: await caught(() => model({ fields: { ...right, born: 'number' } })),
        };
        video.videoWidth = 640; video.videoHeight = 360;
        result.small = await caught(() => model({ fields: right }).get('Ada'));
        return result;""")
    assert out == {'extra': 'schema', 'fewer': 'schema', 'version': 'schema', 'type': 'usage',
                   'small': 'unreadable'}


@needs_node
@pytest.mark.skipif(4 not in VERSIONS, reason='needs the index v4 writer')
def test_moments_and_unknown_extras(tmp_path, monkeypatch):
    script = """
        const db = lib.openVideo(video);
        return caught(() => db.readIndex()).then(async (error) => [error,
          (db.index?.records ?? []).map((r) => [r.key, r.moment, r.length]),
          error === 'no error' ? (await db.get('a')).moment : null]);"""
    records = {'a': bytes(200), 'b': b'', 'c': b'x'}
    options = dict(version=4, moments={'a': 6.25, 'c': 9})
    assert read(tmp_path, records, script, **options) == [
        'no error', [['a', 6.25, 200], ['b', None, 0], ['c', 9, 1]], 6.25]
    real = index.moment_extras
    monkeypatch.setattr(index, 'moment_extras', lambda s: real(s) + b'\x05\x01x')
    assert read(tmp_path, records, script, **options)[1][0] == ['a', 6.25, 200]
    monkeypatch.setattr(index, 'moment_extras', lambda s: real(s) + b'\x80\x00')
    monkeypatch.setattr(index, 'CRITICAL_TAG', 256)  # a newer writer knows this tag
    assert read(tmp_path, records, script, **options)[0] == 'unsupported'


CHROME = next(filter(None, map(shutil.which, (
    'google-chrome', 'chromium', 'chromium-browser', '/opt/pw-browsers/chromium'))), None)


@pytest.mark.skipif(CHROME is None, reason='needs Chrome or Chromium')
def test_real_video_in_chrome(tmp_path):
    """Seek to one record, then play the whole video, from an encrypted ORM dataset."""
    cover = tmp_path / 'cover.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=1280x720:r=24',
                    '-t', '8', '-pix_fmt', 'yuv420p', str(cover)], check=True)
    key = generate_key()
    dataset = Dataset.create(tmp_path / 'data', cover)
    db = ModelDatabase.open(dataset, [POSTS, AUTHORS], key=key)
    with db.session() as session:
        session.create(POST)
        session.create(Author('Ada', 1815))
    snapshot = max((tmp_path / 'data' / 'snapshots').iterdir(), key=lambda p: p.stat().st_mtime)
    site = tmp_path / 'site'
    site.mkdir()
    with as_mp4(snapshot) as mp4:
        shutil.copy(mp4, site / 'video.mp4')
    shutil.copy(ROOT / 'js/streaming-db.js', site)
    (site / 'index.html').write_text(f"""<!doctype html><video muted playsinline></video>
<script type="module">
import * as lib from './streaming-db.js';
const send = (result) => fetch('/result', {{ method: 'POST', body: JSON.stringify(result,
  (_, v) => typeof v === 'bigint' ? `${{v}}n` : v instanceof Uint8Array ? [...v] : v) }});
try {{
  const video = document.querySelector('video');
  // A blob, because Python's test server cannot serve the byte ranges a seek needs.
  video.src = URL.createObjectURL(await (await fetch('video.mp4')).blob());
  const open = () => lib.openVideo(video, {{ key: '{base64.b64encode(key).decode()}' }});
  const post = await open().model({JS_POST}).get(-7);
  const seen = [], db = open();
  db.model({JS_AUTHOR}).watch((author) => seen.push(author));
  video.currentTime = 0;
  await video.play();
  await new Promise((resolve) => video.addEventListener('ended', resolve));
  await send({{ post, seen }});
}} catch (error) {{ await send({{ error: String(error) }}); }}
</script>""")
    results, arrived = [], threading.Event()

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args):
            super().__init__(*args, directory=str(site))

        def do_POST(self):
            results.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(204)
            self.end_headers()
            arrived.set()

        def log_message(self, *args):
            pass

    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        browser = subprocess.Popen(
            [CHROME, '--headless=new', '--no-sandbox', '--disable-gpu', '--no-first-run',
             '--autoplay-policy=no-user-gesture-required', f'--user-data-dir={tmp_path / "chrome"}',
             f'http://127.0.0.1:{server.server_port}/'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            assert arrived.wait(90), 'the page never answered'
        finally:
            browser.terminate()
            browser.wait(15)
            server.shutdown()
    assert results[0] == {'post': POST_JSON, 'seen': [{'name': 'Ada', 'born': 1815}]}
