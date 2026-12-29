#!/usr/bin/env bash
# Host-side provisioner of the ubuntu_vzct guest (snapshots.yaml `provision`; called by common/build_image.sh as
# `provision_guest.sh --port P`):
#   VZCT_TASKS_JSON=<private tasks.json> scripts/vm_prep/vzct/provision_guest.sh --port 5210 [--slicer-tarball FILE] \
#       [--smoke] [--no-tasks] [--no-scrub]
#  1. 3D Slicer ${SLICER_VERSION} at /opt/Slicer/Slicer, unless present: OSWorld-Science radiology/slicer_setup.py (the
#     ubuntu_radiology pattern: apt deps, tarball, /opt/Slicer symlink, slicer.desktop) + radiology/slicer_firstrun.sh;
#  2. the instrument: vzct_setup.py (vzct-bench, service, accounts, commands, checks, optional smoke, free-space scrub).
# Other arguments go to vzct_setup.py; the build_image.sh wrapper passes them through VZCT_SETUP_ARGS. The private
# task list is an input of the build, never a file of the runner repository.
set -euo pipefail
PORT=5210
EXTRA=()
HERE=$(cd "$(dirname "$0")" && pwd)
# shellcheck disable=SC1091
. "$HERE/pins.sh"
TARBALL=${SLICER_TARBALL:-}
while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT=$2; shift 2;;
    --slicer-tarball) TARBALL=$2; shift 2;;
    *) EXTRA+=("$1"); shift;;
  esac
done
# The OSWorld-Science checkout: this directory staged as OSWorld-Science/scripts/vm_prep/vzct, or a sibling of the
# vzct-bench checkout (deploy/osworld/runner/scripts/vm_prep/vzct); OSCI_ROOT overrides.
if [ -n "${OSCI_ROOT:-}" ]; then OSCI=$OSCI_ROOT
elif [ -d "$HERE/../../../src/osworld_science" ]; then OSCI=$(cd "$HERE/../../.." && pwd)
else echo "cannot locate OSWorld-Science checkout; set OSCI_ROOT" >&2; exit 1; fi
export OSCI_ROOT=$OSCI
RAD="$OSCI/scripts/vm_prep/radiology"
PY="uv --directory $OSCI run python"

has() { curl -s -X POST "http://localhost:$PORT/execute" -H 'Content-Type: application/json' --max-time 60 \
  -d "{\"command\":[\"bash\",\"-lc\",\"$1\"]}" | python3 -c 'import json,sys; print((json.load(sys.stdin).get("output") or "").strip())' 2>/dev/null; }

if [ -z "$(has "readlink -f /opt/Slicer 2>/dev/null | grep Slicer-${SLICER_VERSION}-linux-amd64")" ]; then
  if [ -n "$TARBALL" ]; then
    if [ -n "${SLICER_SHA256:-}" ]; then
      echo "${SLICER_SHA256}  ${TARBALL}" | sha256sum -c - || { echo "Slicer tarball sha256 mismatch" >&2; exit 1; }
    fi
    $PY "$RAD/slicer_setup.py" --port "$PORT" --tarball "$TARBALL" || true
  else
    $PY "$RAD/slicer_setup.py" --port "$PORT" || true
  fi
  # slicer.org/download?stability=release may ship a newer patch (e.g. 5.12.4 while radiology/slicer_setup.py pins 5.12.3).
  # Normalize /opt/Slicer, ownership, icon, and /usr/local/bin symlinks to the extracted Slicer-${SLICER_VERSION}-linux-amd64.
  SLICER_FIX="set -e
    DIR=/opt/Slicer-${SLICER_VERSION}-linux-amd64
    if [ ! -d \"\$DIR\" ]; then
      DIR=\$(ls -d /opt/Slicer-*-linux-amd64 2>/dev/null | sort -V | tail -1)
    fi
    test -n \"\$DIR\" && test -x \"\$DIR/Slicer\"
    echo password | sudo -S ln -sfn \"\$DIR\" /opt/Slicer
    echo password | sudo -S ln -sf /opt/Slicer/Slicer /usr/local/bin/Slicer
    echo password | sudo -S ln -sf /opt/Slicer/Slicer /usr/local/bin/slicer
    echo password | sudo -S chown -R user:user \"\$DIR\"
    rm -f /home/user/slicer.tar.gz"
  curl -s -X POST "http://localhost:$PORT/execute" -H 'Content-Type: application/json' --max-time 120 \
    -d "{\"command\":[\"bash\",\"-lc\",$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$SLICER_FIX")]}" >/dev/null
  $PY "$OSCI/scripts/vm_prep/common/guest_run.py" slicer_firstrun "$RAD/slicer_firstrun.sh" --port "$PORT" --minutes 10
else
  echo "3D Slicer ${SLICER_VERSION} present"
fi

# shellcheck disable=SC2086
exec $PY "$HERE/vzct_setup.py" --port "$PORT" ${EXTRA[@]+"${EXTRA[@]}"} ${VZCT_SETUP_ARGS:-}
