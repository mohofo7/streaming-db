"""Quick start: store typed records in a video, then read them back over HTTP.

    python examples/quickstart.py [WORKDIR]

Needs only the package and ffmpeg on PATH. It makes a 12-second synthetic 1280x720 cover,
writes two models into it in one version, serves the dataset folder over local HTTP, and
reads every record back cold from the stream through the ORM.
"""

import functools
import http.server
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from streaming_db.dataset import Dataset
from streaming_db.model import ModelDatabase, ModelSchema, ModelStore, generate_key


@dataclass(frozen=True)
class Author:
    id: str
    name: str


@dataclass(frozen=True)
class Post:
    id: int
    author: str
    title: str
    tags: list[str]


authors = ModelSchema(Author, 'id', name='author')
posts = ModelSchema(Post, 'id', name='post')


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def make_cover(path: Path) -> None:
    subprocess.run(
        ['ffmpeg', '-loglevel', 'error', '-f', 'lavfi',
         '-i', 'testsrc2=size=1280x720:rate=24:duration=12',
         '-c:v', 'libx264', '-crf', '18', '-pix_fmt', 'yuv420p', str(path)],
        check=True)


def main(workdir: Path) -> None:
    cover = workdir / 'cover.mp4'
    make_cover(cover)

    key = generate_key()  # keep it secret: without it the records are unreadable ciphertext
    db = ModelDatabase.open(Dataset.create(workdir / 'blog', cover), [authors, posts], key=key)
    with db.session() as session:
        session.create(Author('ada', 'Ada'))
        session.create(Post(1, 'ada', 'Hello from the pixels', ['intro']))
        session.create(Post(2, 'ada', 'Second post', ['video', 'orm']))
    print('published dataset version', session.version)

    handler = functools.partial(QuietHandler, directory=str(workdir))
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f'http://127.0.0.1:{server.server_port}/blog'
        post_store = ModelStore.open(url, posts, key=key)
        ids = post_store.keys()
        assert ids == [1, 2]
        for pk in ids:
            print(post_store.get(pk))
        print(ModelStore.open(url, authors, key=key).get('ada'))
    finally:
        server.shutdown()


if __name__ == '__main__':
    if len(sys.argv) > 1:
        target = Path(sys.argv[1])
        target.mkdir(parents=True, exist_ok=True)
        main(target)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            main(Path(tmp))
