# Blinded visual assessment procedure

This document describes how an informal, blinded A/B visual check of clean
versus marked windows can be run. **No participant data exists.** Nothing in
this repository reports a human-perception result, and SSIM/PSNR values in
`docs/benchmark-report.md` do not prove that marked video is imperceptible:
they are full-reference signal statistics, not observer judgments.

## Inputs and exporter

The exporter reads the evaluator-only `pairs.json` written by
`scripts/benchmark.py` (schema in `docs/benchmark-report.md`) and writes a
participant package plus a separate evaluator key:

```bash
python scripts/blind_package.py --pairs results/corpus/pairs.json \
    --output study-2026-11 --seed 20261108
# Optional: --controls N (default ceil(test trials / 4), minimum 1),
#           --pair-id ID (repeatable; explicit subset),
#           --include-offline (also VP9/AV1 offline_matroska pairs),
#           --timeout SECONDS per FFmpeg/FFprobe command (default 300)
```

Behavior:

- `--output` must not exist; the exporter never overwrites.
- `pairs.json` is validated before any output is created: schema version,
  required fields, unique ids, transport/suffix agreement, relative paths that
  stay inside the `pairs.json` directory (including every HLS segment line;
  playlists with `URI=` tags are rejected), and existence of all media.
- By default only `transport: hls` pairs are exported. `offline_matroska`
  pairs (VP9/AV1 in `.mkv`) need `--include-offline` and are flagged
  `offline: true` in the key; they reflect offline decoding only, not native
  HLS support.
- Each trial cuts exactly the occupied window
  `[start_seconds, start_seconds + duration_seconds)` by decoded-frame index
  (`round(seconds * avg_frame_rate)`, the same indexing as the benchmark
  quality measurement) from the referenced HLS playlist or Matroska file.
  Clean and marked sources must have identical width, height, pixel format and
  frame rate.
- Trial files are lossless FFV1 (level 3) Matroska, video only, source
  resolution and pixel format, metadata and chapters stripped, named
  `trial-NNN-a.mkv` / `trial-NNN-b.mkv`. Every exported file is re-probed:
  exactly one video stream and no audio, matching resolution/pixel format,
  the expected frame count, and a container duration within half a frame of
  the window. Any failure aborts the run and deletes the participant
  directory; no key is written.
- Order is seeded (`random.Random(seed)`): the marked clip is A in half of the
  test trials and B in the other half (an odd count puts the extra trial on a
  seeded side), and clean/clean control trials (clean window of a seeded pair,
  shown as both A and B) are shuffled in among them.

Output layout:

```
study-2026-11/
  participant/          # the only directory participants may receive
    INSTRUCTIONS.md     # copy of docs/visual-assessment-participant.md
    responses.csv       # trial,which_differs,confidence (empty values)
    trial-001-a.mkv ...
  evaluator/            # never shown to participants or the session operator
    key.json            # seed, pairs.json path + sha256, per-trial pair id,
                        # clip, case, transport, offline flag, control flag,
                        # marked side, frame window, file sha256s,
                        # attribution/license list, FFmpeg/Python versions
    logs/               # every FFmpeg/FFprobe argv and stderr
```

`key.json` also states `participant_responses: not collected` and
`perceptual_conclusion: none`; the exporter never writes responses or
conclusions. The same seed, inputs, Python and FFmpeg versions reproduce the
same assignment (and, with `+bitexact` muxing, the same file hashes).

## Blinding

- Give participants only `participant/`. Keep `evaluator/` on a different
  machine or account until all responses are collected.
- Preferably the person running sessions has not opened `key.json`
  (double blind). If that is impossible, record it as a limitation.
- Participants must not inspect files. Lossless file sizes differ between
  clean and marked clips, and both files of a control trial are byte
  identical, so file properties leak the answer. The operator starts the
  player; participants only watch.
- Clip content (for example Big Buck Bunny) is recognizable, so clip identity
  is not blinded; case, transform and side are.
- Attribution: `participant/ATTRIBUTION.md` credits every source in the
  package (attribution and license, no clip ids or per-trial mapping) to
  satisfy CC-BY-style licenses. Clip identity is not blinded, so this reveals
  no assignment; the key's `attributions` list keeps the per-clip mapping.

## Viewing conditions

Record the actual conditions for every session; these are targets, not
guarantees.

- One display for all participants, native resolution, scaling 100%, video
  shown 1:1 (1280x720 pixels, no player upscaling or sharpening), sRGB/BT.709
  default profile, brightness fixed and noted, HDR and motion smoothing off.
- Dim, constant room lighting without reflections on the screen; viewing
  distance about three picture heights, noted per session.
- Player: `mpv --loop-file=inf --no-audio --no-osc --video-unscaled=yes FILE`
  (or `ffplay -loop 0 -an FILE`). Each trial plays A, then B, looped; the
  participant may ask to alternate as often as wanted within 60 s per trial.
  No pausing, frame stepping or zoom unless a separate "scrutiny" condition is
  predeclared and analyzed separately.
- Trials are presented in package order (already randomized); a short
  practice trial using non-study material is allowed.

ITU-R BT.500 and ITU-T P.910 describe formal subjective test conditions; this
procedure is informal and does not claim compliance with either.

## Response and confidence collection

Each participant fills their own copy of `responses.csv`:

- `which_differs`: `a`, `b`, `none` or `unsure`.
- `confidence`: integer 1 (guess) to 5 (certain).

Before opening `key.json`, the evaluator checks that every row is complete and
valid, records each file's SHA-256, and stores the files read-only. Responses
are never edited after the key is opened.

## Control trials

Control trials show the clean window twice. Any `a` or `b` answer on a control
is a false alarm. Controls estimate how often a participant reports a
difference that does not exist and expose response bias.

## Predeclared analysis

Fix this analysis, including thresholds, before any responses exist; record
any deviation explicitly.

1. **Exclusion.** A participant whose control false-alarm rate (fraction of
   control trials answered `a` or `b`) exceeds 0.5 is excluded from the
   primary analysis; their data is still reported. Incomplete response files
   are excluded.
2. **Test-trial score.** For each included participant and each `case_id`,
   `k` = test trials where `which_differs` equals the marked side and `n` = all
   test trials of that case. `none`, `unsure` and the wrong side count as not
   correct, which is conservative for detection.
3. **Test.** One-sided exact binomial test of `k` against chance `p = 0.5`
   (`scipy.stats.binomtest(k, n, 0.5, alternative='greater')`). For `n = 10`,
   `P(X >= 8) = 56/1024 = 0.055` and `P(X >= 9) = 11/1024 = 0.011`, so 9 of 10
   correct is needed for p < 0.05. Apply Holm correction across all
   participant x case tests, family-wise alpha 0.05.
4. **Decision rule.** A case is reported as *detected under these conditions*
   if at least one included participant's Holm-adjusted p < 0.05. Otherwise it
   is reported as *not detected in this informal study*, with the number of
   participants and trials; this is not evidence of imperceptibility, because
   small samples have little power to detect small but real differences.
5. **Secondary, descriptive only.** Pooled correct rate per case with an exact
   (Clopper-Pearson) 95% interval, false-alarm rate per participant, wrong-side
   rate, and confidence distributions for correct versus incorrect answers.
   Offline (`offline: true`) trials are analyzed and reported separately and
   say nothing about HLS delivery.

## Limits of an informal study

- Few participants and trials; low statistical power; no claim of
  generalization to other viewers, displays, content or bit rates.
- One-second looped windows under scrutiny differ from normal viewing, and
  lossless re-export of decoded frames removes delivery artifacts a real
  player would show.
- Displays, players, chroma upsampling and environments vary; results apply
  only to the recorded conditions.
- Learning and fatigue effects across trials; recognizable clip content.
- Results cover only the exported cases (for example `dct-v1` at the
  benchmarked settings); they say nothing about platforms such as YouTube.
- A "not detected" outcome does not prove imperceptibility, and high
  SSIM/PSNR values do not either.
