# Codec capacity: `dct-v2`

`dct-v2` is a second codec profile. It writes 7 Reed–Solomon codewords into every
one-second window, where `dct-v1` writes 1. Packets, RS(255,223), CRC32 and the index are
the same; only the number of packets per window changes.

| Profile | Coefficient pairs per 8x8 block | Copies per bit | Strength | Codewords per window | Record bytes per window |
|---|---|---|---|---|---|
| `dct-v1` | 1: (2,3)/(3,2) | 6 | 32 | 1 | 167 |
| `dct-v2` | 2: (2,3)/(3,2), (1,4)/(4,1) | 2 | 32 | 7 | 1169 |

`dct-v1` stays the default and its output is byte-identical to earlier releases.

## Use

```python
from streaming_db import encode
from streaming_db.dataset import Dataset

encode('cover.mp4', records, 'out', profile='dct-v2')
Dataset.create('catalog', 'cover.mp4', profile='dct-v2')   # the ORM uses this
```

CLI: `streaming-db encode --profile dct-v2 ...`. Readers need no option: the sidecar
`index.json` names the profile, and without a sidecar the reader decodes window 0 (then
window 1) and tries each profile in `media.DETECT_ORDER` on the same frames. Index slot `s`
lives in window `s // 7`, lane `s % 7`, except that slots 1 and 7 swap, so the second
bootstrap copy stays in window 1. A `dct-v2` dataset catalog records `"codec": "dct-v2"`.

Readers older than this change cannot read `dct-v2` videos.

## Measurements

All numbers are from `scripts/capacity_sweep.py` at commit `2514d5c` (clean tree), FFmpeg
6.1.1, run 2026-12-17 in the cloud sandbox. Raw JSON: `capacity-bits.json`,
`capacity-records.json` (handed to the paper; see `paper/results/` once added).
**All covers are synthetic** (FFmpeg `testsrc2` and `mandelbrot`, 1280x720). The licensed
natural corpus was not reachable from the sandbox.

    python scripts/capacity_sweep.py --parts bits --output capacity-bits.json
    PEERTUBE_URL=http://localhost:9000 PEERTUBE_USERNAME=root PEERTUBE_PASSWORD=ci-root-password \
      python scripts/capacity_sweep.py --parts records --peertube --fps 24 30 60 \
      --output capacity-records.json

### Layouts against bit errors

Random codewords in every window of a 6 s, 24 fps cover (both covers pooled), re-encoded
with x264 (`-preset fast`, 1 s GOP), decoded with the normal 8-frame window average. Each
CRF cell is codewords within RS reach (at most 16 byte errors) / codewords, with the worst
byte errors in one codeword in brackets. "Nominal record bit/s" is codewords per window
x 167 record bytes x 8.

| Layout | Codewords per window | Nominal record bit/s | Min luma PSNR (dB) | CRF 18 | CRF 23 | CRF 28 | CRF 33 | Profile |
|---|---|---|---|---|---|---|---|---|
| p1-r1-s24 | 7 | 9352 | 40.8 | 84/84 (1) | 83/84 (19) | 0/84 (109) | 0/84 (255) |  |
| p1-r1-s32 | 7 | 9352 | 38.7 | 84/84 (0) | 84/84 (3) | 20/84 (49) | 0/84 (197) |  |
| p1-r2-s24 | 3 | 4008 | 41.5 | 36/36 (0) | 36/36 (1) | 21/36 (40) | 13/36 (253) |  |
| p1-r2-s32 | 3 | 4008 | 39.3 | 36/36 (0) | 36/36 (0) | 36/36 (11) | 18/36 (119) |  |
| p1-r3-s24 | 2 | 2672 | 41.5 | 24/24 (0) | 24/24 (0) | 24/24 (12) | 12/24 (253) |  |
| p1-r3-s32 | 2 | 2672 | 39.3 | 24/24 (0) | 24/24 (0) | 24/24 (3) | 13/24 (72) |  |
| p2-r1-s24 | 14 | 18704 | 37.9 | 168/168 (1) | 168/168 (8) | 13/168 (116) | 0/168 (255) |  |
| p2-r1-s32 | 14 | 18704 | 35.7 | 168/168 (0) | 168/168 (2) | 117/168 (31) | 0/168 (206) |  |
| p2-r2-s24 | 7 | 9352 | 37.9 | 84/84 (0) | 84/84 (1) | 78/84 (24) | 35/84 (255) |  |
| p2-r2-s32 | 7 | 9352 | 35.7 | 84/84 (0) | 84/84 (0) | 84/84 (3) | 40/84 (115) | dct-v2 |
| p2-r3-s24 | 4 | 5344 | 38.6 | 48/48 (0) | 48/48 (0) | 48/48 (7) | 24/48 (253) |  |
| p2-r3-s32 | 4 | 5344 | 36.4 | 48/48 (0) | 48/48 (0) | 48/48 (1) | 27/48 (74) |  |
| p3-r1-s24 | 21 | 28056 | 36.0 | 252/252 (0) | 252/252 (3) | 93/252 (90) | 0/252 (242) |  |
| p3-r1-s32 | 21 | 28056 | 33.9 | 252/252 (0) | 252/252 (1) | 235/252 (25) | 0/252 (192) |  |
| p3-r2-s24 | 10 | 13360 | 36.3 | 120/120 (0) | 120/120 (0) | 119/120 (18) | 57/120 (198) |  |
| p3-r2-s32 | 10 | 13360 | 34.1 | 120/120 (0) | 120/120 (0) | 120/120 (3) | 60/120 (90) |  |
| p3-r3-s24 | 7 | 9352 | 36.0 | 84/84 (0) | 84/84 (0) | 84/84 (1) | 42/84 (149) |  |
| p3-r3-s32 | 7 | 9352 | 33.9 | 84/84 (0) | 84/84 (0) | 84/84 (0) | 60/84 (34) |  |
| p4-r1-s24 | 28 | 37408 | 34.8 | 336/336 (0) | 336/336 (3) | 136/336 (83) | 0/336 (255) |  |
| p4-r1-s32 | 28 | 37408 | 32.7 | 336/336 (0) | 336/336 (1) | 334/336 (17) | 0/336 (209) |  |
| p4-r2-s24 | 14 | 18704 | 34.8 | 168/168 (0) | 168/168 (0) | 168/168 (15) | 80/168 (254) |  |
| p4-r2-s32 | 14 | 18704 | 32.7 | 168/168 (0) | 168/168 (0) | 168/168 (2) | 84/168 (122) |  |
| p4-r3-s24 | 9 | 12024 | 35.0 | 108/108 (0) | 108/108 (0) | 108/108 (2) | 54/108 (247) |  |
| p4-r3-s32 | 9 | 12024 | 32.8 | 108/108 (0) | 108/108 (0) | 108/108 (0) | 75/108 (52) |  |
| p1-r6-s32 | 1 | 1336 | 39.3 | 12/12 (0) | 12/12 (0) | 12/12 (0) | 12/12 (14) | dct-v1 |


With luma PSNR held above 35 dB, 7 codewords per window is the most any layout carried
with every codeword within RS reach through CRF 28. `dct-v2` is `p2-r2-s32`, picked from an
earlier pilot run of the same grid; `p3-r3-s24` performs about the same (36.0 dB). `p1-r2-s32` gives 3
codewords per window at `dct-v1`'s PSNR (39.3 dB), and `p4-r2-s32` gives 14 at 32.7 dB;
neither is registered.

### Records read back exactly

Each cover (20 s) is filled with as many 1000-byte random records as the hybrid index
allows, encoded by the writer, then re-encoded by x264 to 1 s HLS, or uploaded to a
throwaway PeerTube v8.3.2 (`ci/peertube`, which re-encodes with its default x264 profile).
Every record is read cold with `VideoStore` (`ProviderStore` for PeerTube) and compared
byte for byte. PeerTube really re-encodes these uploads (checked separately on an 8 s `testsrc2`
`dct-v2` snapshot uploaded the same way: its 720p rendition is 1313 kb/s from PeerTube's own
libx264 (Lavc61) against a 4485 kb/s upload, and 0 of 48 decoded frames are identical). Cells are exact records / records, hybrid mode; embedded mode is the same
unless shown.

|---|---|---|---|---|---|---|---|---|---|
| `dct-v1` | testsrc2 | 24 | 800 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 |
| `dct-v2` | testsrc2 | 24 | 8400 | 21/21 | 21/21 | 21/21 | 21/21 | 21/21 | 21/21 |
| `dct-v1` | testsrc2 | 30 | 800 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 |
| `dct-v2` | testsrc2 | 30 | 8400 | 21/21 | 21/21 | 21/21 | 21/21 | 20/21 | 21/21 |
| `dct-v1` | testsrc2 | 60 | 800 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 |
| `dct-v2` | testsrc2 | 60 | 8400 | 21/21 | 21/21 | 21/21 | 21/21 | 11/21 (0 embedded) | 21/21 |
| `dct-v1` | mandelbrot | 24 | 800 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 1/2 |
| `dct-v2` | mandelbrot | 24 | 8400 | 21/21 | 21/21 | 21/21 | 21/21 | 0/21 | 8/21 |
| `dct-v1` | mandelbrot | 30 | 800 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 0/2 |
| `dct-v2` | mandelbrot | 30 | 8400 | 21/21 | 21/21 | 21/21 | 21/21 | 2/21 (0 embedded) | 11/21 |
| `dct-v1` | mandelbrot | 60 | 800 | 1/2 | 1/2 | 2/2 | 2/2 | 0/2 | 1/2 |
| `dct-v2` | mandelbrot | 60 | 8400 | 17/21 | 17/21 | 21/21 | 13/21 (10 embedded) | 0/21 | 11/21 |

"Payload bit/s" is record bytes stored / cover seconds. `dct-v1` holds only 2 records in a
20 s cover because each 1000-byte record needs 6 windows; its per-window ceiling is
1336 bit/s, `dct-v2`'s is 9352 bit/s.

What this shows:

- On `testsrc2`, `dct-v2` stores 10.5x the records of `dct-v1` (8400 vs 800 bit/s) and
  reads all of them back exactly through x264 CRF 18-28 and through PeerTube at 24, 30 and
  60 fps. At CRF 33 it starts to lose records at 30 and 60 fps.
- On `mandelbrot` (dense high-frequency detail), PeerTube's re-encode breaks both
  profiles: `dct-v1` recovered 2 of 6 records over the three frame rates and `dct-v2` 30
  of 63. Through x264, `dct-v2` holds to CRF 28 at 24 and 30 fps and fails at CRF 33,
  where `dct-v1` still holds at 24 and 30 fps.
- At 60 fps on `mandelbrot`, even the writer's own output lost records for both profiles
  (`dct-v1` 1/2, `dct-v2` 17/21). Not investigated yet.
- So the claim that the code over-protects holds for low-detail covers. On high-detail
  covers through a platform re-encode, neither profile is reliable yet.

Not done: per-window adaptive strength, a lower RS overhead (both need format signalling
beyond the profile name), natural (non-synthetic) covers, YouTube.
