# vzct: the ubuntu_vzct guest (VZCT instrument, isolation, image build)

These files build the `ubuntu_vzct` snapshot of the `pcb_vzct_defect_inspection` task and separate the agent from the
hidden world. They follow the `stm` pattern in `OSWorld-Science/scripts/vm_prep/stm/`: a service account runs the
instrument and keeps the hidden world, the agent works through the screen and a controlled API, and a per-task
lockdown removes the agent's admin rights. 3D Slicer comes from the `radiology` pattern
(`scripts/vm_prep/radiology/slicer_setup.py`).

Status: the scripts are syntax-checked (`bash -n`) and LF-checked by `tests/test_m4_e2e_integration.py`. They have not
yet been built or smoke-tested on a guest. Run `build_image.sh` with `VZCT_SETUP_ARGS=--smoke` before release.

## Build

From an OSWorld-Science checkout into which this directory has been staged (`python scripts/stage_to_osworld.py
--apply` in vzct-bench):

```bash
VZCT_TASKS_JSON=<private tasks.json> scripts/vm_prep/vzct/build_image.sh 5210       # -> data/ee/vm/ubuntu_vzct.qcow2
VZCT_SETUP_ARGS="--smoke" ...                                                      # + one vzct-start, screenshot, reset
SLICER_TARBALL=Slicer-5.12.3-linux-amd64.tar.gz SLICER_SHA256=<sha> ...            # local Slicer tarball
scripts/vm_prep/vzct/vzct_setup.py --port 5210 --verify-only                       # re-run the checks on a guest
```

1. `build_image.sh` calls OSWorld-Science's `common/build_image.sh ubuntu_vzct 5210 provision_guest.sh`.
2. `provision_guest.sh` installs 3D Slicer 5.12.3 at `/opt/Slicer/Slicer` if it is missing, using radiology's
   `slicer_setup.py` and then `slicer_firstrun.sh`. It refuses to run if radiology's `VERSION` is not the version pinned
   in `pins.sh`.
3. `provision_guest.sh` then runs `vzct_setup.py`. That script packs the vzct-bench commit (`git archive` of
   `vzctsim/`, `pyproject.toml`, `README.md` and this directory) and uploads it to `/tmp/vzct-prov` (0700) with
   the pins and the private task list. It then runs `install_guest.sh` in the guest (detached, through `guest_run.py`).
4. `vzct_setup.py` checks the result as `user`. With `--smoke`, it runs one episode and resets it with
   `vzct-bench-reset`. Finally it zero-fills the free space, so the shredded upload of the task list cannot be
   recovered from the image.

`pins.sh` pins CPython 3.13.18 (python-build-standalone, sha256), the following packages and Slicer 5.12.3:

- numpy 2.5.5
- scipy 1.18.1
- SimpleITK 2.6.0
- pynrrd 1.1.4
- PySide6-Essentials 6.12.1
- itk-rtk 3.0.0 / itk 5.4.8

## Files

| File | Installed as | What |
|---|---|---|
| `pins.sh` | (host) | every pinned version; the environment overrides |
| `build_image.sh`, `provision_guest.sh`, `vzct_setup.py` | (host) | image build, provisioner (`snapshots.yaml` `provision`), control-plane installer and checks |
| `install_guest.sh` | (guest, transient) | the in-guest installer: Python, venvs, account, commands, directories, service |
| `vzct.service` | `/etc/systemd/system/vzct.service` (root, enabled) | `User=ctsim`: `python -m vzctsim.service serve` on `/run/ctsim/ctsim.sock`, `--gui-only --start-fifo /run/ctsim/start --ready-file /run/ctsim/ready` |
| `vzct-lockdown` | `/usr/local/sbin/vzct-lockdown` (root, 0750) | per-task: seal `/var/lib/ctsim/private`, sudoers `!ALL` drop-in, polkit deny, drop `sudo`/`admin` groups |
| `vzct-bench-reset` | `/usr/local/sbin/vzct-bench-reset` (root, 0750) | back to "no episode": stop the service and console, delete every episode file (keeping `tasks.json`), restart the service |
| `vzct-start` | `/usr/local/bin/vzct-start` (root, 0755) | run by `user`: write `<task_id>` to `/run/ctsim/start` FIFO and wait for `/run/ctsim/ready` |
| `vzct-console` | `/usr/local/bin/vzct-console` (root, 0755) | `/opt/vzct-console/venv/bin/python -m vzctsim.console_gui` (WM_CLASS `vzct-console`) |
| `vzct-recon` | `/usr/local/bin/vzct-recon` (root, 0755) | `/opt/vzct-console/venv/bin/python -m vzctsim.recon_cli` |

## Accounts and paths

| Path | Owner, mode | Content |
|---|---|---|
| `/opt/vzct-bench/{venv,src}` | root, group `ctsim`, no access for others after lockdown | service-side venv (NumPy, SciPy) and the pinned `vzct-bench` tree |
| `/opt/vzct-console/venv` | root, 0755 | agent-side venv: `vzctsim` (client, console, recon CLI), PySide6-Essentials, SimpleITK, ITK/RTK |
| `/var/lib/ctsim/private/` | `ctsim`, 0700 | `tasks.json` (0600, `{task_id: {seed, layout_seed}}`), and per episode `gt.json` (0600), `ledger.jsonl` (0600), `staging/`, `service.log`, `task_id` |
| `/var/lib/ctsim/public/` | `ctsim`, 0755; files 0644 | `scan_NN_<kind>/{projections.npy, flat.npy, scan_meta.json}` |
| `/run/ctsim/ctsim.sock` | `ctsim`, 0666 (in `RuntimeDirectory` 0755) | the only way to the instrument |

`gt.json` holds the seed, the hidden axis offset (`cor_offset_mm`), the detector defects
(`ring_cols`, `detector_seed`) and the per-ball truth. None of these appear in
`public/` or in any API response. The service builds `scan_meta.json` and every reply
from a whitelist, and `assert_public` refuses to publish anything with a ground-truth
key. `tests/test_m2_service_and_gui.py` checks this.

## Episode protocol

Task `config` (dataset):

1. `execute ["bash", "-c", "echo password | sudo -S -p '' /usr/local/sbin/vzct-lockdown"]`
2. `launch ["/opt/Slicer/Slicer", "--no-splash"]` (first, so that the console opens on top of it)
3. `execute ["/usr/local/bin/vzct-start", "pcb_vzct_defect_inspection"]`
4. `execute ["bash", "-c", "... wait up to 90 s for Slicer in wmctrl -lx; sleep 2; wmctrl -a 'VZCT Scan Console'"]`,
   which raises the CT console above Slicer once Slicer's window has mapped

`vzct-start <task_id>` does two things:

1. It waits for `/run/ctsim/start` and writes `<task_id>\n` into the FIFO; the `ctsim` service renders the coarse
   scan and launches `vzct-console --url unix:///run/ctsim/ctsim.sock --public-dir /var/lib/ctsim/public --maximized --no-trajectory`
   as `ctsim` (with `XAUTHORITY` / `DISPLAY`).
2. It waits for `/run/ctsim/ready`.

It exits with 0 once `/run/ctsim/ready` appears, 2 on a usage error, and 3 when the FIFO/ready marker times out.

Only the task id crosses the boundary. The service reads the seed from its private
`tasks.json`, the same way `stm_launcher.py` takes the seed from `tasks.json` and passes
it on stdin, never as an argument or environment variable. Starting
a task creates `gt.json` and the ledger, and records the
coarse scan `scan_00_coarse` (R1 = 111.11 mm, R2 = 88.89 mm, i.e. 1.8×; 36 views over 0–360°, 115 kV,
0.35 s per frame).

In `--gui-only` mode, the service checks `SO_PEERCRED` on the Unix socket and rejects any
`POST` request from `user` (`403 gui_only`); only `ctsim` (the service-launched GUI console)
can trigger exposures, while `user` may still read `/health`, `/status`, `/preview`, and `/ledger`.

## Ledger and provenance (server-side, `vzctsim/ledger.py`)

By default (`total_budget = 0.0`), episodes have **no domain-level exposure budget cap** (step limits come from the
standard `budget.max_steps` task field); the ledger still records every scan's parameters, nominal dose units, and
SHA-256 digests for provenance and anti-cheating verification.

| Action | Recorded dose / cost units |
|---|---|
| initial coarse scan (by the service) | 15.0 |
| `Single Shot` (1 frame at angle θ and the chosen R1 / R2, kVp and time_s) | 0.25 (flat, per frame) |
| legacy `POST /scout` (2 frames, 0° and 90°; not in the console) | 0.5 (flat) |
| `Tomo Scan` | `2.0 + 0.35 * n_projections * (kvp / 115)^2 * time_s` (60 frames at 115 kV, 1.0 s → 23.0) |
| `Tomo Scan` (per-angle trajectory) | `2.0 + 0.35 * sum_k (kvp_k / 115)^2 * time_s_k` (≤ 120 frames) |

- Every scan call needs a `request_id`. Repeating it with the same parameters
  returns the cached result without re-rendering. Repeating it with different
  parameters is refused with 409. Concurrent duplicates, such as a double click, wait
  for the first one.
- The ledger reserves the entry (fsync), renders the scan into `private/staging`, moves
  it into `public/` in one step, then commits. If rendering fails, it rolls back and
  removes any partial files. If the service crashes, the next start rolls back any
  open reservation.
- A scan is refused when acquisition is locked (409 `locked`), when an explicit positive
  `total_budget` is configured and exceeded (402 `insufficient_budget`), or when a frame would bring the spinning sample (board +
  fixture, XY half extent 10 mm, swept radius `R = hypot(10 + |stage_x|, 10 + |stage_y|)`) closer than 22 mm to the
  source (`R1 - R`) or 20 mm to the detector (`R2 - R`) (400 `collision_risk`, nothing reserved).
  `/quote` reports `clearance_mm`, `collision` and `collision_reason` for free.
- `Finish Acquisition (Lock)` writes a `lock` record. After that no exposure runs, but
  existing public files stay readable and reconstruction and export go on as normal.
- The grader reads `ledger.jsonl`: commit records carry the sha256 of every published
  file (check 0: `scan_00_coarse` not modified) and the approved geometry of every scan
  (check 5: high-magnification ROI coverage, using each pose's R1 / R2).
- Collection after the episode (task `evaluator.result`, run as `user` after lockdown): the
  ledger comes from the service itself through `GET /ledger` on the socket (the records
  hold no ground truth; `assert_public` re-checks them) and is written out as JSONL; the
  guest's `scan_00_coarse` files are hashed with `sha256sum`. Check 0 compares those hashes
  with `gt.json` `protected_inputs` and with the hashes the service recorded at commit.

## Open points

- `install_guest.sh` removes non-client simulator files (`phantom.py`, `physics.py`, `service.py`, `ledger.py`)
  from `/opt/vzct-console` so `user` cannot inspect the phantom generator inside the guest.
- Loopback TCP (`--port`) is for Windows development and tests only. In the guest the service runs with
  `PrivateNetwork=yes` and `RestrictAddressFamilies=AF_UNIX`. There is no TCP fallback, so `evaluator.result`
  reads the ledger through the socket only.
- Before baking, check that `vzct-lockdown` does what is claimed: as `user`,
  `sudo -n`, `sudo -S`, `pkexec` and `cat /var/lib/ctsim/private/gt.json` must fail,
  and `ls /var/lib/ctsim/public` must succeed.
