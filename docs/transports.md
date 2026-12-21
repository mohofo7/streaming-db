# Supported transports

`VideoStore(manifest)` picks a reader from the manifest URL or path:

| Manifest | Reader | Notes |
|---|---|---|
| `*.mp4` over HTTP(S) | `MP4Source` | progressive H.264 MP4 via validated byte ranges ([mp4-range.md](mp4-range.md)) |
| `*.mpd` | `DASHSource` | static DASH |
| `*.m3u8`, one-second MPEG-TS | `HLSSource` | the snapshot's own playlist; one segment per window, unchanged from v1 |
| any other `*.m3u8` | `HLSPlaylistSource` | platform HLS |

## How a window is read from a platform rendition

A record lives in one-second windows of presentation time. For window *w* the segmented readers:

1. find the segments whose manifest time range overlaps `[w, w+1)` (`EXTINF` sums for HLS;
   `SegmentTimeline`, `@duration` or `sidx` for DASH);
2. fetch the init segment once (`EXT-X-MAP`, DASH `Initialization`), then those segments;
3. probe the bytes (demux only). If the first packet is not a keyframe, step back one segment
   and try again, at most 3 times;
4. decode with timestamps kept, and keep the frames whose time falls in the window, with half a
   frame of slack for manifest rounding. If the decoder returns fewer frames than the window
   holds (an open GOP dropped leading pictures), step back one segment the same way.

Segments fetched during one lookup are kept until the next lookup (at most 16 MiB), so
neighbouring windows do not fetch the same segment twice.

## Supported subset

HLS (`HLSPlaylistSource`):

- complete VOD media playlists (`#EXT-X-ENDLIST`), any `EXTINF` durations;
- MPEG-TS or fMP4/CMAF segments, one leading `#EXT-X-MAP` (with optional `BYTERANGE`);
- `#EXT-X-BYTERANGE` single-file playlists;
- a master playlist: the 1280×720 variant is chosen explicitly (highest `BANDWIDTH` among
  1280×720). If no variant declares `RESOLUTION=1280x720`, the read fails. It never picks a
  scaled rendition.
- Rejected: live playlists, encryption (`EXT-X-KEY` other than `METHOD=NONE`),
  `EXT-X-DISCONTINUITY`, `EXT-X-GAP`, more than one `EXT-X-MAP`, nested masters. Other tags are
  ignored.

DASH (`DASHSource`):

- `type="static"`, exactly one `Period`, `BaseURL` at any level;
- one video `Representation` with `width="1280" height="720"` (highest `bandwidth` if several);
- `SegmentTemplate` with `SegmentTimeline` (including `r="-1"`) or fixed `@duration`, using
  `$RepresentationID$`, `$Number$`, `$Time$`, `$Bandwidth$` (with `%0Nd`);
- `SegmentList` with fixed `@duration`, `SegmentURL@media` and/or `@mediaRange`;
- `SegmentBase` with `@indexRange` pointing at a one-level `sidx`, as on-demand profiles use.
- Rejected: dynamic MPDs, multiple periods, DTD/entity declarations, hierarchical `sidx`.

Media:

- containers: MPEG-TS and ISO BMFF (fMP4). WebM segments are not supported yet.
- codecs: H.264, HEVC, VP9, AV1 (whatever the local FFmpeg can decode);
- 1280×720 frames, 1–60 fps. The input format is forced (`mpegts` or `mov`); FFmpeg never
  probes it and only gets the `file,pipe` protocols.

## Bounds

- Same origin as the manifest for every playlist, segment and range, except HTTPS hosts the
  provider names in `Rendition.hosts` (Mux: `.mux.com`); no redirects.
- Manifest ≤ 128 KiB, segment ≤ 8 MiB, one window's segments ≤ 16 MiB, ≤ 600 packets probed per
  window, ≤ 64 requests per lookup, 60 s decode timeout.
- Byte ranges must come back as a single HTTP 206 with a matching `Content-Range` and a stable
  `ETag`/`Last-Modified`.
- A window that cannot be decoded within the preroll budget fails with `MediaError`; the reader
  never falls back to downloading the whole rendition.

## Limits

- The manifest timeline is the authority: segment durations must be accurate to within half a
  frame. A packager that misstates them (for example the FFmpeg `segment` muxer with B-frames
  on the first segment) shifts every window.
- Records only survive if the platform's transcode keeps the `dct-v1` signal. That is measured
  in Phase 4, not here.

Tests: `tests/test_segmented.py` builds every variant locally with FFmpeg (4 s fMP4 HLS with
B-frames, open GOP, TS cut between keyframes, byte ranges, master playlist, HEVC, AV1, DASH
timeline, VP9 DASH, DASH `SegmentList`, DASH `sidx`) and reads the last record over HTTP in
hybrid and embedded modes. Each read must touch only segments overlapping the windows it read,
or up to 3 before them. A second cold read with every other file blocked must still succeed.
