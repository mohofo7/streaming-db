# Landing-page benchmark run (2026-12-14)

Numbers shown in the "Fresh run for this page" table on [the landing page](index.html).
The licensed corpus ([corpus.md](corpus.md)) could not be downloaded from the measuring
machine, so this run uses a **synthetic** cover. Treat it as a reproducibility check of the
pipeline, not as a content or perceptual evaluation; see
[robustness-results.md](robustness-results.md) for the licensed-corpus results.

Environment: Linux x86_64, Python 3.13.18, FFmpeg 6.1.1, commit `705ef62`.

```sh
ffmpeg -f lavfi -i "testsrc2=size=1280x720:rate=24:duration=12" \
  -f lavfi -i "sine=frequency=440:duration=12" \
  -c:v libx264 -crf 18 -pix_fmt yuv420p -c:a aac -shortest cover.mp4
python scripts/benchmark.py --cover cover.mp4 --output out \
  --cases baseline crf18 crf23 crf28 crf23x3 cfr30 crop-rescale
```

Snapshot: 716 payload bytes in three records (128 / 460 / 128 bytes), hybrid index,
8 of 12 windows occupied, sidecar 580 bytes, measured payload 477 bit/s, embedding CPU 3.8 s,
total run 3 min 21 s, peak RSS 310 MiB. Reads go over loopback HTTP; times include local decode
but no real network latency. Client byte counts matched server response bodies.

| Case | Status | Exact packets | Max raw bit errors | SSIM whole / worst window | PSNR whole | Cold last read external | Cold last read embedded | Marked media | Overhead |
|---|---|---|---|---|---|---|---|---|---|
| baseline | passed | 8/8 | 0 | 0.956 / 0.933 | 42.2 dB | 618,497 B, 0.34 s | 1,848,753 B, 0.93 s | 7,027,064 B | 13.1% |
| crf18 | passed | 8/8 | 0 | 0.955 / 0.933 | 41.7 dB | 603,269 B, 0.32 s | 1,821,305 B, 0.96 s | 6,918,024 B | 12.6% |
| crf23 | passed | 8/8 | 0 | 0.953 / 0.930 | 40.2 dB | 393,085 B, 0.30 s | 1,195,453 B, 0.89 s | 4,574,792 B | 12.1% |
| crf28 | passed | 8/8 | 0 | 0.955 / 0.933 | 39.0 dB | 224,261 B, 0.28 s | 678,453 B, 0.90 s | 2,595,152 B | 15.4% |
| crf23x3 | passed | 8/8 | 0 | 0.950 / 0.928 | 39.0 dB | 370,149 B, 0.28 s | 1,107,281 B, 0.83 s | 4,285,272 B | 11.4% |
| cfr30 | passed | 8/8 | 0 | 0.953 / 0.930 | 40.1 dB | 395,153 B, 0.34 s | 1,196,017 B, 0.97 s | 4,565,956 B | 11.7% |
| crop-rescale | failed | 0/8 | 1038 | 0.958 / 0.937 | 40.4 dB | failed | failed | 4,752,452 B | 33.6% |

Not run here: `crf23x2`, `half-resolution`, `hevc`, `vp9`, `av1`.

CLI quick start on the same cover (README commands, one `id:42` record): `encode` took 5.8 s
wall time; embedded `get` fetched the playlist and 3 segments (1,915,681 bytes, 1.13 s);
`verify` with the sidecar fetched 1 segment (653,394 bytes, 0.37 s).
