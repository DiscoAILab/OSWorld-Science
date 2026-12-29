#!/usr/bin/env python3
"""Provision the ubuntu_vzct guest through the control plane (the host side of provision_guest.sh).

    VZCT_TASKS_JSON=<private tasks.json> scripts/vm_prep/vzct/vzct_setup.py --port 5210 [--smoke] [--no-scrub]
    scripts/vm_prep/vzct/vzct_setup.py --port 5210 --verify-only

Packs the pinned vzct-bench commit (``git archive`` of vzctsim/, pyproject.toml, README.md and this directory),
uploads it with the pins and the private task list to /tmp/vzct-prov, and runs install_guest.sh detached
(OSWorld-Science common/guest_run.py: the control plane's /execute times out after ~120 s). Then:

  * checks, as the agent's account, what that account sees: the commands are installed, the service is active and
    listening, the private directory and the service venv are closed, the public directory is readable, the console
    venv imports the console, Qt, SimpleITK, pynrrd and RTK, 3D Slicer is /opt/Slicer/Slicer at the pinned version,
    and no episode has started;
  * with --smoke, starts the first task as the agent would (vzct-start), takes a screenshot, prints the console's
    WM_CLASS and the published scans, and resets the instrument (vzct-bench-reset), because an image must be baked
    from a guest that has not run a task;
  * overwrites the free space with zeros (unless --no-scrub), so that the deleted upload of the task list leaves
    no readable blocks in the baked image.

3D Slicer itself is installed by provision_guest.sh (OSWorld-Science scripts/vm_prep/radiology/slicer_setup.py) before
this script runs. Seeds are never printed: the task list is read for its shape only.

Paths: the OSWorld-Science checkout (guest client, guest_run.py) is found from this file's location when it is staged
under OSWorld-Science/scripts/vm_prep/vzct/, otherwise next to the vzct-bench checkout; ``OSCI_ROOT`` overrides. The
vzct-bench checkout is found from this file's location in it; ``VZCT_BENCH_ROOT`` overrides.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
PIN_NAMES = ("VZCT_COMMIT", "PY_RELEASE", "PY_VERSION", "PY_SHA256", "PY_URL", "NUMPY_PIN", "SCIPY_PIN", "SITK_PIN",
             "PYNRRD_PIN", "PYSIDE_PIN", "RTK_PIN", "SLICER_VERSION", "AGENT_USER", "SVC_USER")
TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
PROV = "/tmp/vzct-prov"
# what goes into /opt/vzct-bench/src
ARCHIVE_PATHS = ("vzctsim", "pyproject.toml", "README.md", "deploy/osworld/runner/scripts/vm_prep/vzct")
GUEST_FILES = ("install_guest.sh", "vzct-start", "vzct-bench-reset", "vzct-lockdown", "vzct-console", "vzct-recon",
               "vzct.service")


def osci_root() -> pathlib.Path:
    if os.environ.get("OSCI_ROOT"):
        return pathlib.Path(os.environ["OSCI_ROOT"]).resolve()
    staged = HERE.parents[2]                       # OSWorld-Science/scripts/vm_prep/vzct -> OSWorld-Science
    if (staged / "src" / "osworld_science").is_dir():
        return staged
    return vzct_root().parent / "OSWorld-Science"


def vzct_root() -> pathlib.Path:
    if os.environ.get("VZCT_BENCH_ROOT"):
        return pathlib.Path(os.environ["VZCT_BENCH_ROOT"]).resolve()
    # vzct-bench/deploy/osworld/runner/scripts/vm_prep/vzct -> vzct-bench
    root = HERE.parents[5] if len(HERE.parents) > 5 else HERE
    if not (root / "vzctsim").is_dir():
        raise SystemExit("cannot find the vzct-bench checkout; set VZCT_BENCH_ROOT")
    return root


def _parse_pins_python(pins_path: pathlib.Path) -> dict[str, str]:
    """Pure-Python fallback for parsing pins.sh on Windows hosts without POSIX bash."""
    env = dict(os.environ)
    for raw in pins_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        m = re.fullmatch(r"\$\{" + re.escape(key) + r":-(.*)\}", val.strip())
        default = m.group(1) if m else val.strip().strip('"').strip("'")
        default = re.sub(r"\$\{([A-Za-z0-9_]+)\}", lambda g: env.get(g.group(1), ""), default)
        env.setdefault(key, default)
    return {k: env.get(k, "") for k in PIN_NAMES}


def load_pins() -> dict[str, str]:
    """The pins of pins.sh, with the caller's environment taking precedence (as the shell file itself does)."""
    pins_path = HERE / "pins.sh"
    if os.name == "nt":
        pins = _parse_pins_python(pins_path)
    else:
        script = 'set -a; . "$1"; set +a; for n in "${@:2}"; do printf "%s=%s\\0" "$n" "${!n}"; done'
        out = subprocess.run([shutil.which("bash") or "bash", "-c", script, "_", str(pins_path), *PIN_NAMES],
                             capture_output=True, check=True).stdout
        pins = dict(item.split("=", 1) for item in out.decode().split("\0") if item)
    if not re.fullmatch(r"[0-9a-f]{64}", pins["PY_SHA256"]):
        raise SystemExit("PY_SHA256 is not a sha256 (pins.sh)")
    return pins


def check_tasks(path: pathlib.Path) -> list[str]:
    """The task ids of the private list; its shape is checked, its seeds are never printed."""
    tasks = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(tasks, dict) or not tasks:
        raise SystemExit("the task list must be a non-empty {task_id: {seed, layout_seed, ...}} object")
    allowed = {"seed", "layout_seed", "total_budget", "grid_n", "sample",
               "pitch_mm", "board_size_mm", "board_thickness_mm", "pad_thickness_mm",
               "micro_only", "crack_mode", "all_pass", "qfn_mode", "borderline_vf", "mar_pass",
               "interfacial_voids", "ball_truncation", "void_shape", "interfacial_cap_voids",
               "irregular_voids", "subres_micro_voids", "scanner_overrides"}

    def nonneg_int(v) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v >= 0

    for tid, e in tasks.items():
        ok = (TASK_ID.fullmatch(tid) and isinstance(e, dict) and "seed" in e and set(e) <= allowed
              and nonneg_int(e["seed"]) and (e.get("layout_seed") is None or nonneg_int(e["layout_seed"])))
        if not ok:
            raise SystemExit(f"task {tid!r} is malformed (need a non-negative integer seed; keys {sorted(allowed)})")
    return sorted(tasks)


def resolve_commit(root: pathlib.Path, commit: str) -> str:
    return subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", f"{commit or 'HEAD'}^{{commit}}"],
                          capture_output=True, text=True, check=True).stdout.strip()


def pack_source(root: pathlib.Path, commit: str, out: pathlib.Path) -> None:
    subprocess.run(["git", "-C", str(root), "archive", "--format=tar.gz", "-o", str(out), commit, *ARCHIVE_PATHS],
                   check=True)


def install_env(pins: dict[str, str]) -> str:
    """The pins as a sourceable file for install_guest.sh."""
    return "".join(f"export {k}={json.dumps(v)}\n".replace("$", "\\$") for k, v in pins.items())


def run(guest, command: str, timeout: int = 120) -> tuple[int, str]:
    r = guest.execute(["bash", "-lc", command], timeout)
    return int(r.get("returncode", -1)), ((r.get("output") or "") + (r.get("error") or "")).strip()


def checks(slicer_version: str) -> list[tuple[str, str]]:
    """(name, command) pairs that must succeed as the agent's account in a freshly provisioned guest."""
    return [
        ("the commands are installed",
         "test -x /usr/local/bin/vzct-start && test -x /usr/local/bin/vzct-console && test -x /usr/local/bin/vzct-recon"),
        ("vzct-lockdown and vzct-bench-reset are root-only (0750)",
         'test "$(stat -c %a /usr/local/sbin/vzct-lockdown)" = 750 && '
         'test "$(stat -c %a /usr/local/sbin/vzct-bench-reset)" = 750'),
        ("the service account exists and cannot log in", "getent passwd ctsim | grep -q nologin"),
        ("vzct.service is enabled and active", "systemctl is-enabled --quiet vzct && systemctl is-active --quiet vzct"),
        ("the socket exists, answers GET, and refuses user POST (GUI-only acquisition)",
         "test -S /run/ctsim/ctsim.sock && test -p /run/ctsim/start && "
         "curl -sS --max-time 10 --unix-socket /run/ctsim/ctsim.sock http://localhost/health | grep -q ctsim && "
         "curl -sS --max-time 5 --unix-socket /run/ctsim/ctsim.sock -H 'Content-Type: application/json' "
         "-d '{}' http://localhost/single_shot | grep -q gui_only"),
        ("the private directory cannot be read", "! ls /var/lib/ctsim/private >/dev/null 2>&1"),
        ("the task list cannot be read", "! cat /var/lib/ctsim/private/tasks.json >/dev/null 2>&1"),
        ("the service venv cannot be read", "! ls /opt/vzct-bench/venv >/dev/null 2>&1"),
        ("the public directory can be read but not written",
         "ls /var/lib/ctsim/public >/dev/null && ! touch /var/lib/ctsim/public/.probe 2>/dev/null"),
        ("the console venv imports the console, Qt, SimpleITK, pynrrd and RTK",
         "/opt/vzct-console/venv/bin/python -c 'import vzctsim.console_gui, vzctsim.recon_cli, PySide6, SimpleITK, "
         "nrrd; from vzctsim.recon import rtk_available; assert rtk_available()'"),
        (f"3D Slicer {slicer_version} is /opt/Slicer/Slicer",
         f"test -x /opt/Slicer/Slicer && readlink -f /opt/Slicer | grep -q 'Slicer-{slicer_version}-linux-amd64'"
         " && command -v slicer"),
        ("no episode has started",
         "test -z \"$(ls -A /var/lib/ctsim/public)\" && ! test -e /run/ctsim/ready && ! pgrep -f 'vzctsim[.]console_gui'"),
    ]


def verify(guest, slicer_version: str) -> bool:
    good = True
    for name, cmd in checks(slicer_version):
        rc, out = run(guest, cmd, 90)
        print(f"  [{'ok' if rc == 0 else 'FAIL'}] {name}" + ("" if rc == 0 else f"  ({out[-200:]})"))
        good &= rc == 0
    return good


def smoke(guest, task_id: str, shot: pathlib.Path, pw: str) -> bool:
    print(f"smoke test: vzct-start {task_id} as the agent's account")
    rc, out = run(guest, f"DISPLAY=:0 /usr/local/bin/vzct-start {task_id}", 120)
    print(f"  vzct-start exit {rc}: {out[-300:]}")
    png = guest.screenshot()
    if png:
        shot.write_bytes(png)
        print(f"  screenshot: {shot} ({len(png)} bytes)")
    print("  windows (wmctrl -lx):", guest.windows().strip().replace("\n", " | ")[:600])
    _, files = run(guest, "ls -la /var/lib/ctsim/public /var/lib/ctsim/public/scan_00_coarse 2>&1 | tail -n +2")
    print("  public:\n" + "\n".join("    " + ln for ln in files.splitlines()))
    rc_l, ledger = run(guest, "curl -sS --unix-socket /run/ctsim/ctsim.sock http://localhost/ledger | "
                              "python3 -c 'import json,sys; print(len(json.load(sys.stdin)[\"records\"]))'")
    print(f"  ledger records over the socket: {ledger}")
    rc3, out3 = run(guest, f"echo {pw} | sudo -S -p '' /usr/local/sbin/vzct-bench-reset", 120)
    print(f"  reset: exit {rc3} {out3[-120:]}")
    return rc == 0 and rc_l == 0 and rc3 == 0 and bool(png)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=5210)
    ap.add_argument("--tasks-json", default=os.environ.get("VZCT_TASKS_JSON"))
    ap.add_argument("--no-tasks", action="store_true",
                    help="bake no task list into the image (a seed in an image file is readable by whoever holds it)")
    ap.add_argument("--verify-only", action="store_true", help="only run the checks of a provisioned guest")
    ap.add_argument("--smoke", action="store_true", help="start the first task once through vzct-start, then reset")
    ap.add_argument("--no-scrub", action="store_true", help="do not overwrite the free space with zeros")
    ap.add_argument("--minutes", type=float, default=40)
    ap.add_argument("--screenshot", default="vzct_smoke.png")
    a = ap.parse_args()
    pins = load_pins()
    pw = os.environ.get("SUDO_PASSWORD", "password")

    root = osci_root()
    sys.path.insert(0, str(root / "src"))
    sys.path.insert(0, str(root / "scripts" / "vm_prep" / "common"))
    import guest_run                                   # noqa: E402  (OSWorld-Science common/guest_run.py)
    from osworld_science.guest.client import Guest     # noqa: E402

    guest = Guest(a.port)
    if not guest.alive(require_display=False):
        raise SystemExit(f"no guest on :{a.port}")
    if a.verify_only:
        ok = verify(guest, pins["SLICER_VERSION"])
        print("RESULT:", "ok" if ok else "FAILED")
        return 0 if ok else 1

    if a.no_tasks and a.smoke:
        raise SystemExit("--smoke needs a task list")
    if not a.tasks_json and not a.no_tasks:
        raise SystemExit("give the private task list: VZCT_TASKS_JSON=<file> or --tasks-json (or --no-tasks)")
    tasks_path = pathlib.Path(a.tasks_json) if a.tasks_json and not a.no_tasks else None
    ids = check_tasks(tasks_path) if tasks_path else []
    src_root = vzct_root()
    commit = resolve_commit(src_root, pins["VZCT_COMMIT"])
    pins["VZCT_RESOLVED_COMMIT"] = commit

    run(guest, f"rm -rf {PROV}; mkdir -p -m 700 {PROV}")
    with tempfile.TemporaryDirectory() as td:
        env_file = pathlib.Path(td) / "install.env"
        env_file.write_text(install_env(pins), encoding="utf-8", newline="\n")
        guest.upload(env_file, f"{PROV}/install.env")
        tgz = pathlib.Path(td) / "vzct-src.tar.gz"
        pack_source(src_root, commit, tgz)
        guest.upload(tgz, f"{PROV}/vzct-src.tar.gz")
    if tasks_path:
        guest.upload(tasks_path, f"{PROV}/tasks.json")
    run(guest, f"chmod 600 {PROV}/*")
    print(f"installing vzct-bench {commit[:12]} ({len(ids)} tasks baked; the list is not printed)")
    rc = guest_run.run(guest, "vzct_install", HERE / "install_guest.sh", a.minutes)
    run(guest, f"echo {pw} | sudo -S -p '' rm -rf {PROV}")
    if rc != 0:
        return rc
    ok = verify(guest, pins["SLICER_VERSION"])
    if a.smoke:
        ok &= smoke(guest, ids[0], pathlib.Path(a.screenshot), pw)
        ok &= verify(guest, pins["SLICER_VERSION"])
    if not a.no_scrub:
        print("overwriting free space with zeros (the deleted upload of the task list must not be recoverable)")
        fill = ("avail=$(df --output=avail -B1M / | tail -1 | tr -d ' '); "
                f"echo {pw} | sudo -S dd if=/dev/zero of=/zero.fill bs=1M count=$((avail-1024)) status=none || true; "
                f"sync; echo {pw} | sudo -S rm -f /zero.fill; sync")
        script = pathlib.Path(tempfile.gettempdir()) / "vzct_scrub.sh"
        script.write_text("#!/bin/bash\n" + fill + "\n", encoding="utf-8", newline="\n")
        ok &= guest_run.run(guest, "vzct_scrub", script, a.minutes) == 0
        script.unlink(missing_ok=True)
    print("RESULT:", "ok" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
