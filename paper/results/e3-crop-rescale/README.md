# E3: crop, pad and rescale (dct-v1 vs dct-sync-v1)

Raw `report.json` files from `scripts/benchmark.py`, commit 64899ba3 (branch
claude/project-thread-0ys5rl, PR 30), git status empty, FFmpeg 6.1.1, synthetic cover.
Each file has a `provenance` object. Do not edit.

Cover (synthetic, FFmpeg testsrc2, 12 s, 1280x720, 24 fps):

    ffmpeg -f lavfi -i testsrc2=s=1280x720:r=24:d=12 -c:v libx264 -pix_fmt yuv420p -crf 12 cover12.mp4

Commands:

    CASES="baseline crf23 half-resolution crop-rescale crop-asymmetric crop-downscale letterbox"
    python scripts/benchmark.py --cover cover12.mp4 --output e3-dct-v1 --cases $CASES
    python scripts/benchmark.py --cover cover12.mp4 --output e3-dct-sync-v1 --codec dct-sync --cases $CASES

Summary (8 occupied windows per case; exact = packet recovered after Reed-Solomon):

| Case | dct-v1 exact | dct-v1 raw bit errors / 2040 | dct-sync-v1 exact | dct-sync-v1 raw bit errors |
|---|---|---|---|---|
| baseline (CRF 18) | 8/8 | 0 | 8/8 | 0 |
| crf23 | 8/8 | 0 | 8/8 | 0 |
| half-resolution (640x360) | 0/8 (rejected, not 720p) | - | 8/8 | 0-4 |
| crop-rescale (16 px each side, back to 720p) | 0/8 | 993-1060 | 8/8 | 0 |
| crop-asymmetric (1200x660+50+20, to 720p) | 0/8 | 984-1045 | 8/8 | 0 |
| crop-downscale (1100x620+100+60, to 854x480) | 0/8 (rejected, not 720p) | - | 8/8 | 0 |
| letterbox (pad to 1280x800, to 720p) | 0/8 | 981-1060 | 8/8 | 0 |

Cost: occupied-window PSNR 40.49 dB (dct-v1) vs 38.89 dB (dct-sync-v1), SSIM 0.934 vs 0.927
(baseline case). Locating the pilot: 3.8-7.8 s CPU time per cold window (summed over FFT threads, 4-core sandbox); a reader
pays it once per video and caches the geometry. Untouched windows: 0.1 s.
