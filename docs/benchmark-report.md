# Transformation and robustness benchmark

`scripts/benchmark.py` measures the unchanged `dct-v1` profile (1280x720, 6
repetitions, strength 32, at most 60 frames per window) against a fixed set of
transformations. It does not change packets, embedding strength, index layout or
`VideoStore`. The report contains no human-imperceptibility claim:
`human_assessment` is always `not run`.

## Commands

```bash
# Existing single-cover command (all cases)
python scripts/benchmark.py --cover cover.mp4 --output results/single

# Prepared Task 1 corpus (docs/corpus.md); every prepared_sha256 is verified
# and relative-path escapes are rejected before any output is created
python scripts/benchmark.py --corpus corpus/manifest.json --output results/corpus

# Smoke subset; unselected cases are reported as skipped
python scripts/benchmark.py --cover cover.mp4 --output results/smoke --cases baseline vp9
```

`--output` must not exist. `--timeout` (default 300) applies to every FFmpeg/
FFprobe command. Exit code 0 only when the primary target is met.

## Cases

All transforms re-encode both the clean cover and the marked baseline with the
same settings, so quality compares transformed clean against transformed marked.
Each encode renumbers input frames (`setpts=N/(fps*TB)`, `-fps_mode passthrough`)
so clean and marked outputs keep identical frame counts.

| Case | Settings (exact argv is in `logs/<case>/*.json`) | Container |
| --- | --- | --- |
| `baseline` | libx264 CRF18 preset fast, GOP = fps, no scenecut | HLS |
| `crf18`, `crf23`, `crf28` | baseline re-encoded by libx264 at that CRF | HLS |
| `crf23x2`, `crf23x3` | 2 or 3 successive CRF23 passes | HLS |
| `cfr30` | `fps=30` (or 24 when the cover is 30 fps), CRF23 | HLS |
| `half-resolution` | `scale=640:360`, CRF23; never upscaled for reading | HLS |
| `crop-rescale` | `crop=1248:688:16:16,scale=1280:720`, CRF23 | HLS |
| `hevc` | libx265 CRF23 fast, `pools=1:frame-threads=1`, fixed keyint, closed GOP (`open-gop=0`) | HLS |
| `vp9` | libvpx-vp9 CRF32 `-b:v 0`, realtime, cpu-used 8 | Matroska |
| `av1` | libaom-av1 CRF32 `-b:v 0`, cpu-used 8 | Matroska |

The primary cases are `baseline`, `crf18` and `crf23`. Optional encoders that
are not installed become `unsupported` with a reason. `unsupported` means a
missing encoder or `ffmpeg`/`ffprobe` executable, media outside the native
reader profile, a reader `UnsupportedRandomAccess` (for example an unsupported
HLS feature) or, as `transport_status`, VP9/AV1 offline-only output; any other
missing file is a benchmark `failed`.

After encoding, every HLS output (clean and marked) must have exactly one
`EXTINF:1.0` entry per slot. Otherwise the case is `failed` with reason
`benchmark HLS muxing produced non-1 s segments` (playlist durations are kept in
`hls_windows`), so a benchmark muxing defect is never reported as a reader
limitation. x265's default open GOP produced such playlists, hence `open-gop=0`.

The baseline is encoded by the benchmark's own FFmpeg command (`-an`, same
segmenting as production), not by `streaming_db.media.encode_media`. It matches
production output for the audio-free corpus, but a `--cover` with audio, or a
future change to production encoding, is not reflected in benchmark media.

## Status semantics

Case, operation, packet and quality results use distinct statuses: `passed`,
`failed`, `unsupported`, `timed_out`, `skipped` (not selected) and `running`
(interrupted). A case passes only when every packet, the quality measurement and
every read operation pass. Reads exist for HLS cases only; offline Matroska
cases have `reads: null` and `transport_status: unsupported`, so their `passed`
covers packets and quality only. Absence of a measurement is never success.
When every packet is outside the native profile, the case also carries
`case_reason: outside native 1280x720 profile`.

Per-clip `target_status` is `passed` only when all three primary cases passed;
`not_evaluated` when one of them was not run; otherwise `failed`. The corpus
`target_status` is `failed` if any clip failed (including a crashed clip), else
`not_evaluated` if any clip is not evaluated or was not reached, else `passed`;
`target_met` is true only for `passed`.

Reports are rewritten after every operation, window and case, so an interrupted
or timed-out run leaves partial measurements on disk.

## Per-clip report (`<clip>/report.json`)

- Identity/provenance: `input_sha256`, `clip_id`, `attribution`, deterministic
  benchmark-only `snapshot` (SHA-256 of cover hash, slot count and records;
  production UUID generation is unchanged), `directory`, `occupied_slots`,
  `provenance` (Python, platform, FFmpeg/FFprobe versions, git commit/status,
  script hashes, argv), `command_timeout_seconds`.
- `capacity`: payload bytes, nominal data bytes/bits per window, occupied packet
  bytes, measured payload bit rate, sidecar bytes.
- `cases.<case>`: `status`, `settings`, `passes`, `media`, `media_bytes`,
  `media_overhead_bytes`/`_ratio` (marked vs clean), `transport_status`.
- `reads.<mode>.<scenario>` for modes `external`, `embedded`, `hybrid` and
  scenarios `all_records`, `cold_last`, `missing_key`: operation status,
  latency, client stats, and independently counted HTTP response bodies
  (`server.body_bytes`, `requests`, per-response events). Failed operations keep
  their measurements. An operation that fetches a segment outside the occupied
  windows fails (`scan_error`), so no hidden full-scan dependency can pass. VP9/AV1 have `reads: null` and
  `transport_status: unsupported`: their results are offline bounded-window
  diagnostics, not HLS streaming support.
- `packets.<slot>`: raw bit/symbol errors from observed bits against the
  expected codeword (ground truth is used only for comparison), `ecc_decoded`,
  post-ECC errors and recovered identity on success (`null` when correction
  fails), and `exact`. A packet that decodes but differs from the expected one
  fails.
- `quality`: whole-clip, occupied-window and per-window SSIM, MSE and PSNR;
  `worst_ssim_window`, `worst_psnr_window`. MSE is pooled linearly and PSNR is
  derived from the pooled MSE; PSNR values are never averaged. Misaligned
  clean/marked media fail instead of being compared.
- `logs/<case>/`: each command's argv, return code, timing and stderr, plus raw
  FFmpeg SSIM/PSNR statistics files.

## Paired media (`pairs.json`)

`{"schema_version": 1, "pairs": [...]}`. Each pair has `id`, `clip_id`,
`case_id`, `clean`, `marked` (paths relative to that `pairs.json`; HLS playlist
or Matroska file), `transport` (`hls` or `offline_matroska`), `start_seconds` (an occupied window), `duration_seconds: 1`
and `attribution`. Only cases with status `passed` are exported. The corpus
run merges per-clip pairs into the top-level `pairs.json`. This is evaluator
input, not a participant-facing artifact.

Generated media and results are not committed.
