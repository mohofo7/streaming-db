# arXiv Paper Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A submit-ready arXiv source tree in `paper/` whose every number is generated from committed result files, plus the Apache-2.0 license and the new read-cost scaling experiment (E1).

**Architecture:** Experiments write JSON (with provenance) into `paper/results/`. `paper/make_figures.py` turns those files into `paper/generated/` (`numbers.tex` macros, table fragments, PDF figures). `paper/main.tex` uses only those macros and fragments for measured values. `make -C paper` regenerates and builds.

**Tech Stack:** Python 3.10+, FFmpeg, existing `streaming_db` and `scripts/` helpers, matplotlib (paper-only dependency), LaTeX (`article`, built with tectonic or TeX Live), Docker for PeerTube and for the pinned-FFmpeg owner run.

**Spec:** `docs/superpowers/specs/2026-12-17-arxiv-paper-design.md`

## Global Constraints

- Every measured number in the paper comes from a file in `paper/results/`; no number is typed by hand in prose, tables or captions.
- Every result file has a `provenance` object: git commit, git status, Python version, FFmpeg version, argv (reuse `scripts/benchmark.py:provenance()` shape).
- Synthetic covers are labelled "synthetic" wherever their numbers appear.
- Missing YouTube or Mux data renders as "not measured", never as a blank, zero or estimate.
- Every `refs.bib` entry has a `doi` or `url` and was checked against the real source.
- Code license Apache-2.0. Paper framing: "ordinary video platforms" only if YouTube and Mux data land; otherwise narrow to what was measured.
- No feature or wording that suggests scraping, undocumented endpoints or moderation evasion.

## Review Focus

- A result file from a dirty working tree (`git_status` non-empty): `make_figures.py` must refuse it, so no number comes from uncommitted code. Test in Task 4.
- Two result files for the same experiment (re-runs): `make_figures.py` must refuse ambiguity rather than pick one silently. Test in Task 4.
- A lookup in E1 that returns a wrong value: the point is recorded as failed and the figure must not plot it as a success. Test in Task 2.
- E1 lookups that touch slots outside the record's window (scan instead of seek): recorded as failure, same as `scripts/benchmark.py` `scan_error`. Test in Task 2.
- A stray hand-typed measurement in `paper/sections/*.tex`: caught by the number lint. Test in Task 5.

---

### Task 1: Apache-2.0 license

**Files:**
- Create: `LICENSE` (verbatim Apache License 2.0 text from https://www.apache.org/licenses/LICENSE-2.0.txt)
- Modify: `pyproject.toml` (`license = {text = "Apache-2.0"}`, classifier `License :: OSI Approved :: Apache Software License`), `README.md` (License section; replace any "no license" wording), `CHANGELOG.md`
- Test: `tests/test_license.py`

- [ ] **Step 1: Write the failing test** `test_license_is_apache`: `LICENSE` exists and contains `Apache License` and `Version 2.0, January 2004`; `tomllib`-parsed `pyproject.toml` has `project.license.text == "Apache-2.0"`.
- [ ] **Step 2: Run** `pytest tests/test_license.py -v`. Expected: FAIL (no LICENSE).
- [ ] **Step 3: Add the files above.** `grep -rni "no license" README.md docs/` returns nothing afterwards.
- [ ] **Step 4: Run** `pytest tests/test_license.py -v`. Expected: PASS.
- [ ] **Step 5: Commit** `Add Apache-2.0 license`.

### Task 2: E1 read-cost scaling script

**Files:**
- Modify: `scripts/provider_survival.py` (`make_cover(source, fps, path, seconds=SECONDS)`; existing callers unchanged)
- Create: `scripts/read_scaling.py`
- Test: `tests/test_read_scaling.py`

**Interfaces:**
- Consumes: `streaming_db.index.build_snapshot(records, slots, mode)`, `CapacityExceeded`, `MAX_SLOTS`, `MODES`; `streaming_db.store._encode`, `VideoStore`; `streaming_db.providers.base.as_mp4`; `scripts.benchmark_metrics.measured_server`; `scripts.benchmark.provenance`.
- Produces:
  - `records_for(n: int, value_size: int = 32, seed: int = 0) -> dict[str, bytes]` — keys `r:000000`…, deterministic random values.
  - `max_records(slots: int, mode: str, value_size: int = 32) -> int` — largest n with `build_snapshot(records_for(n), slots, mode)` not raising `CapacityExceeded` (doubling, then binary search).
  - `run_point(cover: Path, slots: int, records: int, mode: str, transport: str, work: Path, lookups: int, seed: int) -> dict` — `transport` in `('hls', 'mp4')`. Returns `{'slots', 'records', 'mode', 'transport', 'media_bytes', 'lookups': [{'key', 'exact', 'bytes', 'requests', 'segment_slots', 'seconds', 'status'}], 'status'}`. Each lookup uses a new `VideoStore` (cold). Bytes are server-side (`ledger.since`) and must equal client `ReadStats.bytes_received`, else `status = 'failed'`.
  - CLI: `python scripts/read_scaling.py --output paper/results/e1-read-scaling.json [--slots 30 60 120 300 600] [--modes external embedded hybrid] [--transports hls mp4] [--lookups 20] [--seed 0]`. Output `{'experiment': 'e1-read-scaling', 'cover': 'synthetic testsrc2 1280x720 24fps', 'provenance': {...}, 'points': [...]}`. Refuses an existing output path.

- [ ] **Step 1: Write failing tests**
  - `test_records_for_deterministic`: `records_for(5) == records_for(5)`, 5 keys, each value 32 bytes.
  - `test_max_records_monotonic`: `max_records(10, 'hybrid') <= max_records(20, 'hybrid')` and `build_snapshot(records_for(max_records(10,'hybrid')+1), 10, 'hybrid')` raises `CapacityExceeded`.
  - `test_run_point_small` (needs ffmpeg; 10-slot cover, 4 records, `hybrid`, `hls`, 3 lookups): `status == 'passed'`, every lookup `exact`, every lookup `bytes < media_bytes`.
  - `test_run_point_wrong_value_fails`: monkeypatch `VideoStore.get` to return `b'x'`; `status == 'failed'` and lookup `exact is False`.
  - `test_run_point_scan_fails`: monkeypatch so `ReadStats.segment_slots` includes an unoccupied slot; lookup `status == 'failed'`.
- [ ] **Step 2: Run** `pytest tests/test_read_scaling.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** the interfaces above. MP4 transport: remux the HLS snapshot with `as_mp4`, serve the `.mp4` through `measured_server`.
- [ ] **Step 4: Run** `pytest tests/test_read_scaling.py tests/test_provider_survival.py -v`. Expected: PASS.
- [ ] **Step 5: Commit** `Add read-cost scaling experiment (E1)`.

### Task 3: Run experiments and commit results

**Files:**
- Create: `paper/results/e1-read-scaling.json`, `paper/results/e2-robustness-synthetic/report.json` (from `scripts/benchmark.py --cover`), `paper/results/peertube-showcase.json` (from `examples/showcase/run.py --provider peertube`), `paper/run_owner.sh`, `paper/results/README.md` (what each file is and the exact command that made it)

- [ ] **Step 1:** Commit all code first; working tree clean. Run E1 with defaults. Expected: every point `passed`; record wall time.
- [ ] **Step 2:** Make a synthetic 12 s testsrc2 cover and run `python scripts/benchmark.py --cover <it> --output <tmp>`; copy the report JSON (not media) into `paper/results/e2-robustness-synthetic/`.
- [ ] **Step 3:** Start PeerTube (`ci/peertube/docker-compose.yml`; start dockerd by hand; retry Docker Hub 429 after a minute), run `examples/showcase/run.py --provider peertube --output paper/results/peertube-showcase.json`. If `run.py` output lacks provenance, add `provenance()` to it (small change, with a test in `tests/test_showcase.py`).
- [ ] **Step 4:** Write `paper/run_owner.sh` for the owner's machine. It runs in `docker run ubuntu:22.04` (FFmpeg 4.4.2): corpus E2 (`scripts/corpus.py` prepare then `scripts/benchmark.py --corpus`), and, when the owner provides them, `scripts/provider_survival.py compare` on the YouTube Studio downloads and `examples/showcase/run.py --provider mux`. Each output lands in `paper/results/` under the names `e2-robustness-corpus/`, `youtube-survival.json`, `mux-showcase.json`. `bash -n paper/run_owner.sh` passes.
- [ ] **Step 5: Commit** `Add paper experiment results`.

### Task 4: Figure and number generator

**Files:**
- Create: `paper/make_figures.py`, `paper/requirements.txt` (`matplotlib>=3.8,<4`)
- Test: `tests/test_paper_figures.py` (fixture JSON in `tests/fixtures/paper/`)

**Interfaces:**
- Consumes: the result file shapes from Task 3.
- Produces: `generate(results: Path, out: Path) -> None` writing `out/numbers.tex` (`\newcommand{\NameInCamel}{value}` only), `out/tables/*.tex`, `out/figures/*.pdf`. Required figures: `e1-bytes-vs-records.pdf` (cold lookup bytes, median and max, per mode and transport, against full media bytes, log y). Required tables: `robustness.tex` (synthetic, corpus, PeerTube, YouTube rows), `capacity.tex`, `platform-reads.tex` (PeerTube, Mux).

- [ ] **Step 1: Write failing tests**
  - `test_numbers_macros_only`: every non-empty line of `numbers.tex` matches `^\\newcommand\{\\[A-Za-z]+\}\{[^{}]*\}$`.
  - `test_missing_youtube_says_not_measured`: fixtures without `youtube-survival.json`; `robustness.tex` contains `not measured`.
  - `test_missing_mux_says_not_measured`: same for `platform-reads.tex`.
  - `test_dirty_provenance_refused`: a fixture with non-empty `git_status` raises `ValueError`.
  - `test_duplicate_experiment_refused`: two files with the same `experiment` raise `ValueError`.
  - `test_failed_points_not_plotted`: a failed E1 point is absent from the data the figure helper returns.
- [ ] **Step 2: Run** `pytest tests/test_paper_figures.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `generate` and a `__main__` taking `--results paper/results --out paper/generated`.
- [ ] **Step 4: Run** the tests, then `python paper/make_figures.py` on the real results. Expected: PASS; files exist.
- [ ] **Step 5: Commit** `Add paper figure and number generator`.

### Task 5: LaTeX source and build

**Files:**
- Create: `paper/main.tex`, `paper/sections/{intro,design,reads,robustness,limits,related,conclusion}.tex`, `paper/refs.bib`, `paper/Makefile`, `paper/README.md`
- Modify: `.gitignore` (`paper/build/`)
- Test: `tests/test_paper_lint.py`

- [ ] **Step 1: Write failing tests**
  - `test_no_hand_typed_numbers`: in `paper/sections/*.tex`, after removing `\cite{}`, `\ref{}`, `\label{}`, `\input{}`, comments and an allow-list (`AES-256-GCM`, `H.264`, `HEVC`, `Reed-Solomon`, `720p`, `1280x720`, `HLS`, years 2000–2029, `Apache-2.0`, `Version 2`, section numbers), no digit remains.
  - `test_bib_entries_have_source`: every `@...{` entry in `refs.bib` has `doi =` or `url =`.
  - `test_every_cite_resolves`: every `\cite{key}` key exists in `refs.bib`.
- [ ] **Step 2: Run** `pytest tests/test_paper_lint.py -v`. Expected: FAIL.
- [ ] **Step 3: Write the paper** following the outline in the spec. Measured values only via `\input{generated/numbers.tex}` macros and `\input{generated/tables/...}`. Limits section states: capacity macro, crop/rescale failure, no perception data, proof-of-concept and terms of use. Artifact statement: public repo URL, Apache-2.0, pinned commit macro from provenance. Related work: video steganography/watermarking in the DCT domain, data storage in video-sharing platforms, steganographic file systems; verify every reference with a web search before adding it.
- [ ] **Step 4: `paper/Makefile`**: `all` runs `python make_figures.py --results results --out generated` then builds `build/main.pdf` (tectonic if present, else `latexmk -pdf`). `make arxiv` writes `build/arxiv.tar.gz` with `main.tex`, `sections/`, `generated/`, `refs.bib`, and the `.bbl`.
- [ ] **Step 5: Run** `pytest tests/test_paper_lint.py -v` and `make -C paper`. Expected: PASS; `paper/build/main.pdf` exists with no undefined references or citations in the log.
- [ ] **Step 6: Commit** `Add paper source and build`; open a draft PR; send the owner the PDF.

### Task 6: Fold in the owner's platform data (after the weekend)

- [ ] **Step 1:** The owner runs `paper/run_owner.sh` (or Claude runs it via Remote Control) and the files land in `paper/results/`.
- [ ] **Step 2:** `make -C paper`. Expected: no `not measured` in YouTube/Mux rows (`grep -c "not measured" paper/generated/tables/*.tex` is 0 for those rows).
- [ ] **Step 3:** If a run failed or YouTube broke the data, narrow the abstract, intro and claims to what was measured, and say so in the PR.
- [ ] **Step 4:** Full test suite `pytest`, `make -C paper arxiv`; commit; mark the PR ready; send the owner the PDF and the tarball. Submission to arXiv is done by the owner.
