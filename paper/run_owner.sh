#!/usr/bin/env bash
# Owner-side experiments that the cloud sandbox cannot run (no access to
# download.blender.org, YouTube Studio, api.mux.com, stream.mux.com).
#
# Runs inside `docker run ubuntu:22.04` (FFmpeg 4.4.2 from apt) with the repo mounted.
# Steps are opt-in. Nothing runs unless you ask for it:
#
#   paper/run_owner.sh --corpus                     E2 on the licensed corpus
#   paper/run_owner.sh --youtube-kit                build the upload kit (then upload by hand)
#   YT_DOWNLOADS=/abs/dir paper/run_owner.sh --youtube
#                                                   analyse the YouTube Studio downloads
#   MUX_TOKEN_ID=... MUX_TOKEN_SECRET=... paper/run_owner.sh --mux
#                                                   showcase through Mux
#
# Flags combine. Outputs are written to $OUT (default ~/streaming-db-owner-out) while
# the experiments run, so the git tree stays clean for each provenance record, and are
# copied into paper/results/ at the end under these names:
#   e2-robustness-corpus/   youtube-survival.json   mux-showcase.json
# Commit them afterwards. The script refuses to run on a dirty git tree and refuses to
# overwrite an existing result.
set -euo pipefail

WANT_CORPUS=0 WANT_YT_KIT=0 WANT_YT=0 WANT_MUX=0
for arg in "$@"; do
  case "$arg" in
    --corpus) WANT_CORPUS=1 ;;
    --youtube-kit) WANT_YT_KIT=1 ;;
    --youtube) WANT_YT=1 ;;
    --mux) WANT_MUX=1 ;;
    *) echo "unknown flag: $arg" >&2; exit 2 ;;
  esac
done
if [ $((WANT_CORPUS + WANT_YT_KIT + WANT_YT + WANT_MUX)) -eq 0 ]; then
  echo "nothing selected; use --corpus, --youtube-kit, --youtube and/or --mux" >&2; exit 2
fi
if [ "$WANT_YT" = 1 ] && [ -z "${YT_DOWNLOADS:-}" ]; then
  echo "--youtube needs YT_DOWNLOADS=/absolute/dir with the six YouTube Studio downloads" >&2; exit 2
fi
if [ "$WANT_MUX" = 1 ] && { [ -z "${MUX_TOKEN_ID:-}" ] || [ -z "${MUX_TOKEN_SECRET:-}" ]; }; then
  echo "--mux needs MUX_TOKEN_ID and MUX_TOKEN_SECRET in the environment" >&2; exit 2
fi

if [ "${INSIDE_CONTAINER:-0}" != 1 ]; then
  # ---- host side: checks, then re-run this script in the container ----
  REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  OUT="${OUT:-$HOME/streaming-db-owner-out}"
  if [ -n "$(git -C "$REPO" status --porcelain)" ]; then
    echo "git tree is dirty; commit or stash first (provenance records git status)" >&2; exit 1
  fi
  mkdir -p "$OUT"
  ARGS=(-v "$REPO:/repo" -v "$OUT:/out" -e INSIDE_CONTAINER=1
        -e "HOST_UID=$(id -u)" -e "HOST_GID=$(id -g)")
  [ "$WANT_YT" = 1 ] && ARGS+=(-v "$YT_DOWNLOADS:/yt-downloads:ro")
  [ "$WANT_MUX" = 1 ] && ARGS+=(-e MUX_TOKEN_ID -e MUX_TOKEN_SECRET)
  echo "== running in ubuntu:22.04; outputs under $OUT, results into $REPO/paper/results =="
  exec docker run --rm "${ARGS[@]}" ubuntu:22.04 bash /repo/paper/run_owner.sh "$@"
fi

# ---- container side ----
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ffmpeg python3 python3-pip python3-venv git curl unzip ca-certificates >/dev/null
git config --global --add safe.directory /repo
cd /repo
FFV="$(ffmpeg -version | head -1)"
echo "== $FFV =="
case "$FFV" in *" 4.4.2"*) ;; *) echo "expected FFmpeg 4.4.2, got: $FFV" >&2; exit 1 ;; esac
python3 -m venv /venv
/venv/bin/pip install -q --upgrade pip
# Dependencies only (pyproject.toml pins); the repo runs from its checkout, so no build/ or egg-info appears in the tree.
/venv/bin/pip install -q 'numpy>=1.24,<3' 'scipy>=1.10,<2' reedsolo==1.7.0 'cryptography>=42,<52'
export PYTHONDONTWRITEBYTECODE=1
PY=/venv/bin/python
RES=/repo/paper/results
OUT=/out
ran=()

refuse_existing() { [ -e "$1" ] && { echo "refusing to overwrite $1" >&2; exit 1; } || true; }
[ "$WANT_CORPUS" = 1 ] && refuse_existing "$RES/e2-robustness-corpus"
[ "$WANT_YT" = 1 ] && refuse_existing "$RES/youtube-survival.json"
[ "$WANT_MUX" = 1 ] && refuse_existing "$RES/mux-showcase.json"
RUN="$OUT/run-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$RUN"

if [ "$WANT_CORPUS" = 1 ] || [ "$WANT_YT_KIT" = 1 ]; then
  echo "== downloading the two licensed sources (checked against pinned sha256 by corpus.py) =="
  SRC="$OUT/sources"; mkdir -p "$SRC"
  if [ ! -f "$SRC/big_buck_bunny_720p_h264.mov" ]; then
    curl -fL -o "$SRC/bbb.zip" https://download.blender.org/peach/bigbuckbunny_movies/big_buck_bunny_720p_h264.mov.zip
    unzip -o -q "$SRC/bbb.zip" big_buck_bunny_720p_h264.mov -d "$SRC"
  fi
  [ -f "$SRC/tears_of_steel_720p.mov" ] || \
    curl -fL -o "$SRC/tears_of_steel_720p.mov" https://download.blender.org/demo/movies/ToS/tears_of_steel_720p.mov
  echo "== preparing corpus =="
  $PY scripts/corpus.py --manifest scripts/corpus.json \
    --source big-buck-bunny="$SRC/big_buck_bunny_720p_h264.mov" \
    --source tears-of-steel="$SRC/tears_of_steel_720p.mov" \
    --output "$RUN/corpus" --timeout 180
fi

if [ "$WANT_CORPUS" = 1 ]; then
  echo "== E2 on the corpus =="
  $PY scripts/benchmark.py --corpus "$RUN/corpus/manifest.json" --output "$RUN/e2-robustness-corpus"
  ran+=("e2-robustness-corpus/")
fi

if [ "$WANT_YT_KIT" = 1 ]; then
  echo "== building YouTube upload kit (includes the corpus clips) =="
  $PY scripts/provider_survival.py make --output "$OUT/youtube-kit" --corpus "$RUN/corpus/manifest.json"
  echo "Upload $OUT/youtube-kit/upload/*.mp4 as Unlisted, download the 720p files from Studio, then:"
  echo "  YT_DOWNLOADS=/abs/dir OUT=$OUT paper/run_owner.sh --youtube"
fi

if [ "$WANT_YT" = 1 ]; then
  [ -d "$OUT/youtube-kit" ] || { echo "no kit at $OUT/youtube-kit; run --youtube-kit first (same OUT)" >&2; exit 1; }
  echo "== YouTube survival check =="
  $PY scripts/provider_survival.py check --kit "$OUT/youtube-kit" --downloads /yt-downloads \
    --report "$RUN/youtube-survival.json"
  ran+=("youtube-survival.json")
fi

if [ "$WANT_MUX" = 1 ]; then
  echo "== Mux showcase =="
  $PY examples/showcase/run.py --provider mux --output "$RUN/mux-showcase.json"
  ran+=("mux-showcase.json")
fi

for name in "${ran[@]}"; do
  cp -r "$RUN/$name" "$RES/$name"
  echo "== copied $name -> paper/results/$name =="
done
[ -n "${HOST_UID:-}" ] && chown -R "$HOST_UID:$HOST_GID" "$RES" "$OUT" 2>/dev/null || true
echo "== done. ran: ${ran[*]:-kit only}. Review, then git add paper/results && git commit =="
