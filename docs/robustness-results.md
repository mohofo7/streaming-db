# Robustness results and support matrix (issue #3)

Measured on a four-clip licensed corpus ([corpus](corpus.md)) with the benchmark in
[benchmark-report.md](benchmark-report.md), commit `1f72f23`, FFmpeg 4.4.2, Python 3.12.
Each clip is 12 s, 1280×720, 24 fps; every case carries the same 716-byte, three-record
hybrid snapshot in 10 occupied one-second windows (nominal 167 value bytes per window,
measured payload ≈ 477 bit/s, sidecar 580 bytes). HLS reads go over a real loopback HTTP
server; byte counts are server response bodies and matched the client's `ReadStats` in every
read. No read touched an unoccupied slot.

## Support / limitations matrix

| Transformation | Exact recovery | Native HLS read (external / embedded / hybrid) | Classification |
|---|---|---|---|
| Baseline encode, H.264 CRF 18 / 23 | 4/4 clips, 10/10 packets, 0 raw bit errors | All 9 operations pass | **Supported (primary target met)** |
| H.264 CRF 28 | 4/4 clips, 0 raw bit errors | All pass | Supported (stress) |
| CRF 23 re-encoded 2× and 3× | 4/4 clips, 0 raw bit errors | All pass | Supported |
| Frame rate changed to 30 fps (CFR) | 4/4 clips | All pass | Supported |
| HEVC (libx265, closed GOP, 1 s keyframes) | 4/4 clips, 0 raw bit errors | All pass | Supported in this configuration |
| VP9, AV1 (Matroska) | 4/4 clips, 0 raw bit errors | Not measured | **Diagnostic only**: offline packet decode; no HLS transport claim |
| Half resolution (640×360) | Not attempted | Fails | **Unsupported**: outside native 1280×720 profile; no upscaling |
| Crop 16 px + rescale to 720p | 0/10 packets (≈1040–1070 of 2040 bits wrong, ≈50%) | Fails | **Fails**: DCT block grid desynchronised |
| Provider transcodes (YouTube etc.) | Not tested in this run; YouTube measured later, see [youtube-results.md](youtube-results.md) | Not tested | Untested here (issue #7) |
| Human perception | Not tested | — | **Untested**: no participant data exists |

## Per-case measurements

SSIM/PSNR compare the marked rendition with a matched no-data rendition encoded the same
way (luma, PSNR pooled from MSE). "Worst window" is the lowest one-second SSIM. They are
objective distortion measures, **not evidence of imperceptibility**.

| Clip | Case | Status | Exact packets | Max raw bit errors | SSIM whole / worst window | PSNR whole (dB) | Cold last read, external / embedded (bytes) | All marked media (bytes) |
|---|---|---|---|---|---|---|---|---|
| bbb-ordinary | baseline | passed | 10/10 | 0 | 0.965 / 0.954 | 40.6 | 631,657 / 2,981,829 | 9,705,124 |
| bbb-ordinary | crf18 | passed | 10/10 | 0 | 0.963 / 0.952 | 40.4 | 607,593 / 2,840,453 | 9,212,752 |
| bbb-ordinary | crf23 | passed | 10/10 | 0 | 0.959 / 0.947 | 39.5 | 367,705 / 1,631,049 | 5,276,596 |
| bbb-ordinary | crf28 | passed | 10/10 | 0 | 0.955 / 0.943 | 38.6 | 201,137 / 828,853 | 2,709,832 |
| bbb-ordinary | crf23x2 | passed | 10/10 | 0 | 0.957 / 0.944 | 39.1 | 342,137 / 1,515,617 | 4,873,524 |
| bbb-ordinary | crf23x3 | passed | 10/10 | 0 | 0.955 / 0.942 | 38.9 | 330,293 / 1,451,509 | 4,685,900 |
| bbb-ordinary | cfr30 | passed | 10/10 | 0 | 0.959 / 0.947 | 39.4 | 366,013 / 1,699,669 | 5,436,960 |
| bbb-ordinary | half-resolution | failed (outside native 1280x720 profile) | 0/10 | — | 0.979 / 0.972 | 41.2 | failed / failed | 1,493,848 |
| bbb-ordinary | crop-rescale | failed | 0/10 | 1050 | 0.964 / 0.953 | 40.2 | failed / failed | 5,054,756 |
| bbb-ordinary | hevc | passed | 10/10 | 0 | 0.964 / 0.955 | 40.2 | 339,317 / 1,455,833 | 4,611,452 |
| bbb-ordinary | vp9 | offline only | 10/10 | 0 | 0.959 / 0.948 | 39.3 | — / — | 5,905,131 |
| bbb-ordinary | av1 | offline only | 10/10 | 0 | 0.965 / 0.952 | 40.6 | — / — | 3,054,425 |
| bbb-high-motion | baseline | passed | 10/10 | 0 | 0.961 / 0.938 | 41.6 | 855,753 / 2,405,045 | 6,708,028 |
| bbb-high-motion | crf18 | passed | 10/10 | 0 | 0.961 / 0.937 | 41.4 | 823,229 / 2,311,233 | 6,500,288 |
| bbb-high-motion | crf23 | passed | 10/10 | 0 | 0.958 / 0.940 | 40.7 | 493,101 / 1,409,961 | 4,073,020 |
| bbb-high-motion | crf28 | passed | 10/10 | 0 | 0.958 / 0.944 | 40.2 | 288,557 / 821,897 | 2,453,212 |
| bbb-high-motion | crf23x2 | passed | 10/10 | 0 | 0.956 / 0.940 | 40.3 | 454,561 / 1,292,085 | 3,778,424 |
| bbb-high-motion | crf23x3 | passed | 10/10 | 0 | 0.955 / 0.940 | 40.0 | 437,829 / 1,241,325 | 3,640,432 |
| bbb-high-motion | cfr30 | passed | 10/10 | 0 | 0.958 / 0.940 | 40.6 | 501,561 / 1,427,633 | 4,075,088 |
| bbb-high-motion | half-resolution | failed (outside native 1280x720 profile) | 0/10 | — | 0.981 / 0.975 | 41.8 | failed / failed | 1,481,440 |
| bbb-high-motion | crop-rescale | failed | 0/10 | 1066 | 0.965 / 0.953 | 41.4 | failed / failed | 4,361,976 |
| bbb-high-motion | hevc | passed | 10/10 | 0 | 0.963 / 0.949 | 41.3 | 455,125 / 1,226,661 | 3,462,960 |
| bbb-high-motion | vp9 | offline only | 10/10 | 0 | 0.962 / 0.945 | 41.1 | — / — | 4,554,513 |
| bbb-high-motion | av1 | offline only | 10/10 | 0 | 0.959 / 0.946 | 41.0 | — / — | 2,698,191 |
| tos-live-action | baseline | passed | 10/10 | 0 | 0.961 / 0.947 | 41.0 | 971,185 / 3,210,061 | 9,475,952 |
| tos-live-action | crf18 | passed | 10/10 | 0 | 0.960 / 0.946 | 40.7 | 919,485 / 3,051,201 | 9,079,836 |
| tos-live-action | crf23 | passed | 10/10 | 0 | 0.957 / 0.945 | 40.0 | 493,289 / 1,621,085 | 4,872,396 |
| tos-live-action | crf28 | passed | 10/10 | 0 | 0.959 / 0.948 | 39.5 | 237,233 / 771,889 | 2,388,164 |
| tos-live-action | crf23x2 | passed | 10/10 | 0 | 0.956 / 0.945 | 39.7 | 451,741 / 1,415,977 | 4,350,884 |
| tos-live-action | crf23x3 | passed | 10/10 | 0 | 0.956 / 0.944 | 39.5 | 430,121 / 1,319,909 | 4,100,092 |
| tos-live-action | cfr30 | passed | 10/10 | 0 | 0.958 / 0.946 | 40.1 | 495,357 / 1,594,577 | 4,842,880 |
| tos-live-action | half-resolution | failed (outside native 1280x720 profile) | 0/10 | — | 0.981 / 0.977 | 41.6 | failed / failed | 1,273,700 |
| tos-live-action | crop-rescale | failed | 0/10 | 1039 | 0.966 / 0.956 | 40.9 | failed / failed | 4,547,532 |
| tos-live-action | hevc | passed | 10/10 | 0 | 0.964 / 0.955 | 40.9 | 483,325 / 1,375,181 | 4,082,984 |
| tos-live-action | vp9 | offline only | 10/10 | 0 | 0.961 / 0.953 | 40.2 | — / — | 5,454,407 |
| tos-live-action | av1 | offline only | 10/10 | 0 | 0.966 / 0.946 | 41.4 | — / — | 2,636,140 |
| synthetic-static-gray | baseline | passed | 10/10 | 0 | 0.939 / 0.926 | 42.1 | 41,337 / 159,573 | 411,344 |
| synthetic-static-gray | crf18 | passed | 10/10 | 0 | 0.939 / 0.926 | 42.1 | 41,337 / 159,573 | 411,344 |
| synthetic-static-gray | crf23 | passed | 10/10 | 0 | 0.939 / 0.926 | 42.1 | 37,577 / 144,533 | 373,368 |
| synthetic-static-gray | crf28 | passed | 10/10 | 0 | 0.948 / 0.936 | 42.9 | 32,501 / 120,469 | 318,848 |
| synthetic-static-gray | crf23x2 | passed | 10/10 | 0 | 0.939 / 0.926 | 42.1 | 37,577 / 144,533 | 373,368 |
| synthetic-static-gray | crf23x3 | passed | 10/10 | 0 | 0.939 / 0.926 | 42.1 | 37,577 / 144,533 | 373,368 |
| synthetic-static-gray | cfr30 | passed | 10/10 | 0 | 0.939 / 0.926 | 42.1 | 38,893 / 149,797 | 388,784 |
| synthetic-static-gray | half-resolution | failed (outside native 1280x720 profile) | 0/10 | — | 0.975 / 0.960 | 46.3 | failed / failed | 125,208 |
| synthetic-static-gray | crop-rescale | failed | 0/10 | 1044 | 0.944 / 0.932 | 42.5 | failed / failed | 1,657,784 |
| synthetic-static-gray | hevc | passed | 10/10 | 0 | 0.948 / 0.935 | 42.9 | 42,841 / 170,289 | 435,220 |
| synthetic-static-gray | vp9 | offline only | 10/10 | 0 | 0.949 / 0.937 | 42.9 | — / — | 553,164 |
| synthetic-static-gray | av1 | offline only | 10/10 | 0 | 0.939 / 0.926 | 42.1 | — / — | 1,748,034 |

Observations:
- Natural covers stay around SSIM 0.955–0.965 and PSNR 38.6–41.6 dB; the worst occupied
  window is 0.937–0.956. The flat synthetic gray cover is worst (SSIM ≈0.926 worst window): the
  watermark is most exposed on low-texture content, and its relative media overhead is huge
  because the clean file is almost empty.
- A cold read of the last record fetches one data segment externally, or bootstrap + root +
  leaf + data embedded: ≈2.8–4.7× more bytes than external, and a small fraction of all media.
- Marked media is ≈18–58% larger than matched clean media on natural covers.

## Recommendation

**Go**, narrowly, for continued research on this profile: 1280×720, integer CFR, one-second
closed-GOP segments, HLS VOD, H.264 (CRF ≤ 28, up to three re-encodes) or HEVC with the same
GOP structure. Exact recovery and bounded random reads held on every natural and synthetic
cover in that profile.

**No-go** for any claim beyond it: rescaling, cropping, other segment layouts, VP9/AV1 delivery
and provider (YouTube) transcodes are unsupported or untested, and visual imperceptibility is
unproven. Next steps are a blinded viewing study with real participants
([visual-assessment.md](visual-assessment.md)), geometry-robust embedding (issue #4), and
provider tests (issue #7).
