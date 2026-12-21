# Mux showcase runs (2026-12-21)

Output of `examples/showcase/run.py --provider mux --probe` on the owner's Windows PC
(Python 3.12.10, FFmpeg 6.1.1), free Mux plan, default video quality.

- `mux-2026-12-21-run1.json`: commit before PR 36; every read refused cross-origin CDN hosts.
- `mux-2026-12-21-run2.json`: commit `e7512f4` (PR 36); 18/18 exact cold reads.

Same content as the files written on that PC; line endings normalized to LF (the originals
were CRLF, 7,202 and 14,295 bytes). Request paths carry no query strings, so no signed
URL values are stored.
