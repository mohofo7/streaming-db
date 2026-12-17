# Lower renditions (360p, 480p, 720p)

Raw output of the commands below, each with a `provenance` object (git commit, empty git
status, Python, FFmpeg, argv). Do not edit them. All covers are synthetic (FFmpeg sources);
`cover.label` says which. Sandbox: FFmpeg 6.1.1 (Ubuntu 24.04), Python 3.13.

| File | What it is |
|---|---|
| `renditions-testsrc2.json`, `renditions-mandelbrot.json` | `scripts/rendition_survival.py`: each profile's snapshot re-encoded like a platform ladder (bicubic scale, libx264 preset medium, capped bitrate, 2 s fMP4 HLS). Per point: target and measured kbit/s, raw bit error rate before Reed-Solomon, windows whose packet decodes, and a cold embedded-mode read of every record. |
| `peertube-renditions-testsrc2.json`, `peertube-renditions-mandelbrot.json` | `scripts/peertube_renditions.py`: the same two snapshots uploaded to a throwaway PeerTube v8.3.2 that transcodes them to 360p, 480p and 720p itself; PeerTube picks the bitrates (recorded as `platform_kbps`). Each snapshot is uploaded twice, remuxed (`remux`) and as a lossless x264 rewrap (`lossless-rewrap`), because PeerTube can stream-copy an upload. 720p rows record `identical_frames` against the writer's frames: 0 of 480 in every row, so every row is a real re-encode (`reencoded: true`); 360p/480p rows are scaled, so re-encoded by construction. |

Profiles: `dct-v1` (target 720p only) and `dct-rend-v1` (targets 360, 480, 720; 8x8 DCT on a
640x360 grid, three coefficient pairs, five copies, one codeword per one-second window, so
the same payload per window as dct-v1). The dct-v1 reader refuses renditions below 720p;
its raw numbers there come from upscaling the rendition back to 1280x720 (bicubic) and carry
`v1_read_by_upscaling: true`. `marked_quality` is luma PSNR/SSIM of the marked snapshot
against the cover; `clean_reencode_quality` is the same libx264 CRF 18 pass without data.

## Commands

Covers:

    ffmpeg -f lavfi -i testsrc2=s=1280x720:r=24:d=20 -c:v libx264 -pix_fmt yuv420p -crf 12 cover-testsrc2.mp4
    ffmpeg -f lavfi -i mandelbrot=s=1280x720:r=24 -t 20 -c:v libx264 -pix_fmt yuv420p -crf 12 cover-mandelbrot.mp4

Ladder (about 7 min per cover):

    python scripts/rendition_survival.py --cover cover-testsrc2.mp4 \
      --cover-label "synthetic: FFmpeg testsrc2, 20 s, 1280x720, 24 fps, libx264 CRF 12" \
      --output /tmp/runs/renditions-testsrc2.json

PeerTube (about 5 min per cover):

    PEERTUBE_LOW_RENDITIONS=true docker compose -f ci/peertube/docker-compose.yml up -d
    PEERTUBE_URL=http://localhost:9000 PEERTUBE_USERNAME=root PEERTUBE_PASSWORD=ci-root-password \
      python scripts/peertube_renditions.py --cover cover-mandelbrot.mp4 \
      --cover-label "synthetic: FFmpeg mandelbrot, 20 s, 1280x720, 24 fps, libx264 CRF 12" \
      --output /tmp/runs/peertube-renditions-mandelbrot.json

Outputs were written outside the repo and copied here.
