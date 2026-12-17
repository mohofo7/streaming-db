# Detectability trade-off study (experimental)

How visible is the hidden data to standard steganalysis, and what does each step of lower
detectability cost in robustness and capacity? This is a measurement study for the paper
(experiment E5), not a feature: the adaptive embedding is **off by default** and nothing in
the store, the writer or the readers uses it.

Scope, as agreed with the project owner:

- Evaluated only on loopback x264 and the self-hosted PeerTube in `ci/peertube`. It was never
  run or tuned against any third-party platform's detection.
- Detectors are trained only on our own clean and marked clips.
- Detection rates are reported as measured, including the points where hiding fails.
- The project's terms-of-use disclaimer in the README applies.

## What is measured

Covers: 16 synthetic FFmpeg `lavfi` sources (test patterns, fractals, cellular automata,
gradients, some with added noise), 1280x720, 24 fps, 8 s each. They are labelled synthetic:
results on natural video may differ.

For every cover, the clean clip and each marked clip go through the identical x264 encode the
writer uses (CRF 18, preset fast, 1 s GOP), so a detector cannot use compression differences.

Channels:

- `loopback`: that encode, decoded.
- `peertube`: the clip rewrapped losslessly (x264 `-qp 0`, same pixels), uploaded to
  PeerTube v8.3.2, re-encoded by PeerTube, read from its 720p HLS rendition. The lossless
  rewrap is needed because PeerTube stream-copies an H.264 upload that is under its bitrate
  cap (its "quick transcode"), which the CRF 18 clips are; the report records that check.

Detectors, scored on covers held out from training (grouped 4-fold by cover, clean and marked
of a cover always on the same side), on every 6th frame:

- `targeted`: knows dct-v1 and its public seed 2026, thresholds the mean |c23 - c32| on the
  dct-v1 block positions. Models an attacker who has read this repository.
- `features`: histograms of four DCT coefficient-pair differences (including the embedding
  pair) plus SPAM-686, logistic regression.
- `cnn`: small CNN with a fixed high-pass front end on 128x128 luma crops, crop
  probabilities averaged per frame.

Robustness and capacity per configuration: packet success (real Reed-Solomon packets, decoder
averages the 24 frame scores of a one-second slot), slot and single-frame bit error rate,
payload and goodput (payload x packet success) in bytes per slot, and embedding PSNR.

## The ladder

`AdaptiveDCTCodec` (`streaming_db/adaptive.py`) keeps dct-v1's coefficient pair and sign rule
and adds one knob at a time:

| Config | Keyed positions | Texture-weighted margin | Strength | Compensation | Bits per frame |
|---|---|---|---|---|---|
| `v1` | no (public seed) | no | 32 | 1 | 2040 (bit-identical to dct-v1) |
| `keyed` | yes | no | 32 | 1 | 2040 |
| `kt-s32` | yes | yes | 32 | 1 | 2040 |
| `kt-s16` | yes | yes | 16 | 1 | 2040 |
| `kt-s8` | yes | yes | 8 | 1 | 2040 |
| `kt-s8-a05` | yes | yes | 8 | 0.5 | 2040 |
| `kt-s16-half` | yes | yes | 16 | 1 | 1020 |
| `kt-s8-half` | yes | yes | 8 | 1 | 1020 |
| `kt-s8-quarter` | yes | yes | 8 | 1 | 510 |
| `kt-s4-quarter` | yes | yes | 4 | 1 | 510 |
| `kt-s4-eighth` | yes | yes | 4 | 1 | 255 |

Fewer bits per frame means a packet spans 2, 4 or 8 one-second slots: that is the capacity
cost. The results are in `paper/results/e5-detectability.json`.

## Reproduce

About 20 min to build, 1 h for PeerTube, 3 h to analyse on a 4-core machine.
Needs `pip install scikit-learn torch` on top of the dev install.

    python scripts/detectability.py build --work /tmp/det
    docker compose -f ci/peertube/docker-compose.yml up -d     # wait for /api/v1/config
    PEERTUBE_URL=http://localhost:9000 PEERTUBE_USERNAME=root PEERTUBE_PASSWORD=ci-root-password \
      python scripts/detectability.py peertube --work /tmp/det
    python scripts/detectability.py verify --work /tmp/det --output /tmp/e5-peertube-reencode-check.json
    python scripts/detectability.py analyse --work /tmp/det --peertube \
      --cnn-configs v1 kt-s16 kt-s8 kt-s4-quarter --output /tmp/e5-detectability.json
