#!/usr/bin/env bash
# Starts the simulator: sim host and viewer in one terminal, Ctrl+C stops both.
#
#   apps/sim-host/scripts/sim.sh                  # real dog core from the working tree, webcam 0
#   apps/sim-host/scripts/sim.sh --webcam 1       # the Mac's own camera (an iPhone nearby takes 0)
#   apps/sim-host/scripts/sim.sh --webcam -1      # no webcam: no gestures, voice still works
#   apps/sim-host/scripts/sim.sh --ref my-branch  # core unchanged from a git ref
#   apps/sim-host/scripts/sim.sh --no-core        # just the robot, you drive it yourself
#   apps/sim-host/scripts/sim.sh --rebuild        # rebuild the core environment even if unchanged
#
# The core needs ML libraries (mediapipe, ultralytics, vosk, OpenCV) the root workspace does not
# install, so it runs from its own environment, .venv-core. From the working tree the core is
# installed editable: code changes take effect on the next start without a rebuild, only changed
# dependencies (pyproject.toml, uv.lock in apps/robot) rebuild it. With --ref the core is copied
# from the ref and rebuilt whenever the ref moves.
set -euo pipefail

ref='' webcam=0 core=1 rebuild=0
while [ $# -gt 0 ]; do
  case $1 in
    --webcam) webcam=${2:?--webcam needs a camera number}; shift 2 ;;
    --ref) ref=${2:?--ref needs a branch or commit}; shift 2 ;;
    --no-core) core=0; shift ;;
    --rebuild) rebuild=1; shift ;;
    -h | --help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
done

root=$(git rev-parse --show-toplevel)
cd "$root"

# What the core environment is built from; a change means a rebuild.
core_stamp() {
  if [ -n "$ref" ]; then
    git rev-parse "$ref^{commit}"
  else
    # Only what decides the dependencies: the code itself is installed editable.
    git ls-files -z -co --exclude-standard -- 'apps/robot/*pyproject.toml' 'apps/robot/*uv.lock' \
      | xargs -0 shasum 2>/dev/null || true
  fi
  shasum apps/sim-host/scripts/sim.sh apps/sim-host/pyproject.toml
}

build_core() {
  rm -rf .core
  if [ -n "$ref" ]; then
    mkdir .core
    # The whole folder: the core packages refer to each other as a uv workspace.
    # Where the core lives on that ref: apps/robot since 2026-11-20, packages before.
    src=packages
    if git cat-file -e "$ref:apps/robot/dog-core" 2>/dev/null; then src=apps/robot; fi
    git archive "$ref" "$src" | tar -x -C .core
    pkgs=(".core/$src/dog-core" ".core/$src/dog-perception" ".core/$src/dog-recorder")
  else
    # Editable: the environment runs the core straight from the working tree.
    pkgs=(-e apps/robot/dog-core -e apps/robot/dog-perception -e apps/robot/dog-recorder)
  fi
  uv venv -q --allow-existing --python 3.12 .venv-core
  py=.venv-core/bin/python
  # The core's own packages first, so the stub dog-core of this branch never gets in.
  uv pip install -q --python "$py" --reinstall-package dog-core --reinstall-package dog-perception \
    --reinstall-package dog-recorder \
    "${pkgs[@]}" \
    -e packages/dog-protocol "mujoco>=4.0.1" "websockets>=17.3" ncnn # ncnn: YOLO model format
  uv pip install -q --python "$py" --no-deps -e apps/sim-host
}

if [ "$core" = 1 ]; then
  if [ -n "$ref" ]; then git fetch -q origin 2>/dev/null || true; fi
  stamp=$(core_stamp | shasum | cut -d' ' -f1)
  if [ "$rebuild" = 1 ] || [ ! -x .venv-core/bin/dog-sim ] \
    || [ "$(cat .venv-core/.stamp 2>/dev/null)" != "$stamp" ]; then
    echo "Core changed, building .venv-core from ${ref:-the working tree} (takes a minute)"
    rm -f .venv-core/.stamp
    build_core
    echo "$stamp" >.venv-core/.stamp
  fi
  sim=(.venv-core/bin/dog-sim --core --webcam "$webcam")
else
  sim=(uv run dog-sim)
fi

if [ ! -d apps/dog-simulator/node_modules ]; then npm --prefix apps/dog-simulator install; fi

trap 'trap - EXIT; kill $(jobs -p) 2>/dev/null; wait' EXIT INT TERM
"${sim[@]}" &
sim_pid=$!
(cd apps/dog-simulator && exec node_modules/.bin/vite --open) &
# The sim host is the main process: when it ends, the viewer goes too.
wait "$sim_pid"
