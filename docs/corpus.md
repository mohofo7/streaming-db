# Offline cover corpus (schema v1)

This is cover preparation only. It does not change `dct-v1`, embedding strength,
index layout, `VideoStore`, read modes or benchmark measurements. It establishes
four qualitative strata, not a statistically representative sample or a claim of
human imperceptibility. No human perceptual assessment has been performed.

## Provenance and selected excerpts

The tracked recipe is `scripts/corpus.json`. Every prepared clip is **12 seconds,
1280x720 square pixels, 24fps (288 frames), H.264/yuv420p, video only**.

| ID / relative filename stem | Source interval, seconds | Inspected category |
| --- | --- | --- |
| `bbb-ordinary` | Big Buck Bunny [40, 52) | Rabbit emerging/stretching near a grassy burrow; ordinary animation |
| `bbb-high-motion` | Big Buck Bunny [410, 422) | Flying squirrel, moving projectile, foliage/camera motion and blur; high-motion animation |
| `tos-live-action` | Tears of Steel [176, 188) | Photographed actors in an interior and wide doorway shot; live action in a VFX film |
| `synthetic-static-gray` | Generated [0, 12) | Uniform-gray static, low-texture **synthetic stress material** |

Natural excerpts were inspected at offsets 0, 3, 6 and 9 seconds before assigning
these labels. They are descriptive judgments, not optical-flow measurements.
The supporting contact sheet samples the prepared excerpts at those offsets.
The synthetic cover deliberately contains no texture or motion; it is not a
natural-image fixture or a proxy for visual concealment.

### Sources and licenses

- **Big Buck Bunny**: [official original archive](https://download.blender.org/peach/bigbuckbunny_movies/big_buck_bunny_720p_h264.mov.zip),
  extract `big_buck_bunny_720p_h264.mov` (416,751,190 bytes).
  SHA-256 of the **uncompressed MOV**, not the ZIP:
  `45c8bafeb9a53df7f491198d2e71529701bcf1cd51805782089fac1d32869f9b`.
  [License evidence and required excerpt attribution](https://peach.blender.org/about/):
  **(c) copyright 2008, Blender Foundation / www.bigbuckbunny.org**.
- **Tears of Steel**: [official movie](https://download.blender.org/demo/movies/ToS/tears_of_steel_720p.mov)
  (372,178,639 bytes). SHA-256 of the complete MOV:
  `efa9062d9cdb7a338e40ad530dfdf234806743f29ae6a1a136b97ece4e588e8f`.
  [License evidence](https://mango.blender.org/sharing/); required attribution:
  **(CC) Blender Foundation | mango.blender.org**.
- Both films are [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).
  Preserve attribution, source/license links and the modification notice when
  redistributing excerpts or derived benchmark material. Trademarks/logos are
  excluded by the source license pages; no trademark license is implied.
- **Synthetic gray**: generated locally from the fixed FFmpeg lavfi string
  `color=c=gray:s=1280x720:r=24:d=12`; no third-party source media. Uniform-gray
  material is dedicated under [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/).
  Its source hash identifies the UTF-8 generator string **without a newline**,
  not a fictitious downloaded source video. The prepared-file hash still
  identifies actual encoded bytes.

The natural clips are excerpts normalized/re-encoded, with audio, source metadata
and chapters removed. The prepared manifest carries these modification notices.

## Prepare from explicit local files

Use the existing `.venv`, FFmpeg/ffprobe and `libx264`. No new Python dependencies
are required. Download/extract authorized sources **separately**, inspect their
licenses, and store them outside the checkout. Preparation never downloads,
resolves source URLs or accepts a URL in place of a local path. FFmpeg/ffprobe
file inputs are restricted to the `file` protocol; the sole permitted generated
input is the fixed gray lavfi expression.

Run from the repository root; the output parent must exist and the output
directory itself must **not** exist (even an empty directory is a collision):

```sh
.venv/bin/python scripts/corpus.py \
  --manifest scripts/corpus.json \
  --source big-buck-bunny=/absolute/sources/big_buck_bunny_720p_h264.mov \
  --source tears-of-steel=/absolute/sources/tears_of_steel_720p.mov \
  --output /absolute/corpus/prepared-v1 \
  --timeout 180
```

No media, prepared output or source movies belong in git. CI never downloads
these movies. The offline integration test uses the existing locally generated
`cover` fixture and the fixed gray generator.

Validation runs before creating the output directory: schema, fixed profile,
finite nonnegative start times, unique IDs/paths, safe flat relative filenames,
source references/provenance, the **complete hash of every local source**, and
excerpt bounds against probed video duration. All file source IDs must be
supplied exactly once; missing, extra or duplicate source arguments fail.
Source hashes are read before any media subprocess is invoked. Do not modify
local sources while preparation is running.

Outputs are checked by decoding/counting all 288 frames with ffprobe and checking
dimensions, fps, duration, pixel format and codec. A manifest is written only
after every clip succeeds. An encoding/probe failure or interruption removes
this invocation's partial output directory, never an existing directory.

### CLI outcomes (not benchmark measurements)

Success: exit 0, stdout JSON `{"status": "prepared", "manifest": "..."}`.
Preparation error: exit 1, stderr JSON with `status` and `error`. Argument syntax
errors retain argparse's standard text/exit 2 behavior.

| Status | Meaning |
| --- | --- |
| `failed` | Invalid input, hash mismatch, collision, invalid bounds, process failure or invalid prepared output |
| `timed_out` | A media subprocess exceeded `--timeout` (seconds **per invocation**, not a total wall-clock deadline) |
| `unsupported` | FFmpeg/ffprobe is missing or FFmpeg lacks `libx264` |
| `skipped` | Never emitted by preparation; no optional clips or silent skips |

There is no successful manifest for missing or partial measurements. `prepared`
means only verified corpus generation, not successful data recovery or measured
visual quality. Unsupported benchmark transforms and skipped measurements must
remain separate outcomes in the later benchmark task.

## JSON and Python API contract

```python
from scripts.corpus import CorpusError, PreparationError, prepare_corpus, validate_manifest

validate_manifest(recipe)  # returns None; raises CorpusError on invalid metadata
prepared = prepare_corpus(recipe, {"big-buck-bunny": local_bbb, "tears-of-steel": local_tos},
                          new_directory, timeout=180)
```

`prepare_corpus` does not mutate the recipe. Input errors raise `CorpusError`;
media execution errors raise `PreparationError`, whose `.status` is `failed`,
`timed_out` or `unsupported`. Filesystem errors may raise `OSError`. The CLI
converts these exceptions into the error JSON above.

The recipe is a JSON object with:

- `schema_version`: integer `1`.
- `profile`: exactly `{width: 1280, height: 720, fps: 24, duration_seconds: 12}`.
- `sources`: object keyed by lowercase alphanumeric/hyphen IDs. Each source has
  `kind` (`file` or `generated`), `title`, `url` (identity only), `license`,
  `license_url`, `attribution`, lowercase 64-hex `sha256`. Generated sources also
  require the exact `generator` string and its matching hash. The supplied recipe
  adds `sha256_scope`, byte sizes, archive member, license evidence and modification
  notices; these are preserved, as are other descriptive metadata fields.
- `clips`: nonempty array of objects with unique `id`, `source_id`, unique `path`
  (flat lowercase alphanumeric/hyphen `.mp4` filename), nonempty `category` and
  `inspection`, and finite nonnegative `start_seconds` (zero for generated clips).
  Duration comes from the fixed profile. The supplied recipe also records
  `inspected_source_seconds` for natural clips.

`manifest.json` in the prepared directory contains the complete recipe plus:

- Root `status: "prepared"` and `toolchain.ffmpeg_version` /
  `toolchain.ffprobe_version`: complete `-version` outputs, including build configuration.
- Each clip's `path` stays **relative to the manifest directory**.
- Each clip adds `prepared_sha256` (actual MP4 bytes), `source_sha256`,
  `size_bytes`, `command` (exact argv array passed to FFmpeg, including all encoder
  settings and this run's absolute local input/output paths), and `probe` with
  `width`, `height`, `avg_frame_rate`, `nb_read_frames`, `duration`, `codec_name`,
  `pix_fmt`. Probe frame counts/rate/duration are strings as returned by ffprobe.

Consumers should check schema/status, resolve each `path` against the manifest
directory, reject path escapes and verify **every `prepared_sha256` before use**.
Copy the four MP4s and `manifest.json` into one directory to use them on another
machine without either source film. Do not treat file existence alone as success.
No consumer/benchmark API or full-scan fallback is added in this task.

Single-threaded encoding/filtering, fixed settings, stripped metadata, bitexact
flags and no randomness make reruns byte-identical on the tested toolchain.
Cross-version/platform FFmpeg/libx264 byte identity is **not promised**: retain
the generated hashes/version strings, and treat a changed output hash as a new
prepared artifact. Exact recorded commands refer to the original machine's
paths; on relocation, rerun the recipe with new explicit local paths.

## Checks

```sh
.venv/bin/python -m pytest tests/test_corpus.py -q
.venv/bin/ruff check .
.venv/bin/python -m pytest -q
```

The tests reject mismatched hashes, invalid timing/profile, duplicate IDs/paths,
unsafe paths, missing/URL inputs and existing outputs before generation. They
exercise the real offline local excerpt and synthetic encoder, inspect output
hashes/profile/manifest, and compare reruns. Tool absence, process failures and
timeouts are distinguished; partial generation cannot leave a successful manifest.
