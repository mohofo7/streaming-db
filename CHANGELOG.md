# Changelog

All notable changes to this project are listed here. Versions follow
[Semantic Versioning](https://semver.org/); before 1.0, a minor version may break the API
or the on-video format.

## [Unreleased]

### Added

- Signed origins: `encode(..., origin=SignedOrigin(text, key))` and `streaming-db encode
  --signing-key-file` sign the origin text, the time and a coarse picture into every two
  seconds. `check_signature(video, public_key)` and `streaming-db origin FILE --public-key KEY`
  check a video or a clip of it. This stops a signature being copied onto another video as it
  is, but not a skilled forger; read [docs/signing.md](docs/signing.md) before relying on it.
  `streaming-db signing-key PATH` makes a key. Datasets cannot sign yet.
- `compare(copy, original)` and `streaming-db compare COPY ORIGINAL` find a clip in the original
  video and report where its picture or sound differs. This catches the fakes that a signature
  misses, apart from very small or faint changes. It works on any video, signed or not. See
  [docs/signing.md](docs/signing.md#comparing-with-the-original).
- Files as values ([docs/files.md](docs/files.md)): values are no longer limited to 4,096 bytes, only by
  the length of the video. `ModelStore.fits(record)` and `Dataset.free_bytes(key)` say whether a
  value has room, and a write that does not fit is refused before encoding, with the seconds of
  video it needs. The browser library reads long values too. Older releases cannot.
- Indexed fields: `ModelSchema(..., indexes=('genre',))` lets `query(genre='drama')` read only the
  matching records, in Python and in the browser library. Encrypted datasets reveal no values and
  not which records share one. See [docs/models.md](docs/models.md#indexed-fields).
- `query` in the browser library also takes an object of field values.
- Clips that say where they came from: `encode(..., origin='title and URL')`,
  `Dataset.create(origin=...)` and `streaming-db encode --origin` mark a short public text into
  every frame. `read_origin(video)` and `streaming-db origin FILE` read it back from any piece
  cut from the video, also after a re-encode or a 360p or 480p repost. It costs picture
  quality, so it is off by default. A dataset created with an origin needs this version. See
  [docs/clips.md](docs/clips.md).
- Records tied to moments ([docs/moments.md](docs/moments.md)): `ModelSchema(..., moment='at')` stores
  each record so that a player has it when playback reaches the second in that field, and
  `ModelStore.between(start, end)` reads one stretch of the video. `encode`, `Dataset.create` and
  `Dataset.apply` take `moments`, and `Dataset.moments()` lists them.
- Showcase page `moments.html`: a recipe whose cards are read from the video as it plays.
- Browser library, `js/streaming-db.js`: reads typed records out of a `<video>` element, by primary
  key or as the video plays. It reads index v2 to v4, every codec profile, encrypted records and
  hidden primary keys. See [js/README.md](js/README.md). It is not on npm.
- YouTube survival results (`docs/youtube-results.md`): all 5 test videos that YouTube Studio
  returned at 720p decoded exactly with `dct-v1`. A sixth came back at 360p only and is untested.
- Showcase page `mux.html`: plays a video from Mux and reads its records in the browser as it plays.
  `showcase/build_mux.py` builds and uploads that video.
- Detailed covers: `encode(..., robust=True)`, `Dataset.create(robust=True)` and
  `streaming-db encode --robust` rehearse a platform's bitrate-capped re-encode and soften the
  seconds that would lose data. Readers now try the clean frames of a damaged window, which
  also recovers more from existing videos. The video format is unchanged; a dataset created
  with `robust=True` needs this version. See [docs/robust.md](docs/robust.md).
- Snapshots whose one-second segments exceed the reader's 8 MiB limit are written again under a
  rate cap, so very detailed 60 fps covers stay readable.
- `ModelStore.query(where=None, *, version=None, **fields)` filters records by field equality, a
  function of the record, or both. It reads every record of the model.
- `hide_keys=True` on `ModelStore`, `ModelDatabase` and their `open` replaces primary keys and
  schema names in the index with keyed tokens.
- `ModelDatabase.rotate_key(new_key, hide_keys=None)` re-encrypts the dataset in one version.
- CLI: `streaming-db model query` and `model rotate-key`, and `--hide-keys` on `model` commands.
- `Dataset.records(version=None, match=None)` reads many records with one index lookup.

### Changed

- Dataset writes re-encode only the seconds of video that changed and copy the rest from the
  previous snapshot ([docs/datasets.md](docs/datasets.md#io-cost)). Datasets now write index v4
  for this. All existing videos stay readable, but older releases cannot read new snapshots.
- `ModelStore.query` no longer raises `UnsupportedQuery`. Custom `ModelBackend` classes need
  `records` for `query` and hidden keys, `rewrite` for `rotate_key`, and `keys` for encrypted
  writes.

## [0.2.0] - unreleased

Licensed under Apache-2.0. Not published to PyPI yet.

First release meant for PyPI. streaming-db is now a typed Python ORM whose records live in
video pixels and are read back from a stream.

### Added

- `PeerTubeProvider(lossless_upload=True)` and `as_mp4(..., lossless=True)` upload a lossless
  re-encode, so PeerTube cannot stream-copy it. The PeerTube CI job uses it and checks that no
  served frame is identical to the snapshot (`examples/showcase/run.py --probe --lossless-upload`).
- Lower renditions: `encode(..., renditions=(360, 480, 720))`, `Dataset.create(renditions=)`
  and `streaming-db encode --renditions 360,480,720` pick the new `dct-rend-v1` codec profile
  (8x8 DCT on a 640x360 grid, same payload per window as dct-v1). Readers take the rendition
  to read: `VideoStore(rendition=480)`, `get --rendition 480`, `PeerTubeProvider(height=480)`;
  any 16:9 rendition at or above 360p is scaled to the profile grid. The sidecar names the
  profile; without one it is detected from the media. dct-v1 data is unchanged. See
  [docs/renditions.md](docs/renditions.md).
- Codec profile `dct-sync-v1`: dct-v1's data layout plus a pilot pattern (a 128x128 tile of
  16-pixel ±2 luma cells, block-DC only). The reader finds the platform's crop, pad and
  rescale from the pilot and realigns the frame to the 8x8 block grid before decoding, so
  records survive cropping and resizing. Untouched videos decode with no extra cost, and a
  dct-v1 reader still reads them. `encode(..., profile='dct-sync-v1')`; readers detect it.
  `scripts/benchmark.py --codec dct-sync` and new cases `crop-asymmetric`, `crop-downscale`,
  `letterbox`.
- Record encryption: `ModelStore`, `ModelDatabase` and their `open` take a required `key`.
  A 32-byte key (`generate_key()`) seals every record with AES-256-GCM, bound to its primary
  key; `key=None` stores plaintext. New errors `InvalidKey`, `WrongKey`, `EncryptedRecord`.
  CLI: `streaming-db keygen FILE`, and `model` commands need `--key-file`,
  `STREAMING_DB_KEY` or `--no-encryption`. New dependency: `cryptography`.
  See [docs/models.md#encryption](docs/models.md#encryption).
- Typed ORM (`streaming_db.model`): `ModelSchema` over dataclasses (str, bytes, int, bool,
  float, datetime, Optional, list, nested dataclasses), `ModelStore` with
  `get`/`keys`/`create`/`update`/`delete` and pinned-version reads, `ModelDatabase` with
  several named models and `ModelSession` batched writes, and a `ModelBackend` protocol for
  custom storage (#14, #22). See [docs/models.md](docs/models.md).
- `streaming-db model get|put|list` command line (#22).
- Immutable versioned datasets with record CRUD, pinned reads, rollback and a single-writer
  lock (#13).
- Scalable v2 index with bounded multi-level paging: keys 1-32 bytes, values up to 4096
  bytes, covers up to 600 seconds (#12).
- Bounded reads from HTTP MP4 with byte ranges (#11), and from platform-style renditions:
  HLS with any segment length (MPEG-TS or fMP4), static DASH, GOPs that do not line up with
  windows, H.264/HEVC/VP9/AV1 (#20).
- Provider adapters: contract and mock platform (#17), Mux (#21), and a self-hosted PeerTube
  adapter used by the end-to-end CI job (#23).
- End-to-end showcase (`examples/showcase/run.py`) and a quick start
  (`examples/quickstart.py`) that runs in CI.
- YouTube transcode survival kit (`scripts/provider_survival.py`, #19). Results are pending.
- Robustness benchmarks and a blinded visual-assessment package (#9); VideoSeal neural codec
  evaluated and not adopted (#10).
- Project landing page (`docs/index.html`, #18) and a live in-browser decoder showcase
  (`showcase/`, #24).
- Release workflow that builds and checks the package on every push and publishes to PyPI
  from a `v*` tag through trusted publishing.

- Codec profile `dct-v2`: 7 Reed–Solomon codewords per one-second window instead of 1
  (about 7x the record capacity), opt-in with `profile='dct-v2'` on `encode` and
  `Dataset.create`, or `--profile` on the CLI. Readers detect the profile. `dct-v1` is
  unchanged and stays the default. Capacity sweep `scripts/capacity_sweep.py`; results in
  [docs/capacity.md](docs/capacity.md) (#32).

### Changed

- Version 0.2.0. Package metadata now has a long description, classifiers and project URLs.

## [0.1.0] - 2026-11-08

Initial proof of concept, not published to PyPI: key/value snapshots embedded in 1280x720
H.264 video with DCT modulation and Reed-Solomon error correction, readable from HLS VOD in
`external`, `embedded` and `hybrid` index modes (#1).

[0.2.0]: https://github.com/mohofo7/streaming-db/releases/tag/v0.2.0
[0.1.0]: https://github.com/mohofo7/streaming-db/pull/1
