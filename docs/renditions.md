# Reading from lower renditions (360p, 480p)

Video platforms serve the same upload at several sizes and switch between them. The default
codec profile, `dct-v1`, needs the 720p rendition: its 8x8 DCT blocks are 8 pixels wide at
1280x720 and do not survive a downscale. The `dct-rend-v1` profile embeds the same payload
(one Reed-Solomon codeword per one-second window) on a 640x360 grid instead, so each block
covers 16x16 pixels at 720p, and any 16:9 rendition at or above 360p can be scaled back to
that grid and read.

## Use it

Name the renditions the data must survive when you write it. Any height below 720 picks
`dct-rend-v1`; 720 alone keeps `dct-v1`; below 360 is refused.

```python
from streaming_db.store import VideoStore, encode

encode('cover.mp4', {'k': b'value'}, 'out', renditions=(360, 480, 720))
VideoStore('https://cdn.example/master.m3u8', rendition=480).get('k')
```

```sh
streaming-db encode --cover cover.mp4 --records records.json --output out --renditions 360,480,720
streaming-db get https://cdn.example/master.m3u8 k --rendition 480
```

`Dataset.create(..., renditions=...)` takes the same argument, and `PeerTubeProvider(height=480)`
resolves PeerTube's 480p playlist. `rendition` picks the variant of an HLS master playlist or
DASH MPD by height (default 720); a media playlist or MP4 is read at whatever size it is.
The sidecar `index.json` names the profile; without a sidecar the reader detects it from the
first window that decodes.

## What it costs

The payload per window is the same as dct-v1. The cost is visibility: on the two synthetic
covers below, luma PSNR of the marked snapshot against the cover drops from 39.2 to 34.4 dB
(testsrc2) and from 38.3 to 33.8 dB (mandelbrot); SSIM from 0.90 to 0.78 and 0.91 to 0.79.

## Measured

Synthetic covers only (FFmpeg `testsrc2` and `mandelbrot`, 20 s, 1280x720, 24 fps); raw data
and commands in [paper/results/renditions/](../paper/results/renditions/). Each snapshot holds
13 records of 150 bytes. "Records" is a cold read of every record with no sidecar.

Platform-like ladder (bicubic scale, libx264 at a capped bitrate), mandelbrot, records read:

| Rendition, kbit/s | dct-v1 | dct-rend-v1 |
|---|---|---|
| 360p, 250 / 400 / 700 | refused (0, 2, 5 of 20 windows decode if upscaled) | 4 / 13 / 13 of 13 |
| 480p, 400 / 700 / 1000 | refused (0, 6, 9 of 20 windows decode if upscaled) | 4 / 13 / 13 of 13 |
| 720p, 500 / 800 / 1500 / 2500 | 0 / 0 / 8 / 13 of 13 | 2 / 13 / 13 / 13 of 13 |

On the easier testsrc2 cover dct-rend-v1 reads every record from 360p at 250 kbit/s, 480p at
700 kbit/s and 720p at 800 kbit/s.

Real platform: a throwaway PeerTube v8.3.2 transcoding each upload to 360p, 480p and 720p at
bitrates it chose. Each snapshot was uploaded twice, remuxed and as a lossless x264 rewrap,
because PeerTube can stream-copy an upload. No 720p frame matched the uploaded frames in
any run, so every number below went through a real re-encode. Records read (of 13), remux /
lossless rewrap:

| Cover | Rendition (PeerTube kbit/s) | dct-v1 | dct-rend-v1 |
|---|---|---|---|
| testsrc2 | 360p (about 500 / 590) | refused | 13 / 13 |
| testsrc2 | 480p (about 985 / 1210) | refused | 13 / 13 |
| testsrc2 | 720p (about 2530 / 2525) | 13 / 13 | 13 / 13 |
| mandelbrot | 360p (about 535 / 739) | refused | 9 / 9 |
| mandelbrot | 480p (about 1010 / 1210) | refused | 13 / 9 |
| mandelbrot | 720p (about 2460 / 2510) | 4 / 5 | 13 / 13 |

Bitrates are dct-v1 / dct-rend-v1 uploads. The two uploads of the same snapshot differ
(mandelbrot 480p: 13 vs 9 records), so a single PeerTube run varies by a few windows.

Not measured: natural-video covers (the corpus host is unreachable from the sandbox),
YouTube and Mux lower renditions, renditions below 360p, and a lower-strength variant that
would trade some robustness back for visual quality.
