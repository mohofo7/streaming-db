# Detailed covers under a platform's bitrate cap

A platform re-encodes 720p video under a bitrate cap. PeerTube v8.3.2 allows about
101 kbit/s per frame per second (2,433 kbit/s at 24 fps). A cover full of moving detail
needs far more: the FFmpeg `mandelbrot` cover leaves the writer at 10 to 11 Mbit/s at 24 fps.
The platform's encoder then throws away the coefficients that carry the data.

Two changes deal with this. Neither changes the on-video format.

## Reader: use the good frames

A starved window is rarely lost in every frame. Often a few frames are clean, and the rest are
wrecked or still show the previous second's data, because the platform's keyframes do not line
up with the windows. The reader averages eight frames first, as before. If Reed-Solomon
decoding fails, it looks at every frame of the window and tries, in order: all frames weighted
by how well the copies of each bit agree, a plain average of all frames, the best single frame,
and each half of the window. The packet checksum rejects a wrong guess.

This is always on, costs nothing when the first attempt succeeds, and also helps videos that
already exist.

## Writer: `robust=True`

```python
encode('cover.mp4', records, 'out', robust=True)
Dataset.create('catalog', 'cover.mp4', robust=True)   # later versions keep the option
```

CLI: `streaming-db encode --robust ...`.

The writer re-encodes its own output locally with x264 set up like PeerTube's 720p rendition,
capped 25% lower for margin, and decodes it. Seconds that lose data are blurred slightly and
marked harder (strength 48 instead of 32), then the rehearsal runs again. The blur doubles on
each retry (sigma 1, 2, 4, 8). The softer picture is what frees the bits: a harder mark alone
costs bits and only moved the losses to the next second. If a second still fails after the last
step, `encode` raises `MediaError` and writes nothing.

- The softened seconds are visibly blurred. On `mandelbrot` at 24 fps their luma PSNR against
  the cover fell from about 38.5 to 30 dB (`dct-v1`, 3 of 20 seconds) and from about 35 to
  28 dB (`dct-v2`, 9 of 20 seconds).
- Every write takes longer: at least one extra encode and decode, and a full extra pass per retry.
  Datasets created with `robust=True` re-encode the whole video on every write, not only the
  seconds that changed.
- Only the 720p rendition is rehearsed, and only against PeerTube-like settings. It is not a
  promise about another platform.
- A dataset created with `robust=True` cannot be opened by earlier versions of this package.

The writer also re-encodes with a rate cap when a one-second segment exceeds the reader's 8 MiB
limit. Before, a 60 fps `mandelbrot` snapshot was written but could not be read in full.

## Measurements

Run 2026-12-23 against a throwaway PeerTube v8.3.2 (`ci/peertube`). Each snapshot is filled with
1000-byte random records and uploaded as a lossless rewrap, so PeerTube must run its own
encoder; no served frame was identical to the writer's. Cells are exact records / records, and
hybrid and embedded index modes gave the same count in every row. "Old reader" is commit
`4bc7540` reading the same upload.

| Cover | fps | Profile | Default writer, old reader | Default writer, new reader | `robust=True`, old reader | `robust=True`, new reader |
|---|---|---|---|---|---|---|
| mandelbrot | 24 | dct-v1 | 0/2 | 1/2 | 1/2 | 2/2 |
| mandelbrot | 24 | dct-v2 | 9/21 | 15/21 | 19/21 | 21/21 |
| mandelbrot | 30 | dct-v1 | 0/2 | 1/2 | 1/2 | 2/2 |
| mandelbrot | 30 | dct-v2 | 7/21 | 17/21 | 12/21 | 21/21 |
| mandelbrot | 60 | dct-v1 | 1/2 | 1/2 | 2/2 | 2/2 |
| mandelbrot | 60 | dct-v2 | 10/21 | 12/21 | 18/21 | 21/21 |
| **mandelbrot total** |  |  | 27/69 | 47/69 | 53/69 | 69/69 |
| bikes | 25 | dct-v2 | 10/10 | 10/10 | 10/10 | 10/10 |
| bigbuckbunny | 25 | dct-v2 | 5/5 | 5/5 | 5/5 | 5/5 |

`mandelbrot` is synthetic and close to a worst case. `dct-v1` fits only two 1000-byte records in
20 s, so its rows are small samples. PeerTube's encoder is not repeatable from run to run, so
counts for covers written without `robust` vary. `bikes` is live footage upscaled from 640x272 and
`bigbuckbunny` is a 5 s animated 720p excerpt, both from the scikit-video package; neither was
detailed enough to lose data. Detailed live footage at native 720p has not been tested, and
neither has YouTube.

    PEERTUBE_URL=http://localhost:9000 PEERTUBE_USERNAME=root PEERTUBE_PASSWORD=ci-root-password \
      python scripts/capacity_sweep.py --parts records --crf --peertube --robust \
      --fps 24 30 60 --output robust-peertube.json
