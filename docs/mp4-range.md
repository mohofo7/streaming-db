# Bounded reads from HTTP-hosted MP4 (issue #2)

`VideoStore` reads an `.mp4` URL through `streaming_db/mp4.py` (`MP4Source`). The window
contract is the same as for HLS: the index addresses one-second presentation windows, never
byte offsets. Byte positions always come from the sample tables of the file being read, so a
re-encoded or remuxed rendition works without re-indexing. The HLS reader is unchanged.

```sh
streaming-db get https://example.org/snapshot/video.mp4 id:42 --mode external
```

With no `--sidecar`, `index.json` is resolved next to the `.mp4`. Embedded mode needs only the
MP4.

## How a lookup reads

1. **Metadata.** The reader requests the 8-byte header of each top-level box (16 bytes for
   64-bit sizes) and skips `mdat` without reading it. It then fetches `moov` in a single exact
   range, wherever it sits (faststart or end of file). No media payload is read in this step.
2. **Window → samples.** Presentation time = (DTS + CTTS − edit `media_time`) / track
   timescale. Window *w* holds the samples presented in [*w*, *w*+1) s. The reader fetches the
   video samples in decode order, from the closest preceding sync sample (`stss`) to the last
   sample of the window.
3. **Ranges.** Consecutive samples share one request when the gap between them is at most
   256 KiB. Interleaved audio from the same time span is bridged; video from other windows is
   not.
4. **Local decode.** Samples are converted to Annex B with the `avcC` SPS/PPS and decoded by
   FFmpeg from a local temporary file, without network access. Only the sampled frames of the
   window are kept, at most 8 as in HLS. If the decoder outputs a different number of frames
   than samples were fed in (e.g. open-GOP leading frames), the window is rejected.

## HTTP rules (no fallback to a full download)

Every media request must return `206` with a single `Content-Range: bytes a-b/total` that
exactly matches the requested range. `Content-Length` and the body length must also match, and
the total size must be the same on every response. The first response must carry an `ETag` or
`Last-Modified`. Every later response must repeat the same values; a strong ETag is also sent
as `If-Match`. Each of these is rejected explicitly: a `200` (Range ignored), multipart
responses, malformed or shifted ranges, truncated bodies, a changed resource, missing
validators, redirects, and cross-origin resources.

| Limit | Value |
| --- | --- |
| `moov` size | 4 MiB |
| Bytes per window (samples + bridged gaps) | 16 MiB |
| Decoded samples per window (keyframe lead-in included) | 600 |
| Gap bridged inside one request | 256 KiB |
| Top-level boxes walked | 32 |
| Requests per lookup (shared with HLS) | 64 |
| HTTP timeout / decode timeout | 10 s / 60 s |

## Supported MP4 subset

- Non-fragmented ISO BMFF (`moof`/`mvex` rejected), with `moov` at the start or the end.
- Exactly one video track: `avc1` H.264 with `avcC`, 1280×720. `avc3`, HEVC, encrypted and
  other sample entries are rejected. Other tracks, such as audio, are ignored.
- `stts`, `stsz`, `stsc` and `stco`/`co64` are required; `ctts` (v0/v1) and `stss` are
  optional. `stz2` is rejected.
- No edit list, or exactly one edit with `media_time ≥ 0` and rate 1. FFmpeg writes such an edit
  whenever B-frames are present.
- Remote HTTP(S) only; a local `.mp4` path is rejected. The video must still carry the `dct-v1`
  pixels of the snapshot, with the same dimensions and timeline.

## Measured lookup cost (not a guarantee)

Setup: corpus clips `bbb-ordinary` and `tos-live-action`, 12 s at 24 fps
([corpus.md](corpus.md)). Each clip carries a hybrid snapshot with three records. The cold lookup
reads the last record, `z` (two data windows, 10–11), over loopback HTTP with an ETag-checking
Range server. Renditions:

- **HLS:** the original one-second segments.
- **MP4 (end) / MP4 (faststart):** `-c copy` remuxes of those segments (one keyframe per second).
- **MP4 re-encode:** libx264 preset medium, CRF 23, default GOP, plus 128 kb/s AAC. In
  `bbb-ordinary` its only keyframes are samples 0 and 185, so window 10 needs about 3 s of
  lead-in.

Bytes are response-body bytes and match the server's count exactly. Requests include metadata
(HLS: playlist; MP4: 4 box headers + `moov`). The two remuxes gave identical results.

| Clip | Rendition | Mode | Bytes read / media size | Requests | Frames decoded |
| --- | --- | --- | --- | --- | --- |
| bbb-ordinary | HLS | external | 1,622,775 / 9,813,412 (16.5%) | 4 | 48 |
| bbb-ordinary | HLS | embedded | 3,971,461 / 9,813,412 (40.5%) | 6 | 120 |
| bbb-ordinary | MP4 remux | external | 1,586,067 / 9,569,651 (16.6%) | 8 | 48 |
| bbb-ordinary | MP4 remux | embedded | 3,875,139 / 9,569,651 (40.5%) | 10 | 120 |
| bbb-ordinary | MP4 re-encode | external | 2,890,832 / 4,117,812 (70.2%) | 8 | 182 |
| bbb-ordinary | MP4 re-encode | embedded | 6,148,058 / 4,117,812 (149.3%) | 10 | 399 |
| tos-live-action | HLS | external | 2,060,251 / 9,283,816 (22.2%) | 4 | 48 |
| tos-live-action | HLS | embedded | 4,294,257 / 9,283,816 (46.3%) | 6 | 120 |
| tos-live-action | MP4 remux | external | 2,014,174 / 9,051,314 (22.3%) | 8 | 48 |
| tos-live-action | MP4 remux | embedded | 4,189,779 / 9,051,314 (46.3%) | 10 | 120 |
| tos-live-action | MP4 re-encode | external | 3,391,396 / 3,920,702 (86.5%) | 8 | 206 |
| tos-live-action | MP4 re-encode | embedded | 6,748,012 / 3,920,702 (172.1%) | 10 | 427 |

Hybrid results equal external in every row. All lookups recovered the exact bytes.
Bytes and requests are measured on a single run; lookup time (about 0.5–2 s) is not a benchmark.

**Reading the numbers.** When keyframes are aligned with one-second windows, an MP4 lookup costs
about the same as HLS. In a long-GOP rendition, each window costs about one GOP of video. That
cost depends on keyframe spacing, not on video length, and is capped by the limits above. In a
12-second clip one GOP is a large share of the file. Each window also re-fetches its own lead-in:
the embedded lookup decodes windows 0, 2 and 4 from the same keyframe, so it read more bytes
than the whole file. Caching lead-in bytes within a lookup, or encoding with one keyframe per
second, would avoid this. Neither is implemented. Measurement script: lead-authored, not
committed; outputs not committed.

## Not supported or not tested

Fragmented MP4/CMAF, DASH, HEVC/AV1 in MP4, multiple edits, open-GOP layouts that drop leading
frames, servers without validators, and any streaming provider. Transforms other than the ones
above (H.264 remux and re-encode at 720p) were not tested over MP4.
