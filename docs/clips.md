# Clips that say where they came from

Someone cuts 20 seconds out of your video and posts it again. Records do not survive that:
they sit in numbered one-second windows behind an index, and the cut moves both. For this case
the writer can also mark one short text into **every frame**, the origin.

```python
from streaming_db.origin import read_origin
from streaming_db.store import encode

encode('cover.mp4', records, 'out', origin='Planets, episode 3 · https://example.org/v/planets-3')
read_origin('downloaded-clip.mp4')   # 'Planets, episode 3 · https://example.org/v/planets-3'
```

```sh
streaming-db encode --cover cover.mp4 --records records.json --output out --origin 'Title · URL'
streaming-db origin downloaded-clip.mp4
```

`Dataset.create(..., origin=...)` keeps the text in every later version. `read_origin` takes a
local file in any format FFmpeg reads and raises `NoOrigin` when it finds no mark.

- The text is printable, at most 195 UTF-8 bytes. It is the same for the whole video, so it does
  not say which second a clip starts at.
- **Anyone can read it**, also when the records are encrypted.
- **It proves nothing.** Anyone can write any origin into their own video. A
  [signed origin](signing.md) is harder to fake.

## How it works

The origin is one Reed-Solomon codeword, marked like a record but with coefficient pairs of its
own on the 640x360 grid. Every frame carries the same bits, so the reader adds up frames from
wherever the cut fell and needs no index, no window alignment and no original frame rate. The
records' format does not change, and existing readers still read the snapshot. Only
`catalog.json` gains a field, so a dataset created with an origin needs this version.

## What it costs

A visibly stronger texture and a larger file, which is why it is off by default. 6 s per cover, 24 fps,
x264 CRF 18, luma PSNR against the cover:

| Cover | Profile | Records only | Records and origin |
|---|---|---|---|
| testsrc2 | dct-v1 | 39.3 dB, 3.2 Mbit/s | 36.8 dB, 4.0 Mbit/s |
| mandelbrot | dct-v1 | 38.4 dB, 6.3 Mbit/s | 36.2 dB, 7.3 Mbit/s |
| bikes | dct-v1 | 39.4 dB, 5.1 Mbit/s | 37.1 dB, 6.8 Mbit/s |
| bikes | dct-v2 | 36.0 dB, 6.4 Mbit/s | 34.7 dB, 7.5 Mbit/s |

## Measured

On 2026-12-23, against a throwaway PeerTube v8.3.2 (`ci/peertube`), so every repost
had been re-encoded three times: published there from a lossless copy, downloaded at 720p, cut starting between two
seconds with x264 CRF 23, then posted there again from another lossless copy. Clips are 20 s, or
5 s for the two short videos.

| Cover | Profile | 2 s cut | Clip | Reposted 720p | 480p | 360p |
|---|---|---|---|---|---|---|
| testsrc2 | dct-v1 | read | read | read | read (814 kbit/s) | read (408 kbit/s) |
| mandelbrot | dct-v1 | read | read | read | read (969 kbit/s) | read (513 kbit/s) |
| bigbuckbunny | dct-v1 | read | read | read | read (995 kbit/s) | read (631 kbit/s) |
| bikes | dct-v2 | read | read | read | read (956 kbit/s) | read (591 kbit/s) |
| bikes (new cuts) | dct-v1 | read | read | read | read (985 kbit/s) | read (629 kbit/s) |
| mandelbrot (new cuts) | dct-v2 | read | read | read | read (922 kbit/s) | read (494 kbit/s) |

The records themselves were gone: 0 of 4 could be read from any of these clips. The reader was
tuned on the first four rows and on an earlier run with other cuts, where it still misses a 2 s cut
of mandelbrot; the two "new cuts" rows were made after that. So a very short clip of very detailed
video can lose the origin. `bikes` is live footage upscaled from 640x272. Reading
took about a second per clip, and rejecting an unmarked 30 s video about four.

Cropping, added borders, vertical reframing, rotation and mirroring move the picture off the grid.
They were not tested; expect the origin to be lost. YouTube was not tested either.
