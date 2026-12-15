# Plan to complete streaming-db

Status as of 2026-12-14, `main` at `705ef62`. This plan covers the remaining work to reach the
project goal: **an ORM over data hidden in video pixels, read by streaming the video from a
video platform, with YouTube as the showcase.** The landing page is tracked separately and is
not part of these phases.

## 1. Where the project is

What exists and works on `main` (CI green on Python 3.10 and 3.12):

| Area | State | Where |
| --- | --- | --- |
| Pixel channel | `dct-v1`: 8×8 luma DCT modulation, 6 spatial copies, RS(255,223), CRC32, SHA-256 per record. Fixed 1280×720, integer CFR 1–60 fps, ≤600 s, one 255-byte codeword per second (167 value bytes per occupied second). | `streaming_db/codec.py`, `packet.py` |
| Writer | `encode()` makes an HLS VOD (1 s MPEG-TS segments) plus optional `index.json`. | `store.py`, `media.py` |
| Index | v2 multi-level paged index, three modes: external, embedded, hybrid. Bounded lookups. | `index.py`, `docs/index-v2.md` |
| Transports | Constrained HLS reader (1 s segments only) and bounded MP4 over HTTP Range (H.264 `avc1` only, no open GOP). | `media.py`, `mp4.py`, `docs/mp4-range.md` |
| Datasets | Immutable versioned catalog, single local writer, CRUD by full re-encode, rollback, pinned reads, read-only over HTTP. | `dataset.py`, `docs/datasets.md` |
| ORM | Typed dataclass models (`str`, `bytes`, `int`, `bool`), primary key, schema version, CRUD over datasets. **Open in PR #14, CI green, not merged.** | branch `model-api` |
| Evidence | Robustness matrix on a 4-clip corpus: survives H.264 CRF 18–28, 3× re-encode, 30 fps CFR, closed-GOP HEVC. **Fails** on rescale and crop. VP9/AV1 decode offline only. VideoSeal neural codec evaluated and rejected. Blind viewing package exists, no participants yet. | `docs/robustness-results.md`, `docs/neural-codec.md`, `docs/visual-assessment.md` |
| CLI | `encode`, `get`, `verify` for raw key/value only. | `__main__.py` |

Open GitHub items: issue #7 (streaming-provider integration, YouTube first), issue #8 (typed
ORM, implemented by PR #14), PR #14.

## 2. Gaps to the goal

1. **No platform has been tried.** Nothing has been uploaded anywhere, and nothing is known
   about whether the data survives a real platform's transcode.
2. **YouTube gives no supported route to stream bytes.** The YouTube Data API supports upload
   and metadata, not access to the encoded media. YouTube's Terms of Service forbid accessing
   content except through the player or where YouTube expressly allows a download, and the
   API Developer Policies forbid downloading or caching audiovisual content. Reading via
   undocumented player endpoints (what `yt-dlp` does) is out of bounds for this project. The
   one sanctioned byte route is the owner downloading their own upload from YouTube Studio,
   which returns a YouTube transcode as MP4. That is enough to **prove the data survives
   YouTube's processing**, but not to read it by streaming from YouTube. Phase 1 must confirm
   this and pick the showcase route. Sources:
   [Developer Policies](https://developers.google.com/youtube/terms/developer-policies),
   [Terms of Service](https://www.youtube.com/static?template=terms),
   [Download your own uploads](https://support.google.com/youtube/answer/56100).
3. **Transports only accept our own layout.** The HLS reader requires exactly one-second
   MPEG-TS segments; the MP4 reader requires H.264 and rejects open-GOP frames. Platforms
   deliver HLS/DASH with fMP4 (CMAF) segments of 2–6 s, keyframes not aligned to our seconds,
   and often VP9 or AV1.
4. **Channel robustness to platform transcodes is unknown.** Platform 720p renditions use low
   bitrates and their own GOPs. Rescale and crop already break `dct-v1`. If a platform's 720p
   rendition is not pixel-aligned, a more robust codec profile is needed.
5. **ORM is unmerged and narrow.** One model per dataset, four field types, no CLI, no remote
   example from a streamed source.
6. **Docs say the opposite of the goal.** The README states "not an ORM" and "no YouTube
   integration". No end-to-end example or release exists.

## 3. Phases

Each phase is sized for one thread and one PR (Phase 5 may be skipped). Phases list goal,
scope, files, done criteria and dependencies.

### Phase 0: Land the typed model API (PR #14)

- **Goal:** get the existing ORM work onto `main` so later ORM work builds on it.
- **Scope:** review PR #14, address any review findings, rebase if needed, merge after the
  user approves. Close issue #8 if its acceptance criteria are met, or list what is missing.
- **Files:** `streaming_db/model.py`, `schema.py`, `model_errors.py`, `dataset.py`,
  `docs/models.md`, `tests/test_model*.py`, `tests/test_schema.py`.
- **Done:** PR #14 merged, CI green on `main`, issue #8 closed or updated.
- **Depends on:** nothing. **Needs the user** to approve the merge.

### Phase 1: Platform feasibility and showcase decision (research only)

- **Goal:** a dated, sourced go/no-go for YouTube and a chosen streaming route for the
  showcase, before any network code is written (issue #7's first acceptance criterion).
- **Scope:**
  - YouTube: confirm current Terms, API Developer Policies, Data API capabilities, and the
    Studio download format (container, codec, resolution, frame rate) for a 720p upload.
    State plainly that streaming reads from YouTube are not permitted, if that holds.
  - Compare at least three platforms that serve the owner's uploads as documented HLS or
    DASH over HTTPS (candidates: Cloudflare Stream, Mux, Bunny Stream, Vimeo, AWS
    MediaConvert + S3/CloudFront). For each: allowed access, manifest type, segment
    container/codec, rendition ladder (is 1280×720 kept unscaled?), signed-URL expiry, free
    tier, terms on programmatic access.
  - Recommend: (a) YouTube as the "survives YouTube" proof via Studio download, and (b) one
    platform for the live streaming read.
- **Files:** `docs/providers.md` (new). No code.
- **Done:** doc merged with links, date checked, required permissions, and a clear decision
  the user signs off on.
- **Depends on:** nothing. Runs in parallel with 0, 2, 3, 6.

### Phase 2: General windowed reads for platform renditions

- **Goal:** read one one-second window from the kind of streams platforms actually serve,
  still without downloading the whole video.
- **Scope:**
  - HLS: accept media playlists with any segment durations; map window *w* to the segments
    covering [w, w+1) via the `EXTINF` timeline; support fMP4/CMAF segments with
    `#EXT-X-MAP`; select a 1280×720 rendition from a master playlist explicitly (never
    pick a scaled one silently).
  - DASH: minimal static MPD (SegmentTemplate/SegmentBase with `sidx`) for one video
    representation.
  - Decode from the nearest preceding keyframe; trim to the window by PTS; tolerate open GOP
    by decoding from the prior keyframe instead of rejecting.
  - Decode H.264, HEVC, VP9 and AV1 where local FFmpeg supports them.
  - Keep all existing bounds: same-origin, byte/request/decode limits, no FFmpeg network
    access, explicit failure instead of full download, `ReadStats` accuracy.
  - Keep the current one-second HLS reader working unchanged.
- **Files:** `streaming_db/media.py` (or new `hls.py`), new `dash.py`, `mp4.py` (codec and
  open-GOP), `store.py` (source selection), tests with locally generated fixtures
  (FFmpeg `-f hls -hls_segment_type fmp4 -hls_time 4`, `-f dash`, VP9/AV1).
- **Done:** HTTP tests read the last record from 4 s fMP4 HLS, DASH, misaligned GOPs and
  VP9/AV1 renditions, fetching only the needed segments; unrelated segments are blocked in
  tests; all existing tests pass. `docs/transports.md` documents the supported subset.
- **Depends on:** nothing. Largest engineering phase; start early.

### Phase 3: Provider adapter contract with mocks

- **Goal:** a narrow, provider-neutral adapter that turns an authorized asset ID into a
  transport URL, so record/index/ORM code never knows about providers.
- **Scope:** `Provider` protocol (`upload(path) -> asset`, `resolve(asset) -> Rendition`
  with manifest URL, expiry, rendition identity); a local mock provider that serves a
  snapshot over HTTP with signed, expiring URLs and swappable renditions; error types for
  auth failure, expired URL, changed rendition, unsupported media, no seek. Credentials come
  only from environment variables, never logged.
- **Files:** `streaming_db/providers/__init__.py`, `providers/base.py`,
  `providers/mock.py`, `tests/test_providers.py`, `VideoStore`/`Dataset.open` accept a
  resolved rendition.
- **Done:** mock-backed tests cover every error case with bounded failures; a model `get`
  works through the mock provider.
- **Depends on:** nothing for the contract. Real adapters come in Phase 7.

### Phase 4: YouTube transcode survival experiment

- **Goal:** measured evidence of whether data survives YouTube's processing.
- **Scope:**
  - Build a test kit: a script that makes marked 720p test videos from the licensed corpus
    (several payload sizes and frame rates) and a matching expected-values file.
  - **User step:** upload them as unlisted to the user's own channel, wait for processing,
    download each from YouTube Studio. No API upload without explicit approval; no
    third-party downloaders.
  - Script that runs offline decode on the downloaded files and reports per-window packet
    recovery, raw bit errors, codec/resolution/fps/GOP of YouTube's output, and whether the
    index and every record read back exactly (via the MP4 reader once Phase 2 handles the
    codec).
- **Files:** `scripts/provider_survival.py` (reuse `benchmark_metrics.packet_diagnostic`),
  `docs/youtube-results.md`.
- **Done:** results doc with measured numbers and a go/no-go for `dct-v1` on YouTube.
- **Depends on:** Phase 1 (confirms the Studio route). Offline decode of non-H.264 output
  benefits from Phase 2 but can use the offline diagnostic path first. **Needs the user**
  to upload and download.

### Phase 5: Robust codec profile (conditional)

- **Goal:** only if Phase 4 or Phase 7 shows `dct-v1` fails on platform renditions: a
  `dct-v2` profile that survives them.
- **Scope:** options in order of cost: lower rate with more spatial copies and stronger RS;
  larger blocks or lower-frequency coefficients; per-window sync/pilot pattern to re-align
  after mild scale/crop; resolution-independent embedding (embed at a reference grid and
  resample). Profile ID in the packet/index so v1 snapshots still read. Re-run the corpus
  robustness matrix and the platform test.
- **Files:** `codec.py`, `packet.py`, `index.py` (profile field), `store.py`,
  `scripts/benchmark.py`, `docs/robustness-results.md`.
- **Done:** v2 recovers exactly on the platform renditions that failed, v1 snapshots still
  read, updated matrix published.
- **Depends on:** Phase 4 results (or Phase 7). Skip if not needed.

### Phase 6: Complete the ORM

- **Goal:** a usable small ORM, not just a single-model wrapper.
- **Scope:**
  - Several model types in one dataset with key namespacing (`<model>:<pk>`), still
    rejecting cross-model collisions.
  - More field types: `float`, `Optional[...]`, `datetime`, `list[str|int|bytes]`, nested
    dataclasses; still exact-type and binary-safe.
  - Batch writes (`session`/`bulk` publishing one dataset version), since every write is a
    full re-encode.
  - Read-only open from a URL or a resolved provider rendition (`ModelStore.open(url)`).
  - CLI: `streaming-db model get/put/list` driven by a schema module path.
  - Keep unsupported queries explicit (`UnsupportedQuery`), keep the key/value API intact.
- **Files:** `model.py`, `schema.py`, `__main__.py`, `docs/models.md`, tests.
- **Done:** examples in `docs/models.md` run as tests; real-video tests cover two models in
  one dataset, batch write, pinned historical read, all three index modes; HTTP tests show a
  cold `get` fetches only bounded segments.
- **Depends on:** Phase 0 merged. Parallel with 1–4.

### Phase 7: End-to-end streaming showcase

- **Goal:** the headline demo: encode a dataset, upload it to a real platform, and run
  `model.get(pk)` against the platform's stream with measured bytes and requests.
- **Scope:** real adapter for the platform chosen in Phase 1 (upload with the user's
  credentials from secrets; resolve manifest); an example app in `examples/` (e.g. a small
  catalog of records); measure cold reads per index mode the platform permits; test sidecar
  mismatch and embedded-only access. Plus the YouTube proof from Phase 4 shown side by side.
- **Files:** `streaming_db/providers/<platform>.py`, `examples/showcase/`,
  `docs/showcase.md`, opt-in integration test skipped without credentials.
- **Done:** a recorded run with exact record recovery from the platform stream, no full
  download, byte counts reported; failures and unavailable modes documented honestly.
- **Depends on:** Phases 1, 2, 3 and 6 (5 if Phase 4 fails). **Needs the user** for an
  account, credentials and upload approval.

### Phase 8: Docs, packaging and release

- **Goal:** the repo describes and ships what it now is.
- **Scope:** rewrite README (ORM + streaming story, honest limits, links to results), a
  quick-start that runs in minutes, `CHANGELOG.md`, version bump to 0.2.0, packaging check
  (`python -m build`, optional PyPI publish only with user approval), CI job that runs the
  examples, close issue #7 with the evidence.
- **Files:** `README.md`, `pyproject.toml`, `CHANGELOG.md`, `.github/workflows/`,
  `docs/`.
- **Done:** fresh clone to a successful example in the documented steps; release tag
  created after user approval.
- **Depends on:** all other phases. Last.

### Not a thread: blinded viewing study

`docs/visual-assessment.md` and `scripts/blind_package.py` are ready, but the study needs
real participants. Only the user can run it. It is a quality gate for "imperceptible"
claims, not a blocker for the ORM or the streaming demo.

## 4. Order and parallelism

```text
Start now, in parallel:  Phase 0 ─┬─> Phase 6 ───────────────┐
                         Phase 1 ─┼─> Phase 4 ─> (Phase 5?) ─┤
                         Phase 2 ─┤                          ├─> Phase 7 ─> Phase 8
                         Phase 3 ─┘──────────────────────────┘
```

- **Parallel now:** 0, 1, 2, 3. Phase 6 starts as soon as 0 merges (it can also start on
  the `model-api` branch).
- **Sequential:** 4 after 1 (and after the user's upload). 5 only after 4 shows failures.
  7 after 1, 2, 3, 6 (and 5 if needed). 8 last.
- **Shared-file risk:** Phases 2 and 3 both touch `store.py` source selection; Phase 3
  should only add a narrow entry point and leave transport internals to Phase 2. Phases 5
  and 2 both touch decode paths; 5 starts after 2 merges.

## 5. User actions needed

- Approve merging PR #14 (Phase 0).
- Sign off on the platform decision (Phase 1).
- Upload test videos to YouTube as unlisted and download them from Studio (Phase 4).
- Create an account on the chosen streaming platform and add its API credentials as
  environment secrets (Phase 7).
- Approve any upload, release tag or PyPI publish.
