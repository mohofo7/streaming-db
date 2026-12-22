# Product

<!-- impeccable:product-schema 1 -->

<!-- Inferred from the repository and the request of 2026-12-16 ("deploy a page to vercel, as a showcase, the original video, video with the data, and how we read the data ... modern and bold"). Facts marked (inferred) were not confirmed by the owner. -->

## Platform

web

## Users

(inferred) Developers and technically curious visitors who hear "a database hidden inside a video" and want to see it work before they believe it. They arrive from a link, watch for a minute, and leave knowing whether the trick is real.

## Product Purpose

streaming-db stores immutable key/value records inside ordinary video pixels (DCT coefficient modulation, Reed–Solomon error correction, SHA-256 per record) and reads single records back from a seekable stream (HLS or HTTP MP4) without downloading the whole file. A typed ORM sits on top (docs/models.md). The showcase succeeds when a visitor sees the cover video, the same video carrying data, and watches a record come back out.

## Positioning

The data is in the picture itself: no subtitles, metadata, QR frames or side channel. It survives a platform's re-encode (measured on a self-hosted PeerTube in CI).

## Capabilities and Constraints

- Proof of concept, not a production database. Imperceptibility is a goal, not a guarantee: luma SSIM drops measurably.
- v1 profile: 1280×720, integer fps, one packet (255-byte RS codeword) per second of video.
- The YouTube survival test is not done yet; never imply it is. Mux has one real run (2026-12-21, synthetic cover, 24 fps): 18/18 reads exact (docs/showcase.md).

## Evidence on Hand

- Measured read stats, PSNR/SSIM and sizes produced by `showcase/build_assets.py`.
- PeerTube CI e2e (PR #23): 54/54 reads exact after re-encode.
- No testimonials, users or customers exist. Never invent numbers.

## Product Principles

1. Show, then claim. Every number on a page is measured and reproducible from the repo.
2. Honest about costs: quality loss and size overhead are shown next to the trick.
3. The mechanism is the hero.
