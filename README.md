# streaming-db

Experimental immutable key/value storage **inside ordinary video pixels**, with indexed reads
from a seekable video stream. This is a proof of concept, **not an ORM or a production database**.

The first implementation uses spatially redundant DCT modulation, Reed–Solomon error correction
and per-record SHA-256 checks. The cover remains a playable color video; source audio is retained
and re-encoded to AAC. No QR frames, subtitles or container metadata carry database contents.
Imperceptibility is an experimental goal, not a guarantee.

## Install

Requirements: Python 3.10+, `ffmpeg` and `ffprobe` with H.264 (`libx264`) support on PATH.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade 'pip>=24,<25'
python -m pip install -e '.[dev]'
```

## Quick start

Use your own authorized **1280×720** video with integer frame rate (1–60 fps), at most 600
whole seconds. Encoding preserves the timeline and dimensions, normalizes to the probed integer
frame rate, and drops any fractional final second. The container must declare video-track duration;
longer audio does not add video capacity. Provide enough whole seconds for indexes and
data; otherwise encoding fails before creating output. Existing outputs are never overwritten.

Values in the input JSON are base64-encoded arbitrary bytes, not text-only records:

```sh
python -c 'import json,base64; print(json.dumps({"id:42":base64.b64encode(b"hello").decode()}))' > records.json
streaming-db encode --cover cover.mp4 --records records.json --output artifacts/snapshot \
  --index-mode hybrid
```

The output parent directory must already exist (e.g. run `mkdir -p artifacts` first). The output
contains a normal HLS VOD playlist, one-second MPEG-TS video segments and, when requested, an
`index.json` sidecar. The sidecar contains locations and hashes, **never record values**.

Read locally, or serve the output through a local HTTP server:

```sh
python -m http.server 8000 --bind 127.0.0.1 --directory artifacts/snapshot
# In another terminal:
streaming-db get http://127.0.0.1:8000/video.m3u8 id:42 --mode embedded --output value.bin
streaming-db verify http://127.0.0.1:8000/video.m3u8 --records records.json
```

`get` writes raw value bytes to stdout unless `--output` is supplied. Read statistics go to
stderr as JSON. An output value file must not already exist. `verify` checks against independently
supplied expected values; it does not declare a record valid just because decoding returned bytes.
Python API:

```python
from streaming_db.store import VideoStore, encode

encode("cover.mp4", {"id:42": b"hello\x00world"}, "new-snapshot", mode="hybrid")
reader = VideoStore("new-snapshot/video.m3u8", mode="embedded")
assert reader.get("id:42") == b"hello\x00world"
print(reader.stats)
```

## Three index modes

| Mode | Write | Read |
| --- | --- | --- |
| `external` | Data in pixels; directory only in `index.json` | Sidecar required; verify video packet/snapshot identity before returning a value |
| `embedded` | Data **and directory** in pixels; no sidecar | Start from the video alone, with no persisted encoder state or directory cache |
| `hybrid` (default) | Both copies of the same directory | Prefer sidecar; bounded fallback to embedded directory if absent, corrupt or mismatched |

`--mode` selects a read strategy, independently of `--index-mode` used for writing. A hybrid
snapshot can be read with any strategy. Embedded reads cannot work on an external-only snapshot.
`--sidecar` may explicitly supply a local file or a same-origin HTTP URL; otherwise `index.json`
is resolved next to the playlist. Snapshot IDs, page digests and record headers bind an index to
the corresponding video. A missing key raises `KeyError`; damaged/mismatched data raises
`IntegrityError`. Neither silently triggers a full scan. If a sidecar says a key is absent, one
existing record is checked to establish media identity before reporting absence.

## Immutable datasets

For pinned snapshot versions, record-level CRUD, rollback, and the single-writer catalog
guarantees, see [docs/datasets.md](docs/datasets.md). The typed `ModelSchema`/`ModelStore`
layer over the same key space is documented in [docs/models.md](docs/models.md).

## On-video layout and random access

- Each one-second window carries at most one independently decodable 255-byte codeword.
- RS(255,223) corrects up to 16 erroneous bytes per codeword. CRC32 checks framing; SHA-256
  checks recovered values. Each bit is embedded in six scattered 8×8 luma DCT blocks, and the
  packet is repeated across frames in its own window. The reader decodes at most one second
  (up to 60 frames) per requested window and samples up to eight frames for watermark extraction.
- A packet has 195 payload bytes. A data-fragment header consumes 28, leaving **167 value bytes
  per occupied second**, before index/unused-cover overhead. This is nominal capacity, not a
  measured universal reliable bitrate.
- V2 embedded/hybrid slots 0 and 1 are redundant bootstrap copies, and the root page is at slot
  2. Digest-linked pages are assigned breadth-first; all modes use the same canonical page and
  data-slot layout. External mode leaves the index slots without packets. V1 snapshots retain
  their original layout. See [docs/index-v2.md](docs/index-v2.md) for the binary format, limits,
  versioning and lookup bounds. There is no whole-video decode dependency.
- Addresses are time windows, not byte offsets in the original file. The HLS playlist of the
  *current* rendition locates media segments. Re-encoding can change bytes, but must retain
  dimensions, timebase/timeline, and this version's independent one-second segment layout.
- Records are placed in sorted-key order, spreading free cover time between them; the last
  record in a multi-record snapshot ends at the last full video second. An external lookup
  reads just its data windows plus playlist/sidecar metadata. A typical embedded lookup reads
  the bootstrap, root-to-leaf path and its data windows. Backup-bootstrap/fallback attempts are
  bounded.

V2 supports **1–32 UTF-8 bytes/key**, **0–4096 bytes/value**, and **1–600 seconds**; the number
of records is derived from the canonical page and data-slot capacity. Legacy v1 snapshots retain
the **1–6 unique key** limit. Over-capacity inputs are rejected before output is created.

This is actual seekable **HLS VOD**, not a forward-only pipe pretending to seek. The snapshot's
own one-second playlist uses a strict reader that fetches exactly one segment per window. The
readers fetch only same-origin segments that are needed, with byte/request/decode limits and
timeouts; downloaded bytes are decoded locally without giving FFmpeg network access.
An HTTP-hosted H.264 MP4 can be read the same way with validated byte-range requests
([docs/mp4-range.md](docs/mp4-range.md)). Platform-style renditions also work: HLS with any
segment length (MPEG-TS or fMP4, byte ranges, a master playlist with an explicit 1280×720
choice), static DASH (`SegmentTemplate`, `SegmentList`, `SegmentBase` + `sidx`), GOPs that do
not line up with windows, and H.264/HEVC/VP9/AV1. See [docs/transports.md](docs/transports.md).
Resizing, cropping and variable-rate/timeline-changing transformations are not supported yet.

`ReadStats` is cumulative since reader construction: application response-body bytes (or file
bytes for a local source), requests, segment slots, decoded frame count and lookup time. It is
**not** a TCP wire-byte counter and excludes protocol headers. Playlist metadata can grow with
video length; there is no claim of mathematically constant total network cost. A corrupt or
unsupported source fails explicitly instead of downloading the remaining video.

## Tests and reproducible experiments

```sh
python -m pytest -q
ruff check .
python scripts/benchmark.py --cover cover.mp4 --output artifacts/benchmark
```

Tests create small synthetic covers locally and need no network downloads. HTTP integration
tests forbid every unrelated video segment on the server, recover a record in the final second,
and compare client body-byte counts against server transfers. They cover all three modes,
fallbacks, wrong identities, corrupt packets, binary values, unsafe playlists and output safety.

The benchmark uses a real cover supplied by you. It produces a no-data reference and a hybrid
snapshot using matched encoding pipelines, then re-encodes **both** at H.264 CRF 18/23/28.
It verifies all three read strategies over loopback HTTP, records cold end-of-video reads, and
reports SSIM/PSNR, actual media size and payload size in `report.json`. Baseline/CRF18/CRF23
failure makes the command exit nonzero; CRF28 is an explicitly reported stress test. SSIM/PSNR
are whole-clip averages, including windows without data, **not evidence of human imperceptibility**.

### Initial measurement (not a service guarantee)

One 32-second 720p/24fps excerpt (seconds 45–77) from *Big Buck Bunny*, 716 payload bytes,
H.264/yuv420p, two encoding passes for the CRF cases:

| Case | Exact recovery, all 3 read strategies | SSIM vs matched no-data reference | PSNR |
| --- | --- | --- | --- |
| Initial CRF18 encode | Yes | 0.985523 | 44.82 dB |
| Additional CRF18 | Yes | 0.984840 | 44.54 dB |
| Additional CRF23 | Yes | 0.983390 | 43.76 dB |
| Additional CRF28 | Yes | 0.982903 | 43.03 dB |

In the additional CRF23 rendition, a cold last-record read fetched **661,814 bytes / one media
segment** externally, or **2,206,969 bytes / four media segments** embedded, versus **9,950,652
bytes** for all media segments. Both also fetch small metadata files; the byte counts include
those response bodies. Original marked media occupied 17,571,420 bytes versus 14,202,084 without
data: about **24% size overhead** in this test. Reliable capacity, visual quality and overhead
depend on the cover and encoding. This tiny experiment does not establish a universal bound.

A second 20-second 720p/24fps excerpt from the same film also recovered all 716 bytes in all
three read strategies after each CRF. For additional CRF23, its whole-clip SSIM was 0.971057
and PSNR 42.84 dB; cold last-record reads fetched 254,974 bytes externally or 1,183,113 bytes
embedded, against 5,460,272 bytes for all media. These are two excerpts of one animated film,
not a broad content or perceptual evaluation.

Sample provenance: *Big Buck Bunny*, © copyright 2008, Blender Foundation / www.bigbuckbunny.org,
[CC BY 3.0](https://creativecommons.org/licenses/by/3.0/),
[license information](https://peach.blender.org/about/). Source archive:
[720p H.264](https://download.blender.org/peach/bigbuckbunny_movies/big_buck_bunny_720p_h264.mov.zip).
Excerpt, frame-rate normalization and data embedding are modifications. Large sample media and
generated benchmark outputs are deliberately not committed.

### Corpus robustness matrix and blinded viewing package

[docs/robustness-results.md](docs/robustness-results.md) has the support/limitations matrix
and per-case measurements on a four-clip licensed corpus ([docs/corpus.md](docs/corpus.md)):
exact recovery with bounded HLS reads after H.264 CRF 18–28, repeated re-encoding, 30 fps CFR
and closed-GOP HEVC; failure under rescaling and cropping; VP9/AV1 offline diagnostics only.
Run it with `python scripts/benchmark.py --corpus manifest.json --output DIR`
([docs/benchmark-report.md](docs/benchmark-report.md)). `scripts/blind_package.py` exports
blinded clean/marked trials for a human viewing study
([docs/visual-assessment.md](docs/visual-assessment.md)); no participant data exists yet.

## What this does not prove

No YouTube/other streaming integration has been attempted. No arbitrary codec, resolution,
provider keyframe layout or repeated transcoding is guaranteed. An opt-in VideoSeal neural
candidate was compared and rejected for now ([docs/neural-codec.md](docs/neural-codec.md)). Visual concealment is not encryption or authentication;
public fixed embedding locations are not a security boundary. Only use authorized cover material.
No blinded human perceptual assessment has been run (only the package/procedure exists), and no production durability/concurrency claims are made.
The next useful experiments are broader covers/transforms within `dct-v1`, not adding an ORM
before the media channel's limits are established.
