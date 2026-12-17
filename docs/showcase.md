# End-to-end showcase (Phase 7)

A small product catalog (`Product(sku, name, price_cents, in_stock)`, 6 records) is encoded
into one 20 s 1280×720 hybrid snapshot, uploaded to a video platform, and every product is
read back cold through the platform's stream with the typed ORM (`ModelStore.get(sku)`).
The records are encrypted with AES-256-GCM under a random key made for each run, so the
platform only ever holds ciphertext.

```bash
pip install -e '.[dev]'
python examples/showcase/run.py --provider mock --output results/mock.json
MUX_TOKEN_ID=... MUX_TOKEN_SECRET=... \
  python examples/showcase/run.py --provider mux --probe --output results/mux.json
```

Each read uses a new reader (cold: no cached manifest, index or segments). The output JSON
records, per product and index mode: exact match, bytes received, requests and their paths,
and wall time. `--probe` also runs `ffprobe` on the platform stream (codec, size, frame rate,
keyframes), since no platform documents those.

Index modes on a video platform:

| Mode | Index from | Notes |
| --- | --- | --- |
| `embedded` | the video itself | no extra file; reads the root window first, so more segments |
| `external` | local `index.json` sidecar | the platform hosts only the video, so the sidecar stays with the reader |
| `hybrid` | local sidecar, falls back to embedded | a wrong or stale sidecar still reads correctly |

A sidecar from a different snapshot is also tried: `external` must fail with an integrity
error, `hybrid` must fall back to the embedded index and still return the exact record.

## PeerTube adapter and CI

[PeerTube](https://joinpeertube.org) is an open-source (AGPL) video platform that runs in
Docker, so CI can upload to a real platform that re-encodes, not just a file server.
`streaming_db.providers.peertube.PeerTubeProvider` uses its documented REST API:

- `upload(path)`: same MP4 remux as Mux, OAuth password login
  (`$PEERTUBE_USERNAME`, `$PEERTUBE_PASSWORD`), `POST /api/v1/videos/upload` as a public
  video, then polls until the video is published with an HLS rendition.
- `resolve(asset)`: needs no credentials; picks the 1280×720 HLS file and returns its
  per-resolution playlist. The rendition ID is the file ID plus fps, so a re-transcode
  raises `RenditionChanged`.
- `$PEERTUBE_URL` is the instance, for example `http://localhost:9000`.

Run it locally:

```bash
docker compose -f ci/peertube/docker-compose.yml up -d   # ready in about 10 s
PEERTUBE_URL=http://localhost:9000 PEERTUBE_USERNAME=root PEERTUBE_PASSWORD=ci-root-password \
  python -m pytest -v tests/test_peertube.py
```

The `End-to-end (PeerTube)` workflow (`.github/workflows/e2e.yml`) does the same on every
push and pull request: it runs the showcase at 24, 30 and 60 fps, checks every record reads
back exactly in all three index modes, and checks that the stream was re-encoded: no decoded
frame of PeerTube's rendition is identical to the snapshot's. The job uploads a lossless
re-encode of the snapshot (`--lossless-upload`, x264 at quantiser 0, same pixels). A plain remux
is not enough: PeerTube stream-copies an upload that passes its quick-transcode check, and on
2026-12-17 it served the 30 and 60 fps showcase snapshots back unchanged (600 of 600 frames
identical at 30 fps) while it did re-encode the 24 fps one. The compose file is test-only: fixed passwords, no
SMTP, signup off.

Other open-source options were not chosen: MediaMTX, nginx-rtmp and Owncast are live-stream
servers (MediaMTX only remuxes), so they give no seekable VOD after a platform-style
transcode.

## Mux adapter

`streaming_db.providers.mux.MuxProvider` implements the provider contract with the standard
library only:

- `upload(path)`: remuxes the snapshot's HLS segments into one MP4 without re-encoding (or
  takes an MP4 as is), creates a direct upload (`POST /video/v1/uploads`, public playback
  policy, optional `video_quality`), `PUT`s the file, then polls the upload and the asset
  until it is `ready`.
- `resolve(asset)`: reads the asset, requires a public playback ID and a 1280×720 video track,
  and returns `https://stream.mux.com/{PLAYBACK_ID}.m3u8?max_resolution=720p`. The rendition
  ID is the video track ID plus frame rate, so a re-ingested asset raises `RenditionChanged`.
- Credentials: `$MUX_TOKEN_ID` and `$MUX_TOKEN_SECRET`, read on every call, never put in an
  error message.
- Not done: signed playback (JWT `?token=`). Public playback IDs are readable by anyone who
  has the ID.

`tests/test_mux.py` runs the adapter against a local fake of the documented API that
repackages the upload as HLS behind a master playlist (360p and 720p variants), so reads go
through the generic HLS reader. `test_real_mux_round_trip` uploads to real Mux and is skipped
unless `MUX_TOKEN_ID`, `MUX_TOKEN_SECRET` and `STREAMING_DB_MUX_INTEGRATION=1` are set.

## Results

### Mock provider (local, not a platform)

Run 2026-12-15 in the cloud sandbox (Python 3.13, FFmpeg 6.1.1), synthetic `testsrc2` cover
at 24 fps. The mock serves the snapshot's own one-second TS segments over a local HTTP
server with signed, expiring URLs; no transcode. Snapshot on disk: 11,495,683 bytes.

| Mode | Exact | Bytes per cold read | Requests | Time |
| --- | --- | --- | --- | --- |
| embedded | 6/6 | 2,443,841–2,513,589 | 5 | 1.04–1.13 s |
| external (local sidecar) | 6/6 | 605,595–638,307 | 3 | 0.24–0.28 s |
| hybrid (local sidecar) | 6/6 | 605,595–638,307 | 3 | 0.25–0.28 s |

Mismatched sidecar: `external` failed with `IntegrityError: Record identity mismatch`;
`hybrid` fell back to the embedded index and returned the exact record.

### PeerTube (self-hosted, real transcode)

Run 2026-12-16 in the cloud sandbox (Python 3.13, FFmpeg 6.1.1) against PeerTube v8.3.2 in
Docker (`ci/peertube/docker-compose.yml`), synthetic `testsrc2` cover, plain remux upload.
Caveat found later (2026-12-17): with a remux upload PeerTube stream-copied the 30 and 60 fps
snapshots, so only the 24 fps rows below went through its encoder; CI now forces and checks
the re-encode (see above). At 24 fps PeerTube re-encoded the upload with its default x264 profile into one 720p HLS rendition (fragmented MP4 with
byte ranges). Measured with `--probe` at 24 fps: H.264 High, 1280×720, about 2.7 Mbit/s,
keyframes every 2 s (the snapshot has one per second). Upload plus transcode took about 5 s.

| fps | Snapshot on disk | Mode | Exact | Bytes per cold read | Requests | Time |
| --- | --- | --- | --- | --- | --- | --- |
| 24 | 11,500,007 | embedded | 6/6 | 2,547,027–3,916,315 | 4–5 | 0.94–1.31 s |
| 24 | | external | 6/6 | 1,204,127–1,328,514 | 4 | 0.25–0.36 s |
| 24 | | hybrid | 6/6 | 1,204,127–1,328,514 | 4 | 0.24–0.35 s |
| 30 | 13,298,039 | embedded | 6/6 | 5,247,287–8,033,285 | 4–5 | 1.23–1.75 s |
| 30 | | external | 6/6 | 2,440,152–2,664,013 | 4 | 0.31–0.53 s |
| 30 | | hybrid | 6/6 | 2,440,152–2,664,013 | 4 | 0.26–0.50 s |
| 60 | 19,913,195 | embedded | 6/6 | 7,799,130–11,918,089 | 4–5 | 1.71–2.52 s |
| 60 | | external | 6/6 | 3,679,047–3,956,620 | 4 | 0.34–0.76 s |
| 60 | | hybrid | 6/6 | 3,679,047–3,956,620 | 4 | 0.40–0.81 s |

Mismatched sidecar at every frame rate: `external` failed with `IntegrityError`, `hybrid`
fell back and returned the exact record. Times are on a local network, so they mostly
measure decoding, not transfer.

### Mux

Not run yet. It needs a Mux account (free plan), an API token with Video read/write, network
access to Mux, and approval to upload. Things only the real run can answer:

- whether Mux's 720p rendition is exactly 1280×720 and keeps the `dct-v1` signal;
- the segment container, codec and keyframe spacing (`--probe`);
- whether Mux serves rendition playlists and segments from the same host as
  `stream.mux.com` without redirects. The bounded reader rejects cross-origin resources and
  redirects; if Mux needs either, the reader must allow the provider's hosts explicitly.

Failures will be recorded here as measured, not worked around.
