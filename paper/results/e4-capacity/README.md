# E4: capacity (dct-v1 vs dct-v2)

Raw output of `scripts/capacity_sweep.py` (schema `capacity-sweep/1`), each with a
`provenance` object (git commit, empty git status, Python, FFmpeg 6.1.1, argv). Do not edit.
Branch claude/project-thread-j540ui (PR 32). All covers are synthetic: FFmpeg `testsrc2` and
`mandelbrot`, 1280x720.

| File | Commit | What it is |
|---|---|---|
| `capacity-bits.json` | 2514d5c3 | 25 embedding layouts (coefficient pairs, copies, strength) on 6 s covers, re-encoded with x264 at CRF 18/23/28/33: codewords within Reed-Solomon reach, worst byte errors, luma PSNR. `registered_as` marks the layouts of `dct-v1` and `dct-v2`. |
| `capacity-records.json` | 2514d5c3 | 20 s covers at 24/30/60 fps filled with 1000-byte records; exact records after the writer's encode and x264 CRF 18-33, hybrid and embedded mode. Its `peertube` rows have no stream-copy check and are not used by the paper. |
| `capacity-peertube.json` | 3d610452 | The same snapshots uploaded to a throwaway PeerTube v8.3.2, remuxed (`peertube-remux`) and as a lossless x264 rewrap (`peertube-lossless-rewrap`). Rows record `identical_frames` against the writer's frames. The paper uses only the lossless-rewrap rows: all re-encoded, no identical frame. Some remux rows were stream-copied. |

Commands:

    python scripts/capacity_sweep.py --parts bits --output capacity-bits.json
    PEERTUBE_URL=http://localhost:9000 PEERTUBE_USERNAME=root PEERTUBE_PASSWORD=ci-root-password \
      python scripts/capacity_sweep.py --parts records --peertube --fps 24 30 60 \
      --output capacity-records.json
    PEERTUBE_URL=... python scripts/capacity_sweep.py --parts records --crf --peertube \
      --fps 24 30 60 --output capacity-peertube.json

Background: `docs/capacity.md` on that branch.
