# streaming-db

**A Python ORM whose records live inside the pixels of an ordinary video.** Declare
dataclass models, write them into a 1280×720 cover video, upload that video to a streaming
platform, and read single records back from the platform's stream. A lookup fetches only
the few one-second segments that hold the record, not the whole video.

```python
from dataclasses import dataclass
from streaming_db.dataset import Dataset
from streaming_db.model import ModelDatabase, ModelSchema, ModelStore, generate_key

@dataclass(frozen=True)
class Post:
    id: int
    title: str
    tags: list[str]

posts = ModelSchema(Post, 'id', name='post')
key = generate_key()   # AES-256: only someone with this key can read the records
db = ModelDatabase.open(Dataset.create('blog', 'cover.mp4'), [posts], key=key)
with db.session() as session:
    session.create(Post(1, 'Hello from the pixels', ['intro']))

# Later, from anywhere that can reach the files over HTTP(S):
store = ModelStore.open('https://example.com/blog', posts, key=key)
assert store.get(1).title == 'Hello from the pixels'
assert len(store.query(lambda post: 'intro' in post.tags)) == 1
```

Status: **alpha (0.2.0)**. It works and is tested end to end, but the on-video format may
still change and the limits below are real. Live demo with an in-browser decoder:
[streaming-db.vercel.app](https://streaming-db.vercel.app/).

## Proof of concept: use it within the rules

**streaming-db is a proof of concept.** It is a research prototype, not a product. Do not store
data you cannot afford to lose, and do not rely on it in production.

- Use only videos you made or have the rights to, and only accounts that are yours.
- Follow the terms of service of every platform you upload to or read from (YouTube, Mux, a PeerTube instance, or any other). Some platforms do not allow uploads whose purpose is to carry data. Check before you upload.
- Read only through documented APIs and the stream URLs a platform gives you. Do not scrape, use undocumented endpoints, or get around access controls or DRM.
- Do not use it to hide content from moderation, to evade a platform's rules, or to carry anything unlawful.
- Hiding is not encryption, so the ORM encrypts. Give it a key and each record is sealed with AES-256-GCM before it goes into the video; without that key it reads as noise. Record sizes and the record count stay visible, and so do primary keys unless you pass `hide_keys=True`. Records written with `key=None`, and the raw key/value layer, are readable by anyone who knows the format.

You are responsible for how you use it. It is provided as is, without any warranty.

## Install

Requirements: Python 3.10+, `ffmpeg` and `ffprobe` with H.264 (`libx264`) support on PATH.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade 'pip>=24,<25'
python -m pip install -e '.[dev]'   # from a clone; or: pip install streaming-db once released
```

## Quick start (about 10 seconds)

```sh
python examples/quickstart.py
```

It makes a 12-second synthetic cover with FFmpeg, writes an `Author` and two `Post` records
in one dataset version, serves the dataset over local HTTP, and reads every record back
cold through `ModelStore.open(url, schema, key=key)`. The records are encrypted. CI runs it on every push, from the built wheel
as well as from the source tree.

## How it works

- **ORM** ([docs/models.md](https://github.com/mohofo7/streaming-db/blob/main/docs/models.md)). `ModelSchema` declares a dataclass, its
  primary key, a layout version and an optional name. Fields can be `str`, `bytes`, `int`,
  `bool`, `float`, `datetime`, `Optional[T]`, `list[T]` and nested dataclasses, with exact
  type checks. `ModelStore` gives `get`, `keys`, `create`, `update`, `delete` and reads
  pinned to an earlier version. `ModelDatabase` holds several models and batches writes from
  all of them into one version with `session()`. Queries are primary-key lookups only.
- **Encryption** ([docs/models.md#encryption](https://github.com/mohofo7/streaming-db/blob/main/docs/models.md#encryption)).
  Every store takes a required `key`. A 32-byte key seals each record with AES-256-GCM
  (the `cryptography` package), bound to its primary key; a wrong key or altered data
  fails loudly. `key=None` has to be written out to store plaintext.
- **Versioned datasets** ([docs/datasets.md](https://github.com/mohofo7/streaming-db/blob/main/docs/datasets.md)). Every write publishes a
  new immutable snapshot video and appends it to a catalog, so old versions stay readable
  and rollback is a catalog change. One local writer at a time.
- **Data in pixels** ([docs/key-value.md](https://github.com/mohofo7/streaming-db/blob/main/docs/key-value.md)). Each one-second window
  carries one 255-byte Reed–Solomon codeword, spread over 8×8 luma DCT blocks and repeated
  across frames. An index (embedded in the video, in an `index.json` sidecar, or both) maps
  keys to windows. Values are checked with SHA-256.
- **Records tied to moments** ([docs/moments.md](https://github.com/mohofo7/streaming-db/blob/main/docs/moments.md)). A record
  can belong to a second of the video, and a player has it when playback gets there.
  [Watch a recipe do it](https://streaming-db.vercel.app/moments.html).
- **Files as values** ([docs/files.md](https://github.com/mohofo7/streaming-db/blob/main/docs/files.md)). A record can
  hold a thumbnail, subtitles or a small document. `store.fits(record)` says whether the video has
  room for it.
- **Streaming reads** ([docs/transports.md](https://github.com/mohofo7/streaming-db/blob/main/docs/transports.md)). Readers fetch only the
  needed segments from HLS (MPEG-TS or fMP4), static DASH or an HTTP MP4 with byte ranges,
  with byte, request and decode limits.
- **Platforms** ([docs/providers.md](https://github.com/mohofo7/streaming-db/blob/main/docs/providers.md),
  [docs/showcase.md](https://github.com/mohofo7/streaming-db/blob/main/docs/showcase.md)). Provider adapters upload a snapshot and resolve
  the platform's 720p rendition: a mock platform, [Mux](https://www.mux.com) and a
  self-hosted [PeerTube](https://joinpeertube.org).

- **In the browser** ([js/README.md](https://github.com/mohofo7/streaming-db/blob/main/js/README.md)). One
  JavaScript file reads the same records out of a `<video>` element on your own page.

Command line, for a schema module on the import path:

```sh
streaming-db keygen blog.key        # new 0600 file; or set STREAMING_DB_KEY
streaming-db model put  --schema app.schemas:SCHEMAS --model post --key-file blog.key blog posts.json
streaming-db model get  --schema app.schemas:SCHEMAS --model post --key-file blog.key https://example.com/blog 1
streaming-db model list --schema app.schemas:SCHEMAS --model post --key-file blog.key blog
```

## Measured results

Only measured numbers are listed here. Each links to the run that produced it.

- **Through a real re-encoding platform.** The `End-to-end (PeerTube)` CI job uploads a
  six-record catalog to a self-hosted PeerTube at 24, 30 and 60 fps. The upload is a lossless
  re-encode, so PeerTube cannot pass it through and must run its own encoder; the job checks
  that no served frame is pixel-identical to the snapshot. All 54 reads (6 records × 3 index modes × 3 frame rates) come back exact
  through the ORM. ([docs/showcase.md](https://github.com/mohofo7/streaming-db/blob/main/docs/showcase.md#peertube-adapter-and-ci))
- **Through Mux.** One run on 2026-12-21 (24 fps synthetic cover) uploaded a six-record catalog
  to Mux and read it back from the live stream. All 18 reads (6 records × 3 index modes) were
  exact. A cold read fetched about 14% of the snapshot's size with a local sidecar and about
  28% with the embedded index. ([docs/showcase.md](https://github.com/mohofo7/streaming-db/blob/main/docs/showcase.md#mux))
- **Re-encoding survival, synthetic cover.** 8 of 8 packets exact after H.264 CRF 18, 23 and
  28, three CRF 23 passes, and 30 fps CFR. Cropping plus rescaling fails (0 of 8). A cold read
  of the last record after CRF 23 fetched 393,085 bytes in 0.30 s with the sidecar, out of
  4,574,792 bytes of media. ([docs/landing-benchmark.md](https://github.com/mohofo7/streaming-db/blob/main/docs/landing-benchmark.md))
- **Licensed corpus.** Exact recovery after H.264 CRF 18–28, repeated re-encoding, 30 fps CFR
  and closed-GOP HEVC on four licensed clips; failure under rescaling and cropping.
  ([docs/robustness-results.md](https://github.com/mohofo7/streaming-db/blob/main/docs/robustness-results.md))
- **Overhead.** On a *Big Buck Bunny* excerpt, marked media was about 24% larger than the same
  clip encoded without data. ([docs/key-value.md](https://github.com/mohofo7/streaming-db/blob/main/docs/key-value.md#initial-measurement-not-a-service-guarantee))

**YouTube: data survives the Studio download.** Five generated test videos uploaded to YouTube
and downloaded back from YouTube Studio (1280×720 H.264, about 3.1 Mb/s) all decoded exactly:
every window and every record, in external and embedded reads, with at most 2 raw bit errors
per 2,040-bit window. A 60 fps upload came back at 30 fps and still decoded. A sixth video
came back at 360p only and is untested. ([docs/youtube-results.md](https://github.com/mohofo7/streaming-db/blob/main/docs/youtube-results.md))
YouTube offers no permitted way to stream a video's bytes to a third-party reader,
so YouTube is a survival test, and streaming reads use platforms with documented HLS/DASH
access (Mux, PeerTube).

## Limits

- Covers must be 1280×720 with an integer frame rate (1–60 fps), 1–600 seconds long.
  Keys are 1–32 UTF-8 bytes; each occupied second holds at most 167 value
  bytes, or 1,169 with `dct-v2`. That and the video's length limit how large a record can be.
- Rescaling, cropping and timeline changes break recovery of records. The platform rendition must
  keep 1280×720. A short public text written with `origin='...'` does survive cutting and
  downscaling, but not cropping
  ([docs/clips.md](https://github.com/mohofo7/streaming-db/blob/main/docs/clips.md)).
- A signed origin shows that the text and a coarse picture came from the key's owner. It is not
  proof that a video is genuine: we forged a caption, a character's pose and whole scenes, and they still passed.
  `streaming-db compare COPY ORIGINAL` reports those changes, but needs the original video
  ([docs/signing.md](https://github.com/mohofo7/streaming-db/blob/main/docs/signing.md)).
- A very detailed, fast-moving cover can lose records when a platform re-encodes it. Writing
  with `robust=True` prevents that in our PeerTube tests, but visibly blurs the affected seconds
  ([docs/robust.md](https://github.com/mohofo7/streaming-db/blob/main/docs/robust.md)).
- Every write re-encodes the seconds of video that changed, plus the index, so writes take
  seconds and are meant to be batched. Large changes re-encode the whole video.
- Field filters (`query`) read every record of the model, unless the filter names a field listed in
  the schema's `indexes`. No joins or full-text search.
- Encryption covers record contents, and primary keys and schema names with `hide_keys=True`.
  Record count and sizes, and version history are visible to anyone with the video. Lose the
  key and the records are gone. `rotate_key` changes the key from the next version on; older
  versions keep the old one until you delete them.
- Invisibility is unproven. SSIM/PSNR are measured; no human viewing study has been run
  ([docs/visual-assessment.md](https://github.com/mohofo7/streaming-db/blob/main/docs/visual-assessment.md)).
- No production durability or concurrency guarantees. Use only video you are authorized to
  use and publish.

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

More: [benchmark report](https://github.com/mohofo7/streaming-db/blob/main/docs/benchmark-report.md),
[v2 index format](https://github.com/mohofo7/streaming-db/blob/main/docs/index-v2.md), [neural codec comparison](https://github.com/mohofo7/streaming-db/blob/main/docs/neural-codec.md),
[changelog](https://github.com/mohofo7/streaming-db/blob/main/CHANGELOG.md).

## Releasing

Bump `version` in `pyproject.toml`, move the `CHANGELOG.md` entry out of "unreleased", and
push a tag `vX.Y.Z`. The `Release` workflow builds, checks the tag against the version,
runs the quick start from the wheel and publishes to PyPI through
[trusted publishing](https://docs.pypi.org/trusted-publishers/) (PyPI publisher: this
repository, workflow `release.yml`, environment `pypi`).

## License

Apache License 2.0. See [LICENSE](LICENSE).
