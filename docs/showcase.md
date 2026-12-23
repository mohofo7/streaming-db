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

**Run 1, 2026-12-21** on the user's Windows PC (Python 3.12.10, FFmpeg 6.1.1), free plan,
default video quality, synthetic `testsrc2` cover at 24 fps, snapshot 11,484,403 bytes.
Upload plus processing took 4.2 s. Measured with `--probe`:

- master playlist on `stream.mux.com` lists 1280×720 (`avc1.640020`), 854×480 and 480×270;
- each rendition playlist is on `manifest-oci-us-ashburn-1-vop1.edgemv.mux.com` with signed,
  expiring query values; segments are fMP4 (`.m4s` with an init map) on
  `chunk-oci-us-ashburn-1-vop1.edgemv.mux.com`;
- H.264 High, 1280×720, yuv420p, 24 fps, about 2.58 Mbit/s, 20.08 s;
- keyframes at 0.1, 5.02, 10.02, 15.02 and 20.02 s: four 5 s segments and one of 0.083 s.

Reads: 0/6 in every mode. Every read, and both mismatched-sidecar checks, stopped with
`MediaError: Cross-origin playlist resources are not supported` before any segment was
fetched, because the reader only accepted the manifest's own origin.

Change after run 1: a `Rendition` can name the provider's own CDN hosts (`hosts`), and
`MuxProvider` names `.mux.com`. Only HTTPS on the default port is accepted for those hosts;
every other origin and every redirect is still rejected.

**Run 2, 2026-12-21 19:25 UTC**, same PC and settings, commit `e7512f4`, a fresh upload
(each run uses a new AES-256-GCM key). Snapshot 11,480,831 bytes; upload plus processing
6.0 s. Probe: H.264 High, 1280×720, yuv420p, 24 fps, about 2.60 Mbit/s, keyframes every
4.92–5.0 s, fMP4 segments on `chunk-*.edgemv.mux.com`, the same as run 1.

| Mode | Exact | Bytes per cold read | Requests | Time |
| --- | --- | --- | --- | --- |
| embedded | 6/6 | 3,260,378–3,276,976 | 4 | 3.33–5.41 s |
| external (local sidecar) | 6/6 | 1,633,994–1,650,634 | 4 | 1.75–2.00 s |
| hybrid (local sidecar) | 6/6 | 1,633,994–1,650,619 | 4 | 1.78–2.11 s |

Every record survived Mux's transcode and was read back exactly from the live stream,
fetching about 14–29% of the snapshot's size per cold read. Requests: the master playlist
on `stream.mux.com`, then the fMP4 init segment and one data segment (two for `embedded`,
which reads the index window first) from Mux's CDN; `external`/`hybrid` also read the local
sidecar. Times include transfer over the user's home connection.

Mismatched sidecar: `external` failed with `IntegrityError: Record identity mismatch`
(1,629,721 bytes, 4 requests); `hybrid` fell back to the embedded index and returned the
exact record (3,277,288 bytes, 5 requests, 4.09 s).

## Live page

`showcase/public/mux.html` plays a video from Mux and reads its records in the visitor's browser
while it plays. hls.js (vendored, Apache-2.0) fetches the 1280×720 rendition, and the [browser library](../js/README.md)
rebuilds the index and the records from the frames alone: there is no sidecar, and a record is shown only when its
SHA-256 matches the index in the video. If Mux cannot be reached, the page says so and shows no
data.

`python showcase/build_mux.py OUT_DIR` builds the 20 s video (eight `Planet` records, not
encrypted, so any visitor can read them). Add `--upload` with the Mux credentials set to upload it;
the public playback ID is written to `showcase/public/media/mux.json` only after all eight records
have been read back from the Mux stream.

The current video was uploaded through the Mux dashboard on 2026-12-23 (quality "Plus"). Read the
same day from the live stream, 720p rendition: 8 of 8 records exact in Chromium during one
playback (1.2 MB downloaded, no byte repaired), and 8 of 8 with the Python reader in `embedded`
mode (561,671–603,783 bytes per cold read). Safari and Firefox have not been tested.

## Recipe page

`showcase/public/moments.html` plays `media/recipe.mp4` from its own site and shows each record when
playback reaches its [moment](moments.md). `python showcase/build_moments.py OUT_DIR` draws and
encodes that video (44 s, eight `Step` records, not encrypted) and checks that all of them read back.

Measured on 2026-12-23 in headless Chromium: 8 of 8 records read during one playback, each card shown
0.22 to 0.27 s after its moment. Jumping back and ahead showed the right card. Safari and Firefox
have not been tested.
