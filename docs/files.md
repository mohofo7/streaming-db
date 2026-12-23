# Files as values

A record can hold a whole file: a thumbnail, subtitles, a small document. There is no size limit per
value any more. What limits a file is the length of the video, and you can ask whether it fits before
you write.

## With the ORM

A file is a `bytes` field, or `str` for text. Keep files in a model of their own, so that
[`query`](models.md#store-operations) on your other records does not read them.

```python
from dataclasses import dataclass

from streaming_db.dataset import Dataset
from streaming_db.model import CapacityExceeded, ModelDatabase, ModelSchema

@dataclass(frozen=True)
class File:
    name: str
    type: str
    data: bytes

files = ModelSchema(File, 'name', name='file')
dataset = Dataset.create('library', 'cover.mp4', profile='dct-v2')
store = ModelDatabase.open(dataset, [files], key=None).store(File)

subtitles = File('en.vtt', 'text/vtt', b'WEBVTT\n\n00:01.000 --> 00:03.000\nHello\n')
assert store.fits(subtitles)
store.create(subtitles)
assert store.get('en.vtt') == subtitles

clip = File('clip.mov', 'video/quicktime', bytes(200_000))
assert not store.fits(clip)
try:
    store.create(clip)
except CapacityExceeded as error:
    print(error)   # The records and their index need 172 s of video, but this one has 18 s. ...
```

## Will it fit?

| Codec profile | Per second of video | 10 KB | 50 KB | Longest video, 600 s |
| --- | --- | --- | --- | --- |
| `dct-v1` (default) | 167 bytes | 60 s | 300 s | about 99 KB |
| `dct-v2` | 1,169 bytes | 9 s | 43 s | about 700 KB |

Add a few seconds for the index. `dct-v2` holds more but survives less compression; see
[capacity.md](capacity.md). Choose the profile when you create the dataset.

- `store.fits(record)` says whether one record has room next to everything already stored. It counts
  encryption, the index, and the room an older value of the same record gives up. It reads only the
  index. It checks one record: several that fit one by one may not fit together.
- `dataset.free_bytes(key)` gives the number behind it: the longest value that key could hold.
- A write that does not fit raises `CapacityExceeded` before any video is encoded and changes
  nothing. The message says how many seconds the records need, how many the video has, and which
  record is the largest.

Compress before you store: a JPEG or WebP picture, a gzipped text.

## In the browser

[js/streaming-db.js](../js/README.md) reads the same files. A `bytes` field arrives as a
`Uint8Array`:

```js
const files = openVideo(video).model({
  name: 'file', primaryKey: 'name', fields: { name: 'str', type: 'str', data: 'bytes' } });
const cover = await files.get('cover.jpg');
image.src = URL.createObjectURL(new Blob([cover.data], { type: cover.type }));
```

A subtitle file works the same way, as the `src` of a `<track>`.

## Speed

Reading a file means decoding every second that holds it, so size costs time. One run on 2026-12-23,
with a detailed 60 s, 24 fps cover and `dct-v2`, on a 4-core cloud machine:

| File | Python, local dataset | Chromium, copy re-encoded at H.264 CRF 23 |
| --- | --- | --- |
| Subtitles, 3 KB | 3.1 s | 0.9 s |
| JPEG, 9 KB | 5.5 s | 2.2 s |
| Document, 30 KB | 20.7 s | 10.7 s |

All bytes matched. The browser had the whole video loaded; over a network, add the download.

## Limits

- A file is read whole. There is no way to read a part of it.
- `query` reads every record of its model, files included, unless it filters on an
  [indexed field](models.md#indexed-fields).
- A file lies in one unbroken run of seconds. Records tied to [moments](moments.md) can split the
  free space, and then a file may be refused although the total would be enough.
- A platform that damages one second of a file makes the whole file unreadable, and a long file has
  more seconds to lose. Reading fails with an error; it never returns wrong bytes.
- Videos with values over 4,096 bytes need this release or later to read. Existing videos stay
  readable, and `streaming_db.store.encode` still writes index v2 when every value is small.
