# Blinded visual assessment procedure

This document describes how an informal, blinded visual check of clean versus
marked windows can be run as a labelled-reference two-alternative forced choice
(2AFC). **No participant data exists.** Nothing in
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
- `pairs.json` is validated before any output is created: readable JSON,
  schema version, object entries, required fields with string paths/ids and
  numeric (non-boolean) windows, unique ids, transport/suffix agreement,
  relative paths that stay inside the `pairs.json` directory (including every
  HLS segment line), clean and marked resolving to different files, and
  existence of all media. Master or nested playlists (`#EXT-X-STREAM-INF` or
  any `.m3u8` reference inside a playlist) and playlists with `URI=` tags are
  rejected; pairs must reference media playlists of segments, as the
  benchmark writes. Invalid input prints `error: ...` and exits 2.
- By default only `transport: hls` pairs are exported. `offline_matroska`
  pairs (VP9/AV1 in `.mkv`) need `--include-offline` and are flagged
  `offline: true` in the key; they reflect offline decoding only, not native
  HLS support.
- Each trial cuts exactly the occupied window
  `[start_seconds, start_seconds + duration_seconds)` by decoded-frame index
  (`seconds * avg_frame_rate`, the same indexing as the benchmark quality
  measurement) from the referenced HLS playlist or Matroska file. Windows
  whose start or duration is not a whole number of frames are rejected, not
  rounded. Clean and marked sources must have identical width, height, pixel
  format and frame rate.
- Trial files are lossless FFV1 (level 3) Matroska, video only, source
  resolution and pixel format, metadata and chapters stripped, named
  `trial-NNN-ref.mkv`, `trial-NNN-a.mkv` and `trial-NNN-b.mkv`. `ref` is
  always the clean window. On test trials one of A/B is the clean window and
  the other the marked window; on control trials A and B are both clean.
  Every exported file is re-probed: exactly one video stream and no audio,
  matching resolution/pixel format, the expected frame count, and a container
  duration within half a frame of the window. Any failure aborts the run and
  deletes the whole `--output` directory it created (the error message carries
  the failing tool's stderr tail), so the same command can be re-run.
- Order is seeded (`random.Random(seed)`): the marked clip's side (A or B) is
  an independent fair coin per test trial, so splits within a package are not
  forced to be even. Clean/clean control trials (clean window of a seeded
  pair) are then shuffled in with all test trials.

Output layout:

```
study-2026-11/
  participant/          # the only directory participants may receive
    INSTRUCTIONS.md     # copy of docs/visual-assessment-participant.md
    responses.csv       # trial,which_differs,confidence (empty values)
    trial-001-ref.mkv trial-001-a.mkv trial-001-b.mkv ...
  evaluator/            # never shown to participants or the session operator
    key.json            # design, seed, pairs.json path + sha256, test trials
                        # per case, per-trial pair id, clip, case, transport,
                        # offline flag, control flag, marked side, source of
                        # ref/a/b, frame window, file sha256s,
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
- Participants must never have file access. File hashes and sizes leak the
  answer: `ref` is byte-identical to the clean side of its trial, all three
  files of a control are identical, the clean window of a pair is
  byte-identical wherever it appears in other trials (test or control), and
  lossless sizes differ between clean and marked clips. The operator starts
  the player; participants only watch.
- Give every participant a separate package exported with its own seed
  (same `pairs.json` and `--pair-id` selection, so every package has the same
  trials per case). This varies trial order and sides across participants,
  so order, learning and fatigue effects are not confounded with one fixed
  order, and a leak of one key compromises only one participant. Record
  which participant received which package (seed and `key.json` sha256) in an
  evaluator-only sheet.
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
  (or `ffplay -loop 0 -an FILE`). Each trial plays REF, then A, then B, looped; the
  participant may ask to switch between REF, A and B as often as wanted
  within 60 s per trial.
  No pausing, frame stepping or zoom unless a separate "scrutiny" condition is
  predeclared and analyzed separately.
- Trials are presented in package order (already randomized); a short
  practice trial using non-study material is allowed.

ITU-R BT.500 and ITU-T P.910 describe formal subjective test conditions; this
procedure is informal and does not claim compliance with either.

## Response and confidence collection

Each participant fills their own copy of `responses.csv` (header
`trial,which_differs,confidence`), answering "Which of A or B differs from
REF?":

- `which_differs`: `a` or `b`; forced choice, so a participant who sees no
  difference guesses.
- `confidence`: integer 1 (guess), 2 (somewhat sure) or 3 (sure).

Before opening `key.json`, the evaluator checks that every row is complete and
valid, records each file's SHA-256, and stores the files read-only. Responses
are never edited after the key is opened.

## Control trials

Control trials show the clean window as REF, A and B, so neither answer is
correct and every control answer is a guess. Controls estimate the guess
behavior the primary test assumes: side bias (fraction answering `a`) and how
confident participants are when there is nothing to see (rate of confidence 2
or 3 on controls, a false-alarm analogue). They are reported separately and
are not part of the primary test.

## Predeclared analysis

Fix this analysis, including thresholds and the list of cases, before any
responses exist; record any deviation explicitly.

1. **Why the test is valid.** REF is always clean and exactly one of A/B
   differs from it, so an observer who perceives the difference can name the
   marked side. If the difference is not perceptible, the observer's answer
   carries no information about the seeded side, so each test trial is
   correct with probability 0.5. The marked side is an independent seeded fair
   coin per trial (no balancing), so this holds for any guessing strategy,
   including always answering the same side, and trials pooled across
   participants are independent. Each participant must have a package with a
   distinct seed; the evaluator checks the seeds in the keys before analysis.
2. **Exclusion.** Only incomplete or invalid response files (missing rows,
   values other than `a`/`b` and 1-3) are excluded. There is no
   performance-based exclusion; a careless participant pushes scores toward
   chance, which is conservative.
3. **Primary score, pooled per case.** For each `case_id`, pool all included
   participants: `n` = total test trials of that case, `k` = total trials
   where `which_differs` equals the marked side. Offline (`offline: true`)
   cases form a separate secondary family with the same rule and say nothing
   about HLS delivery.
4. **Test.** One-sided exact binomial test of `k` against `p = 0.5`
   (`scipy.stats.binomtest(k, n, 0.5, alternative='greater')`). Apply Holm
   correction across the `m` cases of the family only (not across
   participants), family-wise alpha 0.05. `m` is the number of cases
   declared before data collection (the cases in `test_trials_per_case` of the
   key), including untestable ones.
5. **Minimum trials per case.** With `n` trials a perfect observer's
   smallest p-value is `0.5^n`, and Holm's first threshold is `0.05 / m`, so a
   case is testable only if `0.5^n <= 0.05 / m`, i.e.
   `n >= log2(20 m)`:

   | cases `m`   | 1 | 2-3 | 4-6 | 7-12 | 13-25 | 26-51 | 52-102 |
   |-------------|---|-----|-----|------|-------|-------|--------|
   | minimum `n` | 5 | 6   | 7   | 8    | 9     | 10    | 11     |

   This is only what a perfect observer needs; an observer who is right 80%
   of the time needs far more trials (plan for several times the minimum,
   e.g. more participants or more windows per case). Total trials per case
   are trials per package (`test_trials_per_case`) times included
   participants.
6. **Decision rule.** For each case:
   - `untestable` if its pooled `n` is below the minimum for `m`;
   - *detected under these conditions* if its Holm-adjusted p < 0.05;
   - otherwise *not detected in this informal study*, reported with `n`, `k`
     and the number of participants. This is not evidence of
     imperceptibility: small samples have little power for small but real
     differences.
7. **Secondary, descriptive only.** Per case: pooled correct rate with an
   exact (Clopper-Pearson) 95% interval and confidence distributions for
   correct versus incorrect answers. Per participant (descriptive, no tests):
   correct rate per case, side bias, and control behavior. Controls: side
   bias and the rate of confidence 2-3, overall and per participant, compared
   with confidence on test trials.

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
