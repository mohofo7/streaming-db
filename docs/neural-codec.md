# Neural watermark candidate (issue #4): VideoSeal tile codec

Experimental only. `dct-v1`, `VideoStore`, the packet format and the default install are
unchanged; nothing here is a supported storage format.

## Candidate and pinned sources

| Item | Value |
|---|---|
| Model | VideoSeal v1.0, 256-bit image model, TorchScript |
| Upstream | https://github.com/facebookresearch/videoseal at `870ca7fb33578b90f14c602016b6c2788096226e`, code MIT |
| Checkpoint | `https://dl.fbaipublicfiles.com/videoseal/y_256b_img.jit`, 228,524,815 bytes, SHA-256 `5c7a4581c36fc6090aafdcfb3999123bae5172a4847f22e2da4e7fd1a39d1e1b` (checked before loading) |
| Upstream card | `img_size_proc 256`, `scaling_w 0.2`, `videoseal_step_size 4`, additive blending |
| Runtime used | CPU only: torch 2.5.1+cpu, torchvision 0.20.1+cpu, Python 3.10, 8 vCPU, no GPU |

The checkpoint is a Meta download; check its terms at the upstream repository before
redistributing it. It is never downloaded by tests or the default install.

## Opt-in setup and command

```sh
python3 -m venv neural-venv
neural-venv/bin/pip install torch==2.5.1 torchvision==0.20.1 --index-url https://download.pytorch.org/whl/cpu
neural-venv/bin/pip install -e .
curl -LO https://dl.fbaipublicfiles.com/videoseal/y_256b_img.jit
echo '5c7a4581c36fc6090aafdcfb3999123bae5172a4847f22e2da4e7fd1a39d1e1b  y_256b_img.jit' | sha256sum -c
neural-venv/bin/python scripts/benchmark.py --corpus manifest.json --output DIR \
    --codec videoseal --weights y_256b_img.jit [--neural-strength 0.4]
```

Ordinary CI runs `tests/test_neural_codec.py` with a fake model and no torch.

## Layout (`scripts/neural_codec.py`)

- **One record window = one existing packet.** The 1280×720 frame is split into a 2×4 grid of
  320×360 tiles; each tile is one independent 256-bit image-mode call. 8 × 256 = 2,048 bits carry
  one 255-byte Reed–Solomon codeword (2,040 bits) plus 8 zero bits, tile *t* holding bits
  `t·256 … t·256+255`. Packet header, snapshot ID, CRC32 and RS(255,223) are the `dct-v1` ones.
- **Embedding** works on decoded yuv420p: BT.601 limited-range RGB goes to the model; only the
  resulting luma difference is added back to the original Y plane, chroma is untouched. Like
  upstream `step_size 4`, a residual is computed every 4th frame and reused for the next three,
  never across a window boundary.
- **Decoding is cold and bounded:** one one-second segment, at most 60 decoded frames, of which
  the same 8 evenly spaced frames as the DCT benchmark are scored; tile logits are summed and
  thresholded at 0. No state crosses windows and nothing is pooled across the clip.

## Discovery, fragmentation and index binding

- **Capacity:** measured capacity is exactly the `dct-v1` packet: 195 payload bytes, 167 record
  bytes per window after the data header. VideoSeal gives no capacity gain here; it costs eight
  model calls per frame to carry what DCT carries in one transform.
- **Fragmentation and binding** are inherited unchanged: records split into `CHUNK_SIZE` chunks,
  one per window, each packet carrying the snapshot ID; directory entries map key → start slot,
  count, length and digest, so a stale or foreign window fails CRC/snapshot checks.
- **Profile discovery (designed, not implemented):** the external sidecar would name the codec
  profile; embedded/hybrid readers would try a fixed, ordered candidate list (`dct-v1` first) on
  the bootstrap window only, accepting the first profile whose packet passes RS, CRC, magic and
  version. Cost is bounded by the list length × one window, never a scan.
- **Transport:** the production HLS reader decodes `dct-v1` only, so every neural case reports
  `transport_status: not_evaluated`; recovery is the offline per-segment diagnostic.

## Results

Corpus: the four 12 s, 1280×720, 24 fps clips of [docs/corpus.md](corpus.md); 10 occupied
windows per clip; same transforms as the `dct-v1` matrix
([docs/robustness-results.md](robustness-results.md)). A window counts only if its packet is
recovered byte-exact (RS, CRC, magic and snapshot all pass). Strength 0.2 is the upstream default;
0.4 was added because 0.2 failed even before re-encoding. 0.2 ran only baseline and CRF 18/23/28.
`half-resolution` is outside the native 720p profile for both codecs.

Exact windows over the corpus (4 clips × 10 windows):

| Case | DCT | VideoSeal 0.2 | VideoSeal 0.4 |
|---|---|---|---|
| baseline | 40/40 | 23/40 | 30/40 |
| crf18 | 40/40 | 19/40 | 29/40 |
| crf23 | 40/40 | 4/40 | 26/40 |
| crf28 | 40/40 | 0/40 | 12/40 |
| crf23x2 | 40/40 | — | 20/40 |
| crf23x3 | 40/40 | — | 15/40 |
| cfr30 | 40/40 | — | 26/40 |
| half-resolution | — | — | — |
| crop-rescale | 0/40 | — | 15/40 |
| hevc | 40/40 | — | 23/40 |
| vp9 | 40/40 | — | 21/40 |
| av1 | 40/40 | — | 13/40 |

Per clip: exact windows, worst raw bit errors of 2,040, whole-clip SSIM of the marked output
against the equally processed clean output:

| Clip | Case | DCT exact, max bit err, SSIM | VideoSeal 0.2 | VideoSeal 0.4 |
|---|---|---|---|---|
| bbb-ordinary | baseline | 10/10, 0, 0.965 | 10/10, 15, 0.993 | 10/10, 1, 0.985 |
| bbb-ordinary | crf18 | 10/10, 0, 0.963 | 8/10, 23, 0.992 | 10/10, 1, 0.984 |
| bbb-ordinary | crf23 | 10/10, 0, 0.959 | 2/10, 83, 0.987 | 10/10, 10, 0.980 |
| bbb-ordinary | crf28 | 10/10, 0, 0.955 | 0/10, 214, 0.980 | 7/10, 47, 0.973 |
| bbb-ordinary | crf23x2 | 10/10, 0, 0.957 | — | 9/10, 20, 0.978 |
| bbb-ordinary | crf23x3 | 10/10, 0, 0.955 | — | 7/10, 36, 0.976 |
| bbb-ordinary | cfr30 | 10/10, 0, 0.959 | — | 10/10, 17, 0.979 |
| bbb-ordinary | half-resolution | unsupported | — | unsupported |
| bbb-ordinary | crop-rescale | 0/10, 1050, 0.964 | — | 9/10, 21, 0.979 |
| bbb-ordinary | hevc | 10/10, 0, 0.964 | — | 9/10, 22, 0.980 |
| bbb-ordinary | vp9 | 10/10, 0, 0.959 | — | 9/10, 20, 0.977 |
| bbb-ordinary | av1 | 10/10, 0, 0.965 | — | 6/10, 68, 0.982 |
| bbb-high-motion | baseline | 10/10, 0, 0.961 | 4/10, 136, 0.995 | 10/10, 13, 0.989 |
| bbb-high-motion | crf18 | 10/10, 0, 0.961 | 3/10, 180, 0.994 | 9/10, 19, 0.988 |
| bbb-high-motion | crf23 | 10/10, 0, 0.958 | 0/10, 315, 0.990 | 7/10, 71, 0.984 |
| bbb-high-motion | crf28 | 10/10, 0, 0.958 | 0/10, 552, 0.985 | 2/10, 344, 0.980 |
| bbb-high-motion | crf23x2 | 10/10, 0, 0.956 | — | 4/10, 122, 0.982 |
| bbb-high-motion | crf23x3 | 10/10, 0, 0.955 | — | 4/10, 157, 0.980 |
| bbb-high-motion | cfr30 | 10/10, 0, 0.958 | — | 7/10, 104, 0.985 |
| bbb-high-motion | half-resolution | unsupported | — | unsupported |
| bbb-high-motion | crop-rescale | 0/10, 1066, 0.965 | — | 2/10, 214, 0.984 |
| bbb-high-motion | hevc | 10/10, 0, 0.963 | — | 7/10, 171, 0.985 |
| bbb-high-motion | vp9 | 10/10, 0, 0.962 | — | 5/10, 161, 0.984 |
| bbb-high-motion | av1 | 10/10, 0, 0.959 | — | 3/10, 291, 0.985 |
| tos-live-action | baseline | 10/10, 0, 0.961 | 9/10, 21, 0.992 | 10/10, 3, 0.985 |
| tos-live-action | crf18 | 10/10, 0, 0.960 | 8/10, 70, 0.990 | 10/10, 3, 0.984 |
| tos-live-action | crf23 | 10/10, 0, 0.957 | 2/10, 280, 0.986 | 9/10, 44, 0.981 |
| tos-live-action | crf28 | 10/10, 0, 0.959 | 0/10, 658, 0.983 | 3/10, 316, 0.978 |
| tos-live-action | crf23x2 | 10/10, 0, 0.956 | — | 7/10, 154, 0.979 |
| tos-live-action | crf23x3 | 10/10, 0, 0.956 | — | 4/10, 258, 0.977 |
| tos-live-action | cfr30 | 10/10, 0, 0.958 | — | 9/10, 144, 0.981 |
| tos-live-action | half-resolution | unsupported | — | unsupported |
| tos-live-action | crop-rescale | 0/10, 1039, 0.966 | — | 4/10, 312, 0.981 |
| tos-live-action | hevc | 10/10, 0, 0.964 | — | 7/10, 103, 0.982 |
| tos-live-action | vp9 | 10/10, 0, 0.961 | — | 7/10, 44, 0.980 |
| tos-live-action | av1 | 10/10, 0, 0.966 | — | 4/10, 237, 0.986 |
| synthetic-static-gray | baseline | 10/10, 0, 0.939 | 0/10, 1088, 1.000 | 0/10, 618, 1.000 |
| synthetic-static-gray | crf18 | 10/10, 0, 0.939 | 0/10, 1099, 1.000 | 0/10, 614, 1.000 |
| synthetic-static-gray | crf23 | 10/10, 0, 0.939 | 0/10, 1093, 1.000 | 0/10, 663, 1.000 |
| synthetic-static-gray | crf28 | 10/10, 0, 0.948 | 0/10, 1116, 1.000 | 0/10, 917, 1.000 |
| synthetic-static-gray | crf23x2 | 10/10, 0, 0.939 | — | 0/10, 661, 1.000 |
| synthetic-static-gray | crf23x3 | 10/10, 0, 0.939 | — | 0/10, 675, 1.000 |
| synthetic-static-gray | cfr30 | 10/10, 0, 0.939 | — | 0/10, 678, 1.000 |
| synthetic-static-gray | half-resolution | unsupported | — | unsupported |
| synthetic-static-gray | crop-rescale | 0/10, 1044, 0.944 | — | 0/10, 926, 1.000 |
| synthetic-static-gray | hevc | 10/10, 0, 0.948 | — | 0/10, 1056, 1.000 |
| synthetic-static-gray | vp9 | 10/10, 0, 0.949 | — | 0/10, 1067, 1.000 |
| synthetic-static-gray | av1 | 10/10, 0, 0.939 | — | 0/10, 860, 1.000 |

Cost on this 8-vCPU, no-GPU machine (CPU-seconds count all torch threads; every 0.2 clip and the first two 0.4 clips
were measured while both runs shared the CPU, so `tos-live-action` and
`synthetic-static-gray` at 0.4 are the uncontended figures):

| Clip | Run | embed CPU-s (10 windows) | mean score CPU-s/window | peak RSS MiB |
|---|---|---|---|---|
| bbb-ordinary | s0.2 | 1506 | 127 | 1433 |
| bbb-high-motion | s0.2 | 1126 | 89 | 1819 |
| tos-live-action | s0.2 | 1230 | 107 | 1819 |
| synthetic-static-gray | s0.2 | 1041 | 109 | 1819 |
| bbb-ordinary | s0.4 | 1502 | 111 | 1859 |
| bbb-high-motion | s0.4 | 1171 | 80 | 2173 |
| tos-live-action | s0.4 | 696 | 25 | 2173 |
| synthetic-static-gray | s0.4 | 442 | 26 | 2174 |

For comparison, `dct-v1` takes about 0.27 CPU-s to embed one 24-frame window and 0.05 CPU-s to
score its 8 sampled frames on the same machine, i.e. VideoSeal is roughly 250× slower to embed and
500× slower to decode a window, and needs a ~2 GiB process and a 229 MB checkpoint.

Findings:

- **Recovery is per-window marginal.** Raw bit errors usually sit near the RS(255,223) limit of
  16 bad bytes, so each window passes or fails independently; errors were spread over all eight
  tiles, not concentrated in one.
- **Flat content carries nothing.** On the static gray clip the model's own attenuation leaves
  almost no residual (MSE 0.01–0.03) and about half the bits come back wrong at both strengths:
  0/10 windows even without re-encoding. `dct-v1` recovers 10/10 there.
- **Crop/rescale is the only case where VideoSeal beats DCT** (15/40 vs 0/40), but unevenly:
  9/10 on `bbb-ordinary`, 2/10 on `bbb-high-motion`, 4/10 on `tos-live-action`.
- **Visual change is smaller** (SSIM ≈ 0.985–0.989 vs ≈ 0.96 for natural clips at 0.4), but no
  human study has been run for either codec, so this is not an imperceptibility claim.
- Transport over the production HLS reader was not evaluated (it decodes `dct-v1` only).

## Recommendation

**Retain `dct-v1`; do not adopt this VideoSeal tile codec as a storage format.** On this
corpus it recovers 26/40 windows after CRF 23 and 12/40 after CRF 28 versus 40/40 for DCT, fails
completely on flat content, and costs two to three orders of magnitude more CPU for the same
195-byte capacity. Since one lost window loses its record (or the index page it holds), exact
storage needs near-100 % window survival, which neither strength reaches.

Its one advantage, partial crop/rescale survival, is clip-dependent and below a usable rate. Neural
work is worth revisiting only as a separately versioned profile, and only with changes this
experiment did not test: a model trained for exact payloads (not 256-bit detection), stronger or
cross-window error correction, chroma embedding, or GPU inference. No production code depends on
the adapter; it stays as an opt-in benchmark path.
