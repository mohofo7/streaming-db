# End-to-end showcase (Phase 7)

A small product catalog (`Product(sku, name, price_cents, in_stock)`, 6 records) is encoded
into one 20 s 1280×720 hybrid snapshot, uploaded to a video platform, and every product is
read back cold through the platform's stream with the typed ORM (`ModelStore.get(sku)`).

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

### Mux

Not run yet. It needs a Mux account (free plan), an API token with Video read/write, network
access to Mux, and approval to upload. Things only the real run can answer:

- whether Mux's 720p rendition is exactly 1280×720 and keeps the `dct-v1` signal;
- the segment container, codec and keyframe spacing (`--probe`);
- whether Mux serves rendition playlists and segments from the same host as
  `stream.mux.com` without redirects. The bounded reader rejects cross-origin resources and
  redirects; if Mux needs either, the reader must allow the provider's hosts explicitly.

Failures will be recorded here as measured, not worked around.
