# Changelog

All notable changes to this project are listed here. Versions follow
[Semantic Versioning](https://semver.org/); before 1.0, a minor version may break the API
or the on-video format.

## [0.2.0] - unreleased

Licensed under Apache-2.0. Not published to PyPI yet.

First release meant for PyPI. streaming-db is now a typed Python ORM whose records live in
video pixels and are read back from a stream.

### Added

- `PeerTubeProvider(lossless_upload=True)` and `as_mp4(..., lossless=True)` upload a lossless
  re-encode, so PeerTube cannot stream-copy it. The PeerTube CI job uses it and checks that no
  served frame is identical to the snapshot (`examples/showcase/run.py --probe --lossless-upload`).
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

### Changed

- Version 0.2.0. Package metadata now has a long description, classifiers and project URLs.

## [0.1.0] - 2026-11-08

Initial proof of concept, not published to PyPI: key/value snapshots embedded in 1280x720
H.264 video with DCT modulation and Reed-Solomon error correction, readable from HLS VOD in
`external`, `embedded` and `hybrid` index modes (#1).

[0.2.0]: https://github.com/mohofo7/streaming-db/releases/tag/v0.2.0
[0.1.0]: https://github.com/mohofo7/streaming-db/pull/1
