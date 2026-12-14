# Platform feasibility and showcase decision (Phase 1)

Research checked on **2026-12-14**. Every claim below links to the page it came from. Terms and
prices change: re-check the linked pages before Phase 4 and Phase 7 start. This document is
research only; no code depends on it yet.

## Decision

1. **YouTube is a survival proof, not a streaming source.** The project uploads marked test
   videos to the user's own channel and downloads them from YouTube Studio, then decodes them
   offline (Phase 4). Reading bytes by streaming from YouTube is not permitted (see below).
2. **Mux is the platform for the live streaming read (Phase 7).** It serves the owner's uploads
   as documented HLS, has a free plan large enough for the showcase, keeps a sub-1080p source
   as the top rendition, and lets a reader cap the manifest at 720p by URL parameter.
3. **Cloudflare Stream is the fallback** if Mux's renditions turn out to break `dct-v1` or the
   segment format is unworkable. It also documents a DASH manifest, which exercises the
   Phase 2 DASH reader against a real service.

This needs the user's sign-off before Phase 7 builds a real adapter.

## YouTube: go for survival, no-go for streaming reads

| Question | Finding | Source |
| --- | --- | --- |
| Can an API client fetch the encoded media? | No. Clients must not "download, import, backup, cache, or store copies of YouTube audiovisual content" without prior written approval (III.E.1), and must not "use any technology other than YouTube API Services to access or retrieve API Data, including to access any portion of any YouTube audiovisual content" (III.I.14). | [Developer Policies](https://developers.google.com/youtube/terms/developer-policies), last updated 2026-11-06 |
| Can we separate video from audio or read pixels from the player? | No. Clients must not "separate, isolate, or modify the audio or video components of any YouTube audiovisual content" (III.I.7) or "modify, build upon, or block any portion or functionality of a YouTube player" (III.I.6). Scraping is forbidden (III.E.6). | same |
| Terms of Service | Users may not "access, reproduce, download ... or otherwise use any part of the Service or any Content except ... as expressly authorized by the Service", and may not access it by "automated means". | [Terms of Service](https://www.youtube.com/static?template=terms), dated 2023-12-15 |
| Sanctioned byte route | The owner can download their own uploads from YouTube Studio (Content, then Menu, then Download) as "MP4 files ... in either 720p or 360p, depending on the video size". Limit: "up to five times per day" per video. Blocked for removed videos, videos with strikes, or with a preapproved audio track. | [Download your own uploads](https://support.google.com/youtube/answer/56100) |

Consequences:

- `yt-dlp`, player-endpoint fetches and screen capture of the player stay out of the project.
- No API upload either until the user approves it explicitly; Phase 4 uses manual upload and
  manual Studio download.
- The Studio download is a YouTube transcode at 720p for our 1280×720 uploads, so it is a fair
  test of whether `dct-v1` survives YouTube's processing. Container is MP4; the help page does
  not state the codec, GOP or frame rate, so Phase 4 must probe them with `ffprobe`.

## Platforms that serve your own uploads as HLS/DASH

| | Mux | Cloudflare Stream | Bunny Stream | Vimeo | AWS MediaConvert + S3/CloudFront |
| --- | --- | --- | --- | --- | --- |
| Access to own stream | Documented HLS URL `https://stream.mux.com/{PLAYBACK_ID}.m3u8` ([manifest API](https://www.mux.com/docs/api-reference/stream/streaming/get-hls-manifest.md)) | Documented `https://customer-<CODE>.cloudflarestream.com/<UID>/manifest/video.m3u8` and `.../video.mpd` ([own player](https://developers.cloudflare.com/stream/viewing-videos/using-own-player/)) | "Use the provided HLS files" with your own player ([product page](https://bunny.net/stream)); URL format not on the pages read | HLS (m3u8), DASH (mpd) and MP4 links via API `play`/`files` fields ([API links](https://help.vimeo.com/hc/en-us/articles/12427806914577-Get-video-file-and-download-links-from-the-API)) | You own the output files; full control |
| Manifest | HLS; DASH not mentioned | HLS and DASH | HLS; DASH not mentioned | HLS and DASH | HLS, DASH or CMAF, your choice |
| Segment container / codec | Not documented | Not documented | Not documented | Not documented | Your choice (e.g. 1 s CMAF H.264) |
| 720p kept unscaled? | If the source is below 1080p, the top rendition is the source resolution ([control resolution](https://www.mux.com/docs/guides/control-playback-resolution)); `max_resolution=720p` caps the manifest ([playback behavior](https://www.mux.com/docs/guides/modify-playback-behavior.md)) | Manifests "provide multiple resolutions"; ladder not documented; `clientBandwidthHint` picks one representation | "Transcoded into multiple resolutions"; ladder not documented | Progressive 720p listed ([direct links](https://help.vimeo.com/hc/en-us/articles/12426150952593-Direct-links-to-video-files)) | Yes, you set it |
| Signed URLs | `?token=<JWT>`, RS256 with a signing key; `exp` required, no maximum stated ([secure playback](https://www.mux.com/docs/guides/secure-video-playback.md)) | Token replaces the video ID; `exp` at most 24 h ahead ([securing](https://developers.cloudflare.com/stream/viewing-videos/securing-your-stream)) | CDN token auth covers HLS playlists and segments; 403 on bad token ([security](https://bunny.net/docs/stream/security.md)) | `play` links expire after 24 h; `files` links do not (the two Vimeo help pages disagree on expiry) | CloudFront signed URLs/cookies |
| Cost | Free plan: 10 on-demand assets of any duration, 100,000 delivery minutes/month up to 1080p; small "Mux" badge in Mux Player only ([free plan](https://www.mux.com/docs/changelog/video-free-plan)). Paid: basic quality input free, storage $0.003/min/month ([pricing](https://www.mux.com/pricing.md)) | No free tier stated. Storage prepaid $5 per 1,000 min/month, delivery $1 per 1,000 min, encoding free ([pricing](https://developers.cloudflare.com/stream/pricing/)) | 14-day free trial, no card. Encoding free, storage from $0.01/GB, CDN from $0.005/GB ([product page](https://bunny.net/stream)) | Direct links need a Professional, Studio or Enterprise plan | Normalized-minute pricing, e.g. $0.0075/min Basic tier first band; HD AVC counts 2× ([pricing](https://aws.amazon.com/mediaconvert/pricing)); no free tier stated |
| Terms on programmatic access | Signed URLs and API are the product | "Do not cache, proxy, or store manifests" (we fetch them fresh per read, which fits) | Direct URLs are supported | API licence is "limited, revocable"; credentials must not be in client-side code; rate limits apply ([API addendum](https://vimeo.com/legal/service-terms/api), 2026-03-09) | Your own bucket |

### Why Mux

- **Free to run the whole showcase.** Ten assets is enough for one dataset with a few versions.
  Cloudflare has no free tier; Vimeo needs a paid plan.
- **Resolution control in the URL.** `max_resolution=720p` keeps the reader off any rendition
  other than the one that matches our 1280×720 grid, and the docs say the top rendition of a
  sub-1080p source is the source resolution. This is the property `dct-v1` needs most, since
  rescale breaks it.
- **Signed playback with no fixed 24 h cap**, so a recorded showcase run is not tied to a
  short token lifetime.
- **It is a real third-party transcode**, unlike AWS MediaConvert where we pick the encoder
  settings ourselves. That makes the demo an honest test of "survives a platform".

### Why not the others (for now)

- **Cloudflare Stream:** strong second choice (HLS + DASH, documented URLs), but paid from
  the start and the 24 h token limit matters less than the cost. Use it if Mux fails.
- **Bunny Stream:** cheap, but the rendition ladder and HLS URL format are not on its public
  pages, and the free period is a 14-day trial.
- **Vimeo:** needs a paid Professional plan or higher, and its help pages disagree on link
  expiry.
- **AWS MediaConvert:** useful as a controlled baseline, but we choose the encoding, so it
  proves little about surviving a platform. Keep it out of scope unless Mux and Cloudflare
  both fail.

## Unknowns Phase 7 must measure

None of the platforms documents segment container, codec, GOP length or exact rendition
dimensions. Phase 7 (and Phase 2 fixtures) must not assume them. On the first real upload:

1. `ffprobe` the 720p rendition: codec, width × height (must be exactly 1280×720), frame rate,
   GOP length, open or closed GOP, segment container (TS or fMP4) and segment duration.
2. Decode with the offline diagnostic path and report packet recovery per window before
   building the adapter.
3. If the rendition is not 1280×720 or recovery fails, record it and trigger Phase 5 or the
   Cloudflare fallback.

## Permissions needed from the user

- **Phase 4:** upload test videos as unlisted to their own YouTube channel and download them
  from Studio. No YouTube API credentials.
- **Phase 7:** a Mux account (free plan), an API access token and a signing key, given to the
  session as environment secrets. Approval for each upload.
