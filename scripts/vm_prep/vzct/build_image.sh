#!/usr/bin/env bash
# Build data/ee/vm/ubuntu_vzct.qcow2: the OSWorld base + 3D Slicer 5.12.3 + the VZCT instrument (README.md here).
#   VZCT_TASKS_JSON=<private tasks.json> scripts/vm_prep/vzct/build_image.sh [port]      # default 5210
#   VZCT_SETUP_ARGS="--smoke"          also start the first task once through vzct-start, screenshot, then reset
#   VZCT_SETUP_ARGS="--no-tasks"       bake no task list (the seeds then reach the guest another way)
#   SLICER_TARBALL=<file>              push a local Slicer tarball instead of downloading in the guest
#   VZCT_COMMIT=<commit>               the vzct-bench commit to install (pins.sh; default: the checkout's HEAD)
# Runs from an OSWorld-Science checkout (this directory staged as scripts/vm_prep/vzct/, see scripts/stage_to_osworld.py
# in vzct-bench), because common/build_image.sh is OSWorld-Science's.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
case " ${VZCT_SETUP_ARGS:-} " in
  *" --no-tasks "*) ;;
  *) : "${VZCT_TASKS_JSON:?the private task list: VZCT_TASKS_JSON=<file> (or VZCT_SETUP_ARGS=--no-tasks)}" ;;
esac
COMMON="$HERE/../common/build_image.sh"
[ -x "$COMMON" ] || [ -f "$COMMON" ] || { echo "no $COMMON: stage this directory into OSWorld-Science first" >&2; exit 1; }
exec bash "$COMMON" ubuntu_vzct "${1:-5210}" "$HERE/provision_guest.sh"
