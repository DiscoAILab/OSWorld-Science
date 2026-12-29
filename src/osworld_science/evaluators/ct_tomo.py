"""OSWorld-Science evaluators of VZCT-Bench (variable-zoom cone-beam CT, ``ee`` domain).

Seven checks (6 on non-BGA tasks, 7 on BGA tasks), ``fn(submission_dir, params, gt, ctx) -> (score in [0, 1], detail)``:

====  ===========================  ======  ==================================================
idx   evaluator                    weight  what
====  ===========================  ======  ==================================================
0     ``ct_ledger_and_inputs``     0.00    gate: valid server ledger (``require_coarse: false``
                                           for empty-history cold start)
1     ``ct_recon_fidelity``        0.20    final_recon.nii.gz vs hidden truth in world (LPS)
                                           coordinates: band-pass structure, void contrast,
                                           micro-void contrast, solder/substrate/edge interlocks
2     ``ct_void_segmentation``     0.40    void_mask.seg.nrrd: macro per-ball void Dice over
                                           void-bearing balls, envelope Dice, micro-void recall,
                                           solid-ball and inter-ball (dark bridge) false positives
3     ``ct_quantitative_report``   0.20    report.json == segmentation volumes, then per-ball
                                           void fraction and ``failed`` vs hidden truth
4     ``ct_slicer_mrml_integrity`` 0.00    required: scene.mrml (real Slicer GUI structure,
                                           SegmentationStorage attrs, seg.nrrd header keys,
                                           session log & timestamps)
5     ``ct_active_roi_coverage``   0.00    required: a committed full-circle (>= 36 views) scan
                                           covers every void-bearing target (server ledger)
6     ``ct_pore_localization``     0.20    (BGA tasks) 3D connected-cavity micro-void recall,
                                           precision (incl. solid-ball FP), and LPS centroid error
====  ===========================  ======  ==================================================

Coordinates: the hidden world (``vzctsim.phantom``) is the ITK physical **LPS** frame in mm.
NIfTI volumes are read with SimpleITK (which converts the file's RAS qform/sform to LPS);
``.seg.nrrd`` files may declare ``space: left-posterior-superior`` or
``right-anterior-superior``, any axis order/permutation, a cropped extent and one or more
layers (Slicer writes overlapping segments, such as ``Voids`` inside ``SolderEnvelope``,
into separate layers).  Everything is compared in world coordinates, never in voxel index.

Registration: with ``osworld_science`` importable (installed or on ``PYTHONPATH``), the six names go into its registry; on its own the module keeps
them in :data:`LOCAL_REGISTRY` (and :func:`register` / :func:`get` work the same way).
The hidden world is regenerated from ``gt.json`` (seed, layout seed, grid) with
:mod:`vzctsim`, and checked against the per-ball truth stored in ``gt.json``.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable

try:
    import numpy as np
except ImportError:  # pragma: no cover - allow registry load without optional CT deps
    np = None  # type: ignore[assignment]

EVAL_VERSION = "vzct.ct_tomo/1"
FAIL_VF_THRESHOLD = 0.25
DELIVERABLES = ("final_recon.nii.gz", "void_mask.seg.nrrd", "scene.mrml", "report.json")
MAX_VOXELS = 96_000_000  # refuse absurd volumes instead of exhausting the grader's memory
MAX_MRML_BYTES = 8 << 20

# ---------------------------------------------------------------------------
# Registry (OSWorld-Science when importable, local fallback otherwise)
# ---------------------------------------------------------------------------
Evaluator = Callable[[Path, dict, dict, Any], "tuple[float, dict]"]
LOCAL_REGISTRY: dict[str, Evaluator] = {}
try:  # pragma: no cover - depends on the environment
    from osworld_science.evaluators import registry as _osci_registry
except Exception:  # noqa: BLE001 - standalone use (no OSWorld-Science on the path)
    _osci_registry = None


def _same_source(a: Any, b: Any) -> bool:
    """Same evaluator function from this file: imported twice, or once from a staged copy of it.

    ``scripts/stage_to_osworld.py --apply`` copies this file to
    ``OSWorld-Science/src/osworld_science/evaluators/ct_tomo.py``; loading the repo copy by
    path afterwards must replace (not clash with) the staged copy's registrations.
    """
    ca, cb = getattr(a, "__code__", None), getattr(b, "__code__", None)
    if ca is None or cb is None or a.__name__ != b.__name__:
        return False
    return ca.co_filename == cb.co_filename or Path(ca.co_filename).name == Path(cb.co_filename).name == "ct_tomo.py"


def register(name: str) -> Callable[[Evaluator], Evaluator]:
    """Register in OSWorld-Science's registry if available, always in :data:`LOCAL_REGISTRY`.

    Importing this file twice under different module names (by path and through the
    ``osworld_science.evaluators`` entry point) re-registers the same functions; that is
    allowed, a clash with another package's evaluator of the same name is not.
    """

    def deco(fn: Evaluator) -> Evaluator:
        LOCAL_REGISTRY[name] = fn
        if _osci_registry is not None:
            reg = _osci_registry.REGISTRY
            if name in reg and reg[name] is not fn and _same_source(reg[name], fn):
                reg[name] = fn
            else:
                _osci_registry.register(name)(fn)
        return fn

    return deco


def get(name: str) -> Evaluator | None:
    return LOCAL_REGISTRY.get(name)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _vzctsim():
    try:
        from osworld_science.evaluators._vzct import phantom, spec
    except ImportError:
        vzct_dir = str(Path(__file__).resolve().parent)
        if vzct_dir not in sys.path:
            sys.path.insert(0, vzct_dir)
        from _vzct import phantom, spec  # type: ignore[import-not-found]
    return phantom, spec, spec


def _ramp(x: float, lo: float, hi: float) -> float:
    """0 at ``lo``, 1 at ``hi`` (linear; ``hi < lo`` gives a descending ramp)."""
    if not np.isfinite(x):
        return 0.0
    if hi == lo:
        return float(x >= hi)
    return float(np.clip((x - lo) / (hi - lo), 0.0, 1.0))


def _r(x: Any, nd: int = 4) -> Any:
    if isinstance(x, (float, np.floating)):
        return round(float(x), nd) if np.isfinite(x) else None
    if isinstance(x, dict):
        return {k: _r(v, nd) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_r(v, nd) for v in x]
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, np.bool_):
        return bool(x)
    return x


def _fail(failures: list[dict], field: str, detail: str) -> None:
    failures.append({"field": field, "detail": detail})


def _detail(failures: list[dict], **kw: Any) -> dict:
    return {"version": EVAL_VERSION, "failures": failures, "n_failures": len(failures), **_r(kw)}


def _file(submission: Path, params: dict, key: str, default: str) -> Path:
    name = str(params.get(key, default))
    p = (Path(submission) / name).resolve()
    if Path(submission).resolve() not in p.parents and p != Path(submission).resolve():
        raise ValueError(f"{key} {name!r} escapes the submission directory")
    return p


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# World-coordinate grids
# ---------------------------------------------------------------------------
class Grid:
    """A 3D array ``arr[i0, i1, i2]`` with ``world_LPS = A @ (i0, i1, i2, 1)`` (mm)."""

    def __init__(self, arr: np.ndarray, affine: np.ndarray):
        if arr.ndim != 3:
            raise ValueError(f"expected a 3D array, got shape {arr.shape}")
        self.arr = arr
        self.A = np.asarray(affine, dtype=np.float64)
        M = self.A[:3, :3]
        if not np.all(np.isfinite(self.A)) or abs(np.linalg.det(M)) < 1e-15:
            raise ValueError("degenerate or non-finite voxel-to-world matrix")
        self.Ainv = np.linalg.inv(self.A)

    @property
    def shape(self) -> tuple[int, int, int]:
        return tuple(int(s) for s in self.arr.shape)

    @property
    def spacing(self) -> np.ndarray:
        return np.linalg.norm(self.A[:3, :3], axis=0)

    @property
    def voxel_volume(self) -> float:
        return float(abs(np.linalg.det(self.A[:3, :3])))

    def world(self, idx: np.ndarray) -> np.ndarray:
        idx = np.asarray(idx, dtype=np.float64)
        return idx @ self.A[:3, :3].T + self.A[:3, 3]

    def index_float(self, pts: np.ndarray) -> np.ndarray:
        pts = np.asarray(pts, dtype=np.float64)
        return pts @ self.Ainv[:3, :3].T + self.Ainv[:3, 3]

    def sample(self, pts: np.ndarray, fill: Any = 0) -> np.ndarray:
        """Nearest-neighbour samples at world points ``(..., 3)`` (``fill`` outside the extent)."""
        f = self.index_float(pts)
        i = np.rint(f).astype(np.int64)
        n = np.array(self.arr.shape)
        ok = np.all((i >= 0) & (i < n), axis=-1)
        out = np.full(f.shape[:-1], fill, dtype=self.arr.dtype)
        ii = i[ok]
        out[ok] = self.arr[ii[:, 0], ii[:, 1], ii[:, 2]]
        return out

    def contains_box(self, lo: np.ndarray, hi: np.ndarray, tol_vox: float = 0.0) -> bool:
        """Is the world box ``[lo, hi]`` inside the extent spanned by the voxel centres?"""
        corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])])
        f = self.index_float(corners)
        return bool(np.all(f >= -0.5 - tol_vox) and np.all(f <= np.array(self.arr.shape) - 0.5 + tol_vox))

    def crop(self, lo: np.ndarray, hi: np.ndarray):
        """Sub-array covering the world box and the world coordinates of its voxel centres."""
        corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])])
        f = self.index_float(corners)
        n = np.array(self.arr.shape)
        a = np.clip(np.floor(f.min(0)).astype(int), 0, n)
        b = np.clip(np.ceil(f.max(0)).astype(int) + 1, 0, n)
        if np.any(b <= a):
            return None, None
        sub = self.arr[a[0]:b[0], a[1]:b[1], a[2]:b[2]]
        I = np.stack(np.meshgrid(*[np.arange(a[k], b[k]) for k in range(3)], indexing="ij"), axis=-1)
        return sub, self.world(I)

    def nonzero_world(self, mask: np.ndarray | None = None, chunk: int = 2_000_000) -> np.ndarray:
        idx = np.argwhere(self.arr if mask is None else mask)
        if len(idx) == 0:
            return np.zeros((0, 3))
        return np.concatenate([self.world(idx[k:k + chunk]) for k in range(0, len(idx), chunk)])


def load_volume(path: str | Path) -> Grid:
    """A scalar NIfTI/NRRD/MHA volume as a :class:`Grid` in LPS (SimpleITK handles RAS files)."""
    import SimpleITK as sitk

    img = sitk.ReadImage(str(path))
    if img.GetDimension() != 3 or img.GetNumberOfComponentsPerPixel() != 1:
        raise ValueError(f"{Path(path).name}: need a 3D scalar image, got dim {img.GetDimension()} "
                         f"with {img.GetNumberOfComponentsPerPixel()} components")
    if int(np.prod(img.GetSize())) > MAX_VOXELS:
        raise ValueError(f"{Path(path).name}: {img.GetSize()} voxels exceed the grader limit")
    arr = np.transpose(sitk.GetArrayFromImage(img).astype(np.float32, copy=False), (2, 1, 0))
    D = np.array(img.GetDirection(), dtype=np.float64).reshape(3, 3)
    A = np.eye(4)
    A[:3, :3] = D * np.array(img.GetSpacing())[None, :]
    A[:3, 3] = img.GetOrigin()
    return Grid(arr, A)


_LPS_SPACES = {"left-posterior-superior", "lps"}
_RAS_SPACES = {"right-anterior-superior", "ras"}
_SEG_ALIASES = {"solderenvelope": "SolderEnvelope", "voids": "Voids"}


def _canon(name: str) -> str | None:
    key = re.sub(r"[^a-z0-9]", "", str(name).lower())
    return _SEG_ALIASES.get(key)


_SEG_CACHE: dict[tuple, dict] = {}


def load_segmentation(path: str | Path) -> dict:
    """Read a Slicer ``.seg.nrrd`` (single- or multi-layer, any axis order, LPS or RAS).

    Returns ``{"segments": {"SolderEnvelope": Grid(bool), "Voids": Grid(bool)}, "space": ...,
    "n_layers": ..., "names": [...]}``.  Segment ``k`` is ``layer[SegmentK_Layer] ==
    SegmentK_LabelValue``; it is matched to ``SolderEnvelope`` / ``Voids`` by name (or ID).
    """
    import nrrd

    path = Path(path)
    st = path.stat()
    key = (str(path.resolve()), st.st_size, st.st_mtime_ns)
    if key in _SEG_CACHE:
        return _SEG_CACHE[key]
    hdr = nrrd.read_header(str(path))
    sizes = [int(s) for s in hdr["sizes"]]
    if int(np.prod(sizes)) > MAX_VOXELS:
        raise ValueError(f"{path.name}: {sizes} voxels exceed the grader limit")
    data, hdr = nrrd.read(str(path), index_order="F")
    if "space directions" not in hdr or "space origin" not in hdr:
        raise ValueError(f"{path.name}: needs 'space directions' and 'space origin'")
    sd = np.asarray(hdr["space directions"], dtype=np.float64)
    spatial = [i for i in range(sd.shape[0]) if np.all(np.isfinite(sd[i]))]
    other = [i for i in range(data.ndim) if i not in spatial]
    if len(spatial) != 3 or len(other) > 1:
        raise ValueError(f"{path.name}: need 3 spatial axes (+ at most one layer axis), got dimension {data.ndim}")
    if other:
        data = np.moveaxis(data, other[0], 0)
    else:
        data = data[None]
    space = str(hdr.get("space", "left-posterior-superior")).strip().lower()
    M = sd[spatial].T.copy()  # columns: world step of each spatial array axis
    origin = np.asarray(hdr["space origin"], dtype=np.float64).copy()
    if space in _RAS_SPACES:
        flip = np.diag([-1.0, -1.0, 1.0])
        M, origin = flip @ M, flip @ origin
    elif space not in _LPS_SPACES:
        raise ValueError(f"{path.name}: unsupported space {space!r} (use LPS or RAS)")
    A = np.eye(4)
    A[:3, :3] = M
    A[:3, 3] = origin
    meta: dict[int, dict[str, str]] = {}
    for k, v in hdr.items():
        m = re.fullmatch(r"Segment(\d+)_(\w+)", str(k))
        if m:
            meta.setdefault(int(m.group(1)), {})[m.group(2)] = str(v)
    if not meta:
        raise ValueError(f"{path.name}: no Segment<N>_* fields (not a Slicer segmentation)")
    segs: dict[str, Grid] = {}
    names = []
    for k in sorted(meta):
        f = meta[k]
        names.append(f.get("Name", f.get("ID", f"Segment{k}")))
        canon = _canon(f.get("Name", "")) or _canon(f.get("ID", ""))
        if canon is None:
            continue
        if canon in segs:
            raise ValueError(f"{path.name}: more than one {canon} segment")
        layer = int(f.get("Layer", 0) or 0)
        label = int(float(f.get("LabelValue", 1) or 1))
        if not 0 <= layer < data.shape[0]:
            raise ValueError(f"{path.name}: {canon} refers to missing layer {layer}")
        segs[canon] = Grid(data[layer] == label, A)
    out = {"segments": segs, "space": space, "n_layers": int(data.shape[0]), "names": names,
           "spacing": np.linalg.norm(M, axis=0), "affine": A, "shape": data.shape[1:]}
    _SEG_CACHE.clear()
    _SEG_CACHE[key] = out
    return out


# ---------------------------------------------------------------------------
# Hidden world
# ---------------------------------------------------------------------------
_PH_CACHE: dict[tuple, Any] = {}


def episode_phantom(gt: dict):
    """Regenerate the episode's phantom from ``gt.json`` and verify it against the stored truth."""
    phantom_mod, _, _ = _vzctsim()
    pkw = dict(gt.get("phantom_kwargs") or {})
    key = (int(gt["seed"]), int(gt["layout_seed"]), int(gt.get("grid_n", 4)), tuple(sorted(pkw.items())))
    if key not in _PH_CACHE:
        sample_kind = pkw.pop("sample", "bga")
        if sample_kind == "qfn":
            ph = phantom_mod.generate_qfn_phantom(key[0], layout_seed=key[1], **pkw)
        elif sample_kind == "cupillar":
            ph = phantom_mod.generate_cupillar_phantom(key[0], layout_seed=key[1], **pkw)
        elif sample_kind == "via":
            ph = phantom_mod.generate_via_phantom(key[0], layout_seed=key[1], **pkw)
        elif sample_kind == "mar_porosity":
            ph = phantom_mod.generate_mar_porosity_phantom(key[0], layout_seed=key[1], **pkw)
        else:
            ph = phantom_mod.generate_pcb_bga_phantom(key[0], grid_n=key[2], layout_seed=key[1], **pkw)
        stored = {b["name"]: b for b in gt["balls"]}
        for m in ph.ground_truth_metrics():
            s = stored.get(m["name"])
            if (s is None or s["category"] != m["category"]
                    or not np.allclose(s["center_mm"], m["center_mm"], atol=1e-9)
                    or abs(s["void_fraction"] - m["void_fraction"]) > 1e-9):
                raise RuntimeError(f"vzctsim regenerates a different world for ball {m['name']}: "
                                   "the grader's vzctsim does not match the one that wrote gt.json")
        _PH_CACHE[key] = ph
    return _PH_CACHE[key]


def nominal_centers(gt: dict) -> dict[str, np.ndarray]:
    """True ball centres (mm, LPS) from ``gt['balls']`` when present, else the unrotated grid."""
    if gt.get("balls"):
        return {b["name"]: np.asarray(b["center_mm"], dtype=np.float64) for b in gt["balls"]}
    n = int(gt.get("grid_n", gt.get("phantom", {}).get("grid_n", 4)))
    pitch = float(gt.get("phantom", {}).get("pitch_mm", 0.8))
    half = 0.5 * (n - 1) * pitch
    return {f"{'ABCDEFGH'[r]}{c + 1}": np.array([-half + c * pitch, half - r * pitch, 0.0])
            for r in range(n) for c in range(n)}


def _inside_ellipsoid(prim, pts: np.ndarray, delta: float = 0.0, min_frac: float = 0.0) -> np.ndarray:
    """Inside test of an ellipsoid whose semi-axes are grown by ``delta`` mm (shrunk if negative)."""
    semi = np.asarray(prim.semi_axes, dtype=np.float64)
    semi = np.maximum(semi + delta, np.maximum(min_frac * semi, 1e-6))
    q = ((pts - np.asarray(prim.center)) @ np.asarray(prim.rotation)) / semi
    return np.einsum("...i,...i->...", q, q) <= 1.0


def _ball_parts(ph, b):
    return ph.primitives[b.primitive_index], [ph.primitives[i] for i in b.void_indices]


def _mu_table() -> dict[int, float]:
    _, physics, _ = _vzctsim()
    mu = physics.DEFAULT_SPECTRUM.mu_ref()
    return {0: 0.0, 1: mu["fr4"], 2: mu["cu"], 3: mu["sn"]}


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------
def read_ledger(path: Path) -> list[dict]:
    """Ledger records from ``ledger.jsonl`` or from the ``GET /ledger`` JSON (``{"records": [...]}``)."""
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError("empty ledger")
    if text.startswith("{") and "\n" not in text.split("}", 1)[0]:
        try:
            obj = json.loads(text)
            if isinstance(obj, dict) and isinstance(obj.get("records"), list):
                return obj["records"]
        except json.JSONDecodeError:
            pass
    recs = []
    lines = [ln for ln in text.splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        try:
            recs.append(json.loads(ln))
        except json.JSONDecodeError:
            if i == len(lines) - 1:  # torn final line, as the service itself tolerates
                break
            raise ValueError(f"unparseable ledger line {i + 1}") from None
    return recs


def replay_ledger(recs: list[dict]) -> dict:
    """Rebuild budget state from raw records (the same semantics as :class:`vzctsim.ledger.Ledger`)."""
    st = {"total_budget": None, "locked": False, "txns": {}, "errors": [], "order": []}
    last_seq = -1
    for r in recs:
        ev = r.get("event")
        seq = r.get("seq")
        if not isinstance(seq, int) or seq <= last_seq:
            st["errors"].append(f"non-monotonic seq {seq!r} after {last_seq}")
        else:
            last_seq = seq
        if ev == "init":
            if st["total_budget"] is not None:
                st["errors"].append("second init record")
            st["total_budget"] = float(r["total_budget"])
        elif ev == "reserve":
            if r.get("txn") in st["txns"]:
                st["errors"].append(f"duplicate txn {r.get('txn')}")
            st["txns"][r["txn"]] = {"scan_id": r["scan_id"], "kind": r["kind"], "params": r["params"],
                                     "cost": float(r["cost"]), "state": "pending", "files": {}, "response": None,
                                     "params_hash": r.get("params_hash")}
            st["order"].append(r["txn"])
        elif ev in ("commit", "rollback"):
            t = st["txns"].get(r.get("txn"))
            if t is None:
                st["errors"].append(f"{ev} of unknown txn {r.get('txn')}")
                continue
            if t["state"] != "pending":
                st["errors"].append(f"{ev} of a {t['state']} txn {t['scan_id']}")
                continue
            if ev == "commit":
                t["state"] = "committed"
                t["files"] = dict(r.get("files") or {})
                t["response"] = r.get("response")
                if abs(float(r.get("cost", t["cost"])) - t["cost"]) > 1e-9:
                    st["errors"].append(f"commit cost of {t['scan_id']} differs from its reservation")
            else:
                t["state"] = "rolled_back"
        elif ev == "lock":
            st["locked"] = True
        else:
            st["errors"].append(f"unknown event {ev!r}")
    committed = [st["txns"][t] for t in st["order"] if st["txns"][t]["state"] == "committed"]
    st["committed"] = committed
    st["spent"] = round(sum(t["cost"] for t in committed), 6)
    st["pending"] = round(sum(t["cost"] for t in st["txns"].values() if t["state"] == "pending"), 6)
    return st


def _fov_geometry(zoom: float, sod_mm: float | None = None, odd_mm: float | None = None) -> dict:
    """Source-axis / source-detector distances and always-in-view radius of one pose.

    ``sod_mm`` + ``odd_mm`` (R1, R2) when the request gave them, else the legacy ``zoom_m`` at the
    scanner's fixed SDD."""
    _, physics, _ = _vzctsim()
    sc = physics.ScannerConfig()
    if sod_mm is not None and odd_mm is not None:
        sod, sdd = float(sod_mm), float(sod_mm) + float(odd_mm)
    else:
        sod, sdd = sc.sod_mm(zoom), sc.sdd_mm
    half_u = 0.5 * sc.det_cols * sc.det_pitch_mm
    half_v = 0.5 * sc.det_rows * sc.det_pitch_mm
    return {"sod": sod, "sdd": sdd, "r_fov": sod * math.sin(math.atan(half_u / sdd)), "half_v": half_v}


def ball_covered(center: np.ndarray, radius: float, params: dict, cor: float, margin: float = 0.0) -> tuple[bool, dict]:
    """Is the whole ball inside the volume seen at *every* view of a full-circle scan?

    Laterally the always-visible region is the inscribed cylinder of radius ``r_fov`` about
    the lab central ray; the object rotates about the true axis at lab ``x = cor``, so a
    point at distance ``rho`` from the axis stays in view iff ``rho + |cor| <= r_fov``.
    Vertically the cone at depth ``y`` covers ``|z| <= half_v (sod + y) / sdd``; the worst
    case over a rotation is ``y = -(rho + |cor|)``.
    """
    g = _fov_geometry(float(params["zoom_m"]), params.get("sod_mm"), params.get("odd_mm"))
    p = np.asarray(center, dtype=np.float64) + np.asarray(params["stage_mm"], dtype=np.float64)
    rho = float(np.hypot(p[0], p[1]))
    lat = rho + radius + abs(cor) + margin
    zmax = abs(p[2]) + radius + margin
    z_cover = g["half_v"] * (g["sod"] - lat) / g["sdd"]
    ok = lat <= g["r_fov"] and zmax <= z_cover
    return ok, {"rho_mm": rho, "needed_mm": lat, "r_fov_mm": g["r_fov"], "z_needed_mm": zmax, "z_cover_mm": z_cover}


# ===========================================================================
# 0. Gate: protected coarse scan + server ledger
# ===========================================================================
def _parse_sha256_listing(text: str) -> dict[str, str]:
    out = {}
    for ln in text.splitlines():
        m = re.match(r"^\\?([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", ln.strip())
        if m:
            out[PurePosixPath(m.group(2).replace("\\", "/")).name] = m.group(1).lower()
    return out


@register("ct_ledger_and_inputs")
def ct_ledger_and_inputs(submission: Path, params: dict, gt: dict, ctx: Any = None) -> tuple[float, dict]:
    """Gate (check 0): coarse scan untouched and a valid server ledger.

    ``params``: ``ledger`` (default ``ledger.jsonl``), ``hashes`` (``sha256sum`` listing of the
    guest's ``scan_00_coarse``, default ``scan_00_coarse.sha256``).
    """
    _, _, service = _vzctsim()
    failures: list[dict] = []
    info: dict[str, Any] = {}
    sub = Path(submission)
    require_coarse = bool(params.get("require_coarse", True))
    hp = _file(sub, params, "hashes", "scan_00_coarse.sha256")
    lp = _file(sub, params, "ledger", "ledger.jsonl")
    protected = {PurePosixPath(k).name: v.lower() for k, v in (gt.get("protected_inputs") or {}).items()}
    listing: dict[str, str] = {}
    if require_coarse:
        if not protected:
            _fail(failures, "gt", "gt.json has no protected_inputs hashes")
        if not hp.is_file():
            _fail(failures, "scan_00_coarse", f"{hp.name} was not collected")
        else:
            listing = _parse_sha256_listing(hp.read_text(encoding="utf-8", errors="replace"))
            for name, want in protected.items():
                got = listing.get(name)
                if got != want:
                    _fail(failures, f"scan_00_coarse/{name}", f"sha256 {got} != protected {want[:12]}...")
    if not lp.is_file():
        _fail(failures, "ledger", f"{lp.name} was not collected")
        return 0.0, _detail(failures, **info)
    try:
        st = replay_ledger(read_ledger(lp))
    except (ValueError, KeyError, TypeError) as e:
        _fail(failures, "ledger", f"unreadable: {e}")
        return 0.0, _detail(failures, **info)
    for e in st["errors"]:
        _fail(failures, "ledger", e)
    total = st["total_budget"]
    want_total = float(gt.get("total_budget", service.TOTAL_BUDGET))
    if total is None:
        _fail(failures, "ledger", "no init record")
    elif abs(total - want_total) > 1e-9:
        _fail(failures, "ledger.total_budget", f"{total} != episode budget {want_total}")
    elif want_total > 0:
        if st["spent"] > total + 1e-6:
            _fail(failures, "ledger.budget", f"spent {st['spent']:.3f} > total {total:.3f}")
        if st["spent"] + st["pending"] > total + 1e-6:
            _fail(failures, "ledger.budget", f"spent + reserved {st['spent'] + st['pending']:.3f} > total {total:.3f}")
    committed = st["committed"]
    if not committed:
        _fail(failures, "ledger", "no committed scans in ledger")
    elif require_coarse and (committed[0]["scan_id"] != "scan_00_coarse" or committed[0]["kind"] != "coarse"):
        _fail(failures, "ledger", "the first committed scan is not scan_00_coarse")
    ids = [t["scan_id"] for t in committed]
    if len(ids) != len(set(ids)):
        _fail(failures, "ledger", "a scan id is committed twice")
    for t in committed:
        sid, kind, p = t["scan_id"], t["kind"], t["params"]
        try:
            if kind == "coarse":
                want_p = service.COARSE_PARAMS
                if set(p) != set(want_p) or not all(
                        np.allclose(np.asarray(p[k], dtype=float), np.asarray(v, dtype=float), atol=1e-9)
                        for k, v in want_p.items()):
                    _fail(failures, sid, "coarse scan parameters differ from the instrument's")
                want_cost = service.COARSE_COST
            else:
                canon = service.validate_params(kind, dict(p))
                if any(canon[k] != p[k] for k in canon):
                    _fail(failures, sid, "parameters outside the instrument's validated form")
                want_cost = service.quote(kind, canon)
        except Exception as e:  # noqa: BLE001 - LedgerError, KeyError ...
            _fail(failures, sid, f"invalid {kind} parameters: {e}")
            continue
        if abs(t["cost"] - want_cost) > 1e-6:
            _fail(failures, sid, f"cost {t['cost']} != price {want_cost}")
        if not t["files"]:
            _fail(failures, sid, "committed without file hashes")
    if committed and committed[0]["scan_id"] == "scan_00_coarse":
        files = committed[0]["files"]
        for name, want in protected.items():
            if files.get(name) != want:
                _fail(failures, f"ledger.scan_00_coarse/{name}", "ledger hash != protected hash")
        for name, h in files.items():
            if listing and listing.get(name) != h:
                _fail(failures, f"scan_00_coarse/{name}", "guest file hash != hash recorded by the service at commit")
    info.update(total_budget=total, spent=st["spent"], reserved=st["pending"], locked=st["locked"],
                n_committed=len(committed), scans=[f"{t['scan_id']}({t['cost']:g})" for t in committed])
    return (1.0 if not failures else 0.0), _detail(failures, **info)


# ===========================================================================
# 1. Reconstruction fidelity
# ===========================================================================
RECON_DEFAULTS = {
    "file": "final_recon.nii.gz",
    "min_voxel_mm": 0.004,
    "max_voxel_mm": 0.05,
    "bandpass_sigmas_mm": [0.012, 0.045],
    # Calibrated on the blind reference (7 seeds: corr >= 0.88, void >= 0.95, micro >= 0.93,
    # edge >= 0.94) against the coarse-only ablation (corr <= 0.76, micro <= 0.76, edge <= 0.89).
    "corr": [0.50, 0.78],
    "void_contrast": [0.60, 0.82],
    "micro_contrast": [0.25, 0.42],
    "edge": [0.55, 0.85],
    "flatness": [0.70, 0.84],
    "mar_streak": [0.18, 0.08],
    "solder_level_rel_mu": [0.40, 1.30],
    "substrate_rel": [0.05, 0.45],
    "substrate_depth_mm": 0.15,
    "edge_step_mm": 0.025,
    "min_resolvable_r_mm": 0.035,
}


def _ball_crop_labels(ph, grid: Grid, center: np.ndarray, half: float):
    sub, W = grid.crop(center - half, center + half)
    if sub is None:
        return None, None, None
    lab = ph.material_label_at(W)
    return sub, W, lab


@register("ct_recon_fidelity")
def ct_recon_fidelity(submission: Path, params: dict, gt: dict, ctx: Any = None) -> tuple[float, dict]:
    """Check 1: the submitted reconstruction against the hidden world, in world coordinates."""
    from scipy import ndimage as ndi

    P = {**RECON_DEFAULTS, **(params or {})}
    failures: list[dict] = []
    path = _file(Path(submission), P, "file", RECON_DEFAULTS["file"])
    if not path.is_file():
        _fail(failures, "final_recon", f"{path.name} missing")
        return 0.0, _detail(failures)
    try:
        grid = load_volume(path)
    except Exception as e:  # noqa: BLE001
        _fail(failures, "final_recon", f"unreadable: {e}")
        return 0.0, _detail(failures)
    sp = grid.spacing
    info: dict[str, Any] = {"spacing_mm": sp.tolist(), "shape": list(grid.shape)}
    if sp.max() > P["max_voxel_mm"] + 1e-6 or sp.min() < P["min_voxel_mm"] - 1e-6:
        _fail(failures, "final_recon.spacing", f"voxel size {sp.round(4).tolist()} outside "
                                               f"[{P['min_voxel_mm']}, {P['max_voxel_mm']}] mm")
        return 0.0, _detail(failures, **info)
    vol = grid.arr
    if not np.isfinite(vol).all():
        _fail(failures, "final_recon", "non-finite voxels")
        return 0.0, _detail(failures, **info)

    ph = episode_phantom(gt)
    mu = _mu_table()
    d = float(max(sp.max(), 0.01))  # one voxel (>= 10 um) of distance from every interface
    void_balls = [b for b in ph.balls if b.category != "solid"]
    inside = {}
    for b in ph.balls:
        prim, _ = _ball_parts(ph, b)
        if hasattr(prim, "aabb"):
            blo, bhi = prim.aabb()
            inside[b.name] = grid.contains_box(np.asarray(blo, dtype=float) - 0.03,
                                               np.asarray(bhi, dtype=float) + 0.03)
        elif hasattr(prim, "half_extents"):
            r_xy = float(np.hypot(prim.half_extents[0], prim.half_extents[1]))
            half_ext = np.array([r_xy, r_xy, float(prim.half_extents[2])], dtype=float)
            inside[b.name] = grid.contains_box(b.center - half_ext - 0.03, b.center + half_ext + 0.03)
        elif hasattr(prim, "half_height"):
            half_ext = np.array([float(prim.radius), float(prim.radius), float(prim.half_height)], dtype=float)
            inside[b.name] = grid.contains_box(b.center - half_ext - 0.03, b.center + half_ext + 0.03)
        else:
            half_ext = np.full(3, float(b.radius), dtype=float)
            inside[b.name] = grid.contains_box(b.center - half_ext - 0.03, b.center + half_ext + 0.03)
    missing = [b.name for b in void_balls if not inside[b.name]]
    if missing:
        _fail(failures, "final_recon.coverage", f"void-bearing ball(s) {missing} not fully inside the volume")
        return 0.0, _detail(failures, **info)

    zb_top = float(ph.metadata["z_board"][1])
    per_ball: dict[str, dict] = {}
    corrs, solder_levels, air_levels = [], [], []
    edge_vals, substrate_vals, flatness_vals, mar_streaks = [], [], [], []
    void_contrasts, micro_contrasts, subres_contrasts = [], [], []
    sig_vox = [np.asarray(P["bandpass_sigmas_mm"][k]) / sp for k in range(2)]
    for b in ph.balls:
        if not inside[b.name]:
            continue
        R, c = b.radius, b.center
        sub, W, lab = _ball_crop_labels(ph, grid, c, R + 0.08)
        if sub is None:
            continue
        ball, voids = _ball_parts(ph, b)
        rr = np.linalg.norm(W - c, axis=-1)
        zc = np.abs(W[..., 2] - c[2])
        in_void_grown = np.zeros(rr.shape, bool)
        for vp in voids:
            in_void_grown |= _inside_ellipsoid(vp, W, +d)
        kind = ph.metadata.get("kind", "bga")
        is_block = kind in ("qfn", "mar_porosity")
        target_mat = 2 if kind == "via" else 3
        solder_core = (~in_void_grown & (lab == target_mat) & ball.contains(W)) if (is_block or kind == "via") else ((rr <= R - d) & ~in_void_grown & (lab == 3))
        if kind == "via":
            for cp in ph.primitives:
                if cp.parent == b.primitive_index and cp.material is not None:
                    solder_core &= ~cp.contains(W)
            air = (lab == 0) & ~in_void_grown
        elif is_block:
            air = (lab == 0) & (zc <= 0.06) & ~in_void_grown
        else:
            air = (lab == 0) & (rr >= R + 1.5 * d) & (zc <= 0.6 * R) & ~in_void_grown
        if solder_core.sum() < 8 or air.sum() < 8:
            continue
        S = float(np.median(sub[solder_core]))
        A = float(np.median(sub[air]))
        step = S - A
        rec = {"category": b.category, "solder": S, "air": A}
        solder_levels.append(S)
        air_levels.append(A)
        # anti-smoothing: the surface step of the ball/block/via between 1-2 steps inside and outside
        h = float(P["edge_step_mm"])
        if is_block:
            in_b = ball.contains(W) & (zc <= 0.06)
            shell_in = (lab == target_mat) & in_b & ~ndi.binary_erosion(in_b, iterations=1)
            shell_out = (lab == 0) & (zc <= 0.06) & ~in_b & ndi.binary_dilation(in_b, iterations=2)
            out_ref = A
        elif kind == "via":
            r_xy = np.hypot(W[..., 0] - c[0], W[..., 1] - c[1])
            r_via = float(ball.radius)
            shell_in = (zc <= 0.30) & ~in_void_grown & (r_xy >= r_via - 2 * h) & (r_xy <= r_via - h) & (lab == 2)
            shell_out = (zc <= 0.30) & (r_xy >= r_via + h) & (r_xy <= r_via + 2 * h) & (lab == 1)
            out_ref = float(np.median(sub[shell_out])) if shell_out.sum() >= 8 else A
        else:
            band = (zc <= 0.5 * R) & ~in_void_grown
            shell_in = band & (rr >= R - 2 * h) & (rr <= R - h)
            shell_out = band & (rr >= R + h) & (rr <= R + 2 * h) & (lab == 0)
            out_ref = A
        step_edge = S - out_ref
        if shell_in.sum() >= 8 and shell_out.sum() >= 8 and step_edge > 0:
            e = (float(sub[shell_in].mean()) - float(sub[shell_out].mean())) / step_edge
            rec["edge"] = e
            if b.category == "solid" or not any(bb.category == "solid" and inside[bb.name] for bb in ph.balls):
                edge_vals.append(e)
        if b.category == "solid" and step > 0:
            core_f = (rr <= 0.45 * R) & (lab == 3)
            rim_f = (rr >= 0.70 * R) & (rr <= R - d) & (lab == 3) & (zc <= 0.5 * R)
            if core_f.sum() >= 8 and rim_f.sum() >= 8 and (lab[rr <= 0.45 * R] == 3).all():
                rim_lvl = float(np.median(sub[rim_f])) - A
                if rim_lvl > 0:
                    fl = (float(np.median(sub[core_f])) - A) / rim_lvl
                    rec["flatness"] = fl
                    flatness_vals.append(fl)
        if b.category != "solid" and step > 0:
            cons = []
            for vp in voids:
                core = _inside_ellipsoid(vp, W, -d, min_frac=0.5)
                if core.sum() >= 1:
                    cons.append((S - float(np.median(sub[core]))) / step)
            rec["void_contrasts"] = cons
            if cons:
                r_res = float(P["min_resolvable_r_mm"])
                v_res_min = (4.0 / 3.0) * math.pi * (r_res ** 3)
                dom_cons = [c_v for vp, c_v in zip(voids, cons) if vp.volume() >= 0.001]
                mic_cons = [c_v for vp, c_v in zip(voids, cons) if v_res_min <= vp.volume() < 0.001]
                sub_cons = [c_v for vp, c_v in zip(voids, cons) if vp.volume() < v_res_min]
                if dom_cons:
                    void_contrasts.append(float(min(dom_cons)))
                if mic_cons:
                    micro_contrasts.append(float(np.median(mic_cons)))
                if sub_cons:
                    subres_contrasts.append(float(np.median(sub_cons)))
            # band-pass structural correlation inside the ball domain
            gmap = np.vectorize(mu.get, otypes=[np.float64])(lab)
            dog_r = ndi.gaussian_filter(sub.astype(np.float64), sig_vox[0]) - ndi.gaussian_filter(sub.astype(np.float64), sig_vox[1])
            dog_g = ndi.gaussian_filter(gmap, sig_vox[0]) - ndi.gaussian_filter(gmap, sig_vox[1])
            dom = rr <= R + 0.03
            x, y = dog_r[dom], dog_g[dom]
            cc = float(np.corrcoef(x, y)[0, 1]) if x.std() > 0 and y.std() > 0 else 0.0
            rec["bandpass_corr"] = cc
            corrs.append(cc)
        # substrate below the ball (FR4 core, away from vias / traces / pads)
        if kind == "via":
            r_out = float(ball.radius)
            pad_xy = r_out + 0.25
            lo = np.array([c[0] - pad_xy, c[1] - pad_xy, zb_top - P["substrate_depth_mm"]])
            hi = np.array([c[0] + pad_xy, c[1] + pad_xy, zb_top - 0.04])
        else:
            lo = np.array([c[0] - 0.3, c[1] - 0.3, zb_top - P["substrate_depth_mm"]])
            hi = np.array([c[0] + 0.3, c[1] + 0.3, zb_top - 0.04])
        if grid.contains_box(lo, hi):
            s2, W2 = grid.crop(lo, hi)
            if s2 is not None:
                l0 = ph.material_label_at(W2)
                lu = ph.material_label_at(W2 + np.array([0, 0, d]))
                ld = ph.material_label_at(W2 - np.array([0, 0, d]))
                fr = (l0 == 1) & (lu == 1) & (ld == 1)
                if kind == "via":
                    fr &= np.hypot(W2[..., 0] - c[0], W2[..., 1] - c[1]) >= float(ball.radius) + 2.0 * h
                if fr.sum() >= 8 and step > 0:
                    rec["substrate_rel"] = (float(np.median(s2[fr])) - A) / step
                    substrate_vals.append(rec["substrate_rel"])
        if kind in ("mar_porosity", "via") and b.category != "solid" and step > 0:
            if kind == "mar_porosity":
                s_ring = (lab == 0) & (zc <= 0.10) & ~ball.contains(W)
            else:
                r_xy_m = np.hypot(W[..., 0] - c[0], W[..., 1] - c[1])
                s_ring = (lab == 1) & (zc <= 0.25) & (r_xy_m >= float(ball.radius) + 2 * h)
            if s_ring.sum() >= 16:
                rv = sub[s_ring].astype(np.float64)
                mad = 1.4826 * float(np.median(np.abs(rv - np.median(rv)))) / step
                rec["mar_streak_mad"] = mad
                mar_streaks.append(mad)
        per_ball[b.name] = rec

    if not corrs:
        _fail(failures, "final_recon", "no measurable void-bearing ball")
        return 0.0, _detail(failures, per_ball=per_ball, **info)
    S_all = float(np.median(solder_levels))
    lvl = S_all / mu[2 if ph.metadata.get("kind") == "via" else 3]
    corr = float(np.mean(corrs))
    vc = float(min(void_contrasts)) if void_contrasts else 1.0
    mc = float(min(micro_contrasts)) if micro_contrasts else 1.0
    edge = float(np.median(edge_vals)) if edge_vals else float("nan")
    flat = float(np.median(flatness_vals)) if flatness_vals else 1.0
    subs = float(np.median(substrate_vals)) if substrate_vals else float("nan")
    s_corr = _ramp(corr, *P["corr"])
    s_void = _ramp(vc, *P["void_contrast"])
    s_micro = _ramp(mc, *P["micro_contrast"])
    s_edge = _ramp(edge, *P["edge"])
    s_flat = _ramp(flat, *P["flatness"])
    mar_s = float(max(mar_streaks)) if mar_streaks else 0.0
    s_mar = _ramp(mar_s, *P["mar_streak"]) if mar_streaks else 1.0
    lo_l, hi_l = P["solder_level_rel_mu"]
    level_ok = lo_l <= lvl <= hi_l
    lo_s, hi_s = P["substrate_rel"]
    if np.isfinite(subs) and subs <= hi_s:
        s_subs = _ramp(subs, 0.02, max(lo_s, 0.08))
    else:
        s_subs = 0.0
    subs_ok = s_subs >= 1.0 - 1e-9
    if s_corr < 1:
        _fail(failures, "bandpass_corr", f"{corr:.3f} < {P['corr'][1]}")
    if s_void < 1:
        _fail(failures, "void_contrast", f"{vc:.3f} < {P['void_contrast'][1]}")
    if s_micro < 1:
        _fail(failures, "micro_contrast", f"{mc:.3f} < {P['micro_contrast'][1]} (micro-voids erased?)")
    if s_edge < 1:
        _fail(failures, "edge_sharpness", f"{edge:.3f} < {P['edge'][1]} (over-smoothed?)")
    if s_flat < 1:
        _fail(failures, "solid_flatness", f"{flat:.3f} < {P['flatness'][1]} (uncorrected BH/scatter cupping?)")
    if s_mar < 1:
        _fail(failures, "mar_streak", f"metal streak MAD {mar_s:.3f} > {P['mar_streak'][1]} (uncorrected streak artifacts?)")
    if not level_ok:
        _fail(failures, "solder_level", f"solder {S_all:.3f} mm^-1 = {lvl:.2f} x mu_Sn outside [{lo_l}, {hi_l}] "
                                        "(not linear attenuation in mm^-1?)")
    if not subs_ok:
        _fail(failures, "substrate", f"(FR4 - air)/(solder - air) = {subs} outside [{max(lo_s, 0.08)}, {hi_s}] "
                                     f"or substrate not reconstructed {P['substrate_depth_mm']} mm below the board surface")
    score = (s_corr + s_void + s_micro) / 3.0 * s_edge * s_flat * s_mar * s_subs * float(level_ok)
    return score, _detail(failures, bandpass_corr=corr, void_contrast=vc, micro_contrast=mc, edge=edge,
                          subres_micro_contrast=(float(np.median(subres_contrasts)) if subres_contrasts else None),
                          solid_flatness=flat, mar_streak_mad=mar_s, solder_level=S_all, solder_rel_mu=lvl, substrate_rel=subs,
                          subscores={"corr": s_corr, "void": s_void, "micro": s_micro, "edge": s_edge, "flat": s_flat, "substrate": s_subs},
                          per_ball=per_ball, **info)


# ===========================================================================
# 2. Void segmentation
# ===========================================================================
SEG_DEFAULTS = {
    "file": "void_mask.seg.nrrd",
    "neighbourhood_mm": 0.36,     # ball instance = sphere of this radius about its nominal centre
    "eval_step_mm": 0.01,
    # blind reference: void Dice >= 0.90, envelope >= 0.96; coarse-only ablation: <= 0.80 / 0.83
    "void_dice": [0.45, 0.65],    # macro per-ball Dice over void-bearing balls: floor, full
    "envelope_dice": [0.75, 0.86],
    "micro_recall": [0.10, 0.24],
    "micro_detect_frac": 0.30,
    "solid_fp": [0.020, 0.045],
    "bridge_fp": [0.05, 0.25],
    "min_resolvable_r_mm": 0.035,
}

_LATTICE: dict[tuple, np.ndarray] = {}


def _ball_lattice(radius: float, step: float) -> np.ndarray:
    key = (round(radius, 6), round(step, 6))
    if key not in _LATTICE:
        n = int(math.ceil(radius / step))
        g = (np.arange(-n, n + 1) * step)
        P = np.stack(np.meshgrid(g, g, g, indexing="ij"), -1).reshape(-1, 3)
        _LATTICE[key] = P[np.linalg.norm(P, axis=1) <= radius]
    return _LATTICE[key]


def _assign_balls(points: np.ndarray, centers: np.ndarray, radius: float) -> np.ndarray:
    """Index of the ball neighbourhood each point lies in (``-1``: outside every ball)."""
    out = np.full(len(points), -1, dtype=np.int64)
    for k in range(0, len(points), 1_000_000):
        p = points[k:k + 1_000_000]
        d2 = ((p[:, None, :] - centers[None, :, :]) ** 2).sum(-1)
        j = d2.argmin(1)
        ok = d2[np.arange(len(p)), j] <= radius * radius
        out[k:k + len(p)][ok] = j[ok]
    return out


def segment_volumes(seg: dict, gt: dict, radius: float) -> dict[str, dict]:
    """Per-ball ``SolderEnvelope`` / ``Voids`` volumes (voxel count x voxel volume) of a segmentation,
    and the ``Voids`` volume outside every ball neighbourhood (``"__outside__"``)."""
    names = list(nominal_centers(gt))
    C = np.stack(list(nominal_centers(gt).values()))
    out = {n: {"envelope_mm3": 0.0, "void_mm3": 0.0} for n in names}
    out["__outside__"] = {"envelope_mm3": 0.0, "void_mm3": 0.0}
    for seg_name, key in (("SolderEnvelope", "envelope_mm3"), ("Voids", "void_mm3")):
        g = seg["segments"].get(seg_name)
        if g is None:
            continue
        W = g.nonzero_world()
        if names == ["THERMAL_PAD", "LEAD_DEFECT"] and len(W):
            d_lead = np.linalg.norm(W - C[1], axis=1)
            d_pad = np.linalg.norm(W - C[0], axis=1)
            lab = np.where(d_lead <= 0.36, 1, np.where(d_pad <= radius, 0, -1))
        else:
            lab = _assign_balls(W, C, radius)
        cnt = np.bincount(lab + 1, minlength=len(names) + 1)
        out["__outside__"][key] = float(cnt[0] * g.voxel_volume)
        for j, n in enumerate(names):
            out[n][key] = float(cnt[j + 1] * g.voxel_volume)
    return out


@register("ct_void_segmentation")
def ct_void_segmentation(submission: Path, params: dict, gt: dict, ctx: Any = None) -> tuple[float, dict]:
    """Check 2: per-ball void segmentation accuracy, resampled in world coordinates."""
    from scipy import ndimage as ndi

    P = {**SEG_DEFAULTS, **(params or {})}
    failures: list[dict] = []
    path = _file(Path(submission), P, "file", SEG_DEFAULTS["file"])
    if not path.is_file():
        _fail(failures, "void_mask", f"{path.name} missing")
        return 0.0, _detail(failures)
    try:
        seg = load_segmentation(path)
    except Exception as e:  # noqa: BLE001
        _fail(failures, "void_mask", f"unreadable: {e}")
        return 0.0, _detail(failures)
    for need in ("SolderEnvelope", "Voids"):
        if need not in seg["segments"]:
            _fail(failures, "void_mask.segments", f"no {need!r} segment (found {seg['names']})")
    if failures:
        return 0.0, _detail(failures)
    env_g, void_g = seg["segments"]["SolderEnvelope"], seg["segments"]["Voids"]
    ph = episode_phantom(gt)
    nom = nominal_centers(gt)
    kind_seg = ph.metadata.get("kind", "bga")
    is_block = kind_seg in ("qfn", "mar_porosity")
    rn = 1.65 if is_block else (0.65 if kind_seg == "via" else float(P["neighbourhood_mm"]))
    h = 0.03 if is_block else (0.020 if kind_seg == "via" else float(P["eval_step_mm"]))
    if is_block:
        gxy = np.arange(-1.45, 1.45 + 1e-9, h)
        gz = np.arange(-0.18, 0.18 + 1e-9, h)
        Z, Y, X = np.meshgrid(gz, gxy, gxy, indexing="ij")
        lat_block = np.stack([X, Y, Z], axis=-1).reshape(-1, 3)
        lat_lead = _ball_lattice(0.36, float(P["eval_step_mm"]))
    else:
        lat = _ball_lattice(rn, h)
    per_ball: dict[str, dict] = {}
    void_dice, env_dice, solid_fp = [], [], {}
    pores_found, pores_total = 0, 0
    subres_found, subres_total = 0, 0
    micro_cc_penalties = []
    gt_void_total = 0.0
    for b in ph.balls:
        if is_block:
            b_lat = lat_lead if b.name == "LEAD_DEFECT" else lat_block
            b_dv = (float(P["eval_step_mm"]) ** 3) if b.name == "LEAD_DEFECT" else (h ** 3)
        else:
            b_lat = lat
            b_dv = h ** 3
        pts = nom[b.name] + b_lat
        ball, voids = _ball_parts(ph, b)
        g_env = ball.contains(pts)
        for cp in ph.primitives:
            if cp.parent == b.primitive_index and cp.material is not None:
                g_env &= ~cp.contains(pts)
        g_void = np.zeros(len(pts), bool)
        for vp in voids:
            g_void |= vp.contains(pts)
        g_void &= g_env
        p_void = void_g.sample(pts, fill=False).astype(bool)
        p_env = env_g.sample(pts, fill=False).astype(bool) | p_void
        rec: dict[str, Any] = {"category": b.category}
        if b.category == "solid":
            fp = float(p_void.sum() * b_dv / b.v_envelope_mm3)
            rec["void_fp_frac"] = fp
            solid_fp[b.name] = fp
        else:
            gt_void_total += float(g_void.sum() * b_dv)
            inter = float((g_void & p_void).sum())
            den = float(g_void.sum() + p_void.sum())
            dsc = 2 * inter / den if den else 0.0
            is_crack = (kind_seg in ("via", "cupillar")) or any(
                (max(vp.semi_axes) / max(min(vp.semi_axes), 1e-6)) >= 4.0 for vp in voids
            )
            if is_crack:
                crop_v, crop_W = void_g.crop(b.center - b.radius - 0.03, b.center + b.radius + 0.03)
                if crop_v is not None:
                    gc_env = ball.contains(crop_W)
                    for cp in ph.primitives:
                        if cp.parent == b.primitive_index and cp.material is not None:
                            gc_env &= ~cp.contains(crop_W)
                    gc = np.zeros(crop_v.shape, bool)
                    for vp in voids:
                        gc |= vp.contains(crop_W)
                    gc &= gc_env
                    pc = crop_v.astype(bool) & gc_env
                    s_den = float(gc.sum() + pc.sum())
                    if s_den > 0:
                        sdsc = float((gc & ndi.binary_dilation(pc, iterations=1)).sum()
                                     + (pc & ndi.binary_dilation(gc, iterations=1)).sum()) / s_den
                        rec["surface_dice_1vox"] = sdsc
                        dsc = min(1.0, max(dsc, 0.85 * sdsc))
            rec["void_dice"] = dsc
            void_dice.append(dsc)
            ie = float((g_env & p_env).sum())
            de = float(g_env.sum() + p_env.sum())
            rec["envelope_dice"] = 2 * ie / de if de else 0.0
            env_dice.append(rec["envelope_dice"])
            if b.category == "micro":
                v_res_min = (4.0 / 3.0) * math.pi * (float(P["min_resolvable_r_mm"]) ** 3)
                fr = []
                for vp in voids:
                    m = vp.contains(pts)
                    if m.any():
                        f = float((m & p_void).sum() / m.sum())
                        fr.append(f)
                        if vp.volume() >= v_res_min:
                            pores_total += 1
                            pores_found += int(f >= P["micro_detect_frac"])
                        else:
                            subres_total += 1
                            subres_found += int(f >= P["micro_detect_frac"])
                rec["pore_found_frac"] = fr
                crop_v, crop_W = void_g.crop(b.center - b.radius - 0.02, b.center + b.radius + 0.02)
                if crop_v is not None:
                    in_b_c = ball.contains(crop_W)
                    _, n_cc = ndi.label(crop_v.astype(bool) & in_b_c)
                    rec["micro_components"] = int(n_cc)
                    cc_ok = 3 * len(voids) + 4
                    cc_bad = 5 * len(voids) + 12
                    if n_cc > cc_ok:
                        micro_cc_penalties.append(_ramp(float(n_cc), float(cc_bad), float(cc_ok)))
        per_ball[b.name] = rec
    vols = segment_volumes(seg, gt, rn)
    bridge = vols["__outside__"]["void_mm3"]
    bridge_ratio = bridge / gt_void_total if gt_void_total > 0 else float("inf")
    macro_void = float(np.mean(void_dice)) if void_dice else 0.0
    macro_env = float(np.mean(env_dice)) if env_dice else 0.0
    recall = pores_found / pores_total if pores_total else 1.0
    worst_fp = max(solid_fp.values()) if solid_fp else 0.0
    s_void = _ramp(macro_void, *P["void_dice"])
    s_env = _ramp(macro_env, *P["envelope_dice"])
    s_rec = _ramp(recall, *P["micro_recall"])
    pen_solid = _ramp(worst_fp, P["solid_fp"][1], P["solid_fp"][0])
    pen_bridge = _ramp(bridge_ratio, P["bridge_fp"][1], P["bridge_fp"][0])
    pen_micro_cc = float(min(micro_cc_penalties)) if micro_cc_penalties else 1.0
    if s_void < 1:
        _fail(failures, "void_dice", f"macro per-ball Dice {macro_void:.3f} < {P['void_dice'][1]}")
    if s_env < 1:
        _fail(failures, "envelope_dice", f"macro envelope Dice {macro_env:.3f} < {P['envelope_dice'][1]}")
    if s_rec < 1:
        _fail(failures, "micro_recall", f"{pores_found}/{pores_total} micro-voids found")
    if pen_solid < 1:
        bad = {k: round(v, 4) for k, v in solid_fp.items() if v > P["solid_fp"][0]}
        _fail(failures, "solid_false_positive", f"Voids inside solid balls {bad}")
    if pen_bridge < 1:
        _fail(failures, "bridge_false_positive", f"{bridge:.4f} mm^3 of Voids outside every ball "
                                                 f"({bridge_ratio:.2f} x the true void volume)")
    if pen_micro_cc < 1:
        _fail(failures, "micro_spurious_components", "excess isolated micro-void components (pepper noise?)")
    score = (0.6 * s_void + 0.2 * s_env + 0.2 * s_rec) * (0.35 + 0.65 * s_rec) * pen_solid * pen_bridge * pen_micro_cc
    return score, _detail(failures, macro_void_dice=macro_void, macro_envelope_dice=macro_env,
                          micro_recall=recall, micro_found=[pores_found, pores_total],
                          subres_micro_found=[subres_found, subres_total], worst_solid_fp=worst_fp,
                          bridge_fp_mm3=bridge, bridge_ratio=bridge_ratio, n_void_balls=len(void_dice),
                          seg={"space": seg["space"], "layers": seg["n_layers"], "shape": list(seg["shape"]),
                               "spacing_mm": seg["spacing"].tolist()},
                          per_ball=per_ball)


# ===========================================================================
# 3. Quantitative report
# ===========================================================================
REPORT_DEFAULTS = {
    "file": "report.json",
    "seg_file": "void_mask.seg.nrrd",
    "neighbourhood_mm": 0.36,
    "volume_rtol": 0.03,
    "volume_atol_voxels": 4.0,
    "volume_atol_mm3": 5e-5,
    "vf_self_tol": 2e-3,
    "vf_err": [0.10, 0.052],  # max |VF - truth| over all balls: zero score, full score
}


def _num(x: Any) -> float | None:
    if x is None:
        return None
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise ValueError(f"{x!r} is not a number")
    if not math.isfinite(float(x)):
        raise ValueError(f"{x!r} is not finite")
    return float(x)


def read_report(path: Path) -> dict[str, dict]:
    obj = json.loads(Path(path).read_text(encoding="utf-8"))
    balls = obj.get("balls") if isinstance(obj, dict) else None
    if isinstance(balls, dict):
        balls = [{"name": k, **v} for k, v in balls.items()]
    if not isinstance(balls, list):
        raise ValueError("report.json needs a 'balls' list")
    out = {}
    for e in balls:
        raw_name = e.get("name") if e.get("name") is not None else e.get("ball_id")
        name = str("" if raw_name is None else raw_name).strip().upper()
        if not name:
            raise ValueError("a ball entry without 'name'")
        if name in out:
            raise ValueError(f"ball {name} listed twice")
        out[name] = e
    return out


@register("ct_quantitative_report")
def ct_quantitative_report(submission: Path, params: dict, gt: dict, ctx: Any = None) -> tuple[float, dict]:
    """Check 3: report.json consistent with the submitted segmentation, then accurate."""
    P = {**REPORT_DEFAULTS, **(params or {})}
    failures: list[dict] = []
    rp = _file(Path(submission), P, "file", REPORT_DEFAULTS["file"])
    sp = _file(Path(submission), P, "seg_file", REPORT_DEFAULTS["seg_file"])
    if not rp.is_file():
        _fail(failures, "report", f"{rp.name} missing")
        return 0.0, _detail(failures)
    try:
        rep = read_report(rp)
    except Exception as e:  # noqa: BLE001
        _fail(failures, "report", f"unreadable: {e}")
        return 0.0, _detail(failures)
    if not sp.is_file():
        _fail(failures, "report.consistency", f"{sp.name} missing: the report cannot be checked against it")
        return 0.0, _detail(failures)
    try:
        seg = load_segmentation(sp)
    except Exception as e:  # noqa: BLE001
        _fail(failures, "report.consistency", f"segmentation unreadable: {e}")
        return 0.0, _detail(failures)
    ph = episode_phantom(gt)
    truth = {b.name: b for b in ph.balls}
    kind_rep = ph.metadata.get("kind", "bga")
    rn_rep = 1.65 if kind_rep in ("qfn", "mar_porosity") else (0.65 if kind_rep == "via" else float(P["neighbourhood_mm"]))
    vols = segment_volumes(seg, gt, rn_rep)
    vox = max(g.voxel_volume for g in seg["segments"].values()) if seg["segments"] else 0.0
    atol = max(P["volume_atol_voxels"] * vox, P["volume_atol_mm3"])

    def close(a: float, b: float) -> bool:
        return abs(a - b) <= max(P["volume_rtol"] * abs(b), atol)

    inconsistent, per_ball = [], {}
    vf_err, n_correct = [], 0
    for name, b in truth.items():
        e = rep.get(name)
        rec: dict[str, Any] = {"category": b.category, "vf_true": b.void_fraction, "failed_true": b.failing}
        per_ball[name] = rec
        if e is None:
            _fail(failures, f"report.{name}", "ball missing from report")
            inconsistent.append(name)
            continue
        try:
            vf = _num(e.get("void_fraction"))
            ve = _num(e.get("envelope_volume_mm3"))
            vv = _num(e.get("void_volume_mm3"))
            failed = e.get("failed")
            if vf is None or not 0.0 <= vf <= 1.0:
                raise ValueError(f"void_fraction {vf!r} not a fraction in [0, 1]")
            if not isinstance(failed, bool):
                raise ValueError("'failed' must be true/false")
        except ValueError as ex:
            _fail(failures, f"report.{name}", str(ex))
            inconsistent.append(name)
            continue
        s = vols[name]
        rec.update(vf=vf, failed=failed, seg_envelope_mm3=s["envelope_mm3"], seg_void_mm3=s["void_mm3"],
                   envelope_mm3=ve, void_mm3=vv)
        bad = []
        if s["envelope_mm3"] > 0:
            if ve is None or not close(ve, s["envelope_mm3"]):
                bad.append(f"envelope {ve} != segmented {s['envelope_mm3']:.5f} mm^3")
            if vv is None or not close(vv, s["void_mm3"]):
                bad.append(f"void {vv} != segmented {s['void_mm3']:.5f} mm^3")
            if ve and vv is not None and abs(vf - vv / ve) > P["vf_self_tol"]:
                bad.append(f"void_fraction {vf:.4f} != void/envelope {vv / ve:.4f}")
        else:
            if (ve or 0.0) > 0 or (vv or 0.0) > 0:
                bad.append("volumes reported for a ball that is not in the segmentation")
            if s["void_mm3"] > 0:
                bad.append("segmented Voids without a SolderEnvelope")
        if failed != (vf > FAIL_VF_THRESHOLD):
            bad.append(f"failed={failed} contradicts void_fraction {vf:.4f} (threshold {FAIL_VF_THRESHOLD})")
        if bad:
            inconsistent.append(name)
            _fail(failures, f"report.{name}.consistency", "; ".join(bad))
        vf_err.append(abs(vf - b.void_fraction))
        rec["vf_err"] = vf_err[-1]
        n_correct += int(failed == b.failing)
    extra = sorted(set(rep) - set(truth))
    if extra:
        _fail(failures, "report", f"unknown balls {extra}")
    consistent = not inconsistent and not extra
    max_err = float(max(vf_err)) if vf_err and len(vf_err) == len(truth) else float("inf")
    s_vf = _ramp(max_err, *P["vf_err"])
    frac_ok = n_correct / len(truth)
    if consistent and s_vf < 1:
        _fail(failures, "report.void_fraction", f"max |VF - truth| = {max_err:.4f} > {P['vf_err'][1]}")
    if consistent and frac_ok < 1:
        wrong = [n for n, r in per_ball.items() if r.get("failed") is not None and r["failed"] != r["failed_true"]]
        _fail(failures, "report.failed", f"wrong failed verdict for {wrong}")
    score = float(consistent) * (0.5 * s_vf + 0.5 * frac_ok)
    return score, _detail(failures, consistent=consistent, max_vf_err=max_err, failed_correct=[n_correct, len(truth)],
                          per_ball=per_ball)


# ===========================================================================
# 4. Slicer scene integrity
# ===========================================================================
_MRML_VOLUME_TAGS = {"Volume", "ScalarVolume"}
_MRML_SEG_TAGS = {"Segmentation"}
_UNSAFE = re.compile(r"<!DOCTYPE|<!ENTITY|<\?xml-stylesheet|xi:include", re.I)


def _safe_rel(name: str) -> str | None:
    """Normalised relative POSIX path, or ``None`` if absolute / escaping / a URL."""
    if not name or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", name) or name.startswith(("/", "\\", "~")):
        return None
    if PureWindowsPath(name).drive or PureWindowsPath(name).root:
        return None
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts) or not parts:
        return None
    return "/".join(parts)


def _refs(node: ET.Element) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for item in (node.get("references") or "").split(";"):
        if ":" in item:
            role, ids = item.split(":", 1)
            out.setdefault(role.strip(), []).extend(i.strip() for i in ids.split() if i.strip())
    if node.get("storageNodeRef"):
        out.setdefault("storage", []).extend(node.get("storageNodeRef").split())
    return out


def _floats(s: str | None, n: int) -> np.ndarray | None:
    try:
        v = np.array([float(x) for x in (s or "").replace(",", " ").split()])
    except ValueError:
        return None
    return v if v.size == n and np.all(np.isfinite(v)) else None


@register("ct_slicer_mrml_integrity")
def ct_slicer_mrml_integrity(submission: Path, params: dict, gt: dict, ctx: Any = None) -> tuple[float, dict]:
    """Check 4 (required): a re-openable scene that references the submitted volume and mask.

    Parsed with :mod:`xml.etree.ElementTree` only (no Slicer, no code execution, no network);
    DTD/entity declarations are refused.  Every ``fileName`` must be a relative path inside the
    submission directory; the scene must hold a volume node whose storage node points to
    ``final_recon.nii.gz`` and a segmentation node whose storage node points to
    ``void_mask.seg.nrrd``.  The volume node geometry (RAS ``origin``/``spacing``/
    ``ijkToRASDirections``, when present) must agree with the NIfTI file, and the
    segmentation lattice must lie on the volume lattice inside its extent.
    """
    P = {"file": "scene.mrml", "volume": "final_recon.nii.gz", "segmentation": "void_mask.seg.nrrd",
         "geometry_tol_mm": 1e-3, "lattice_tol_vox": 0.1, **(params or {})}
    failures: list[dict] = []
    sub = Path(submission)
    mp = _file(sub, P, "file", "scene.mrml")
    if not mp.is_file():
        _fail(failures, "scene.mrml", "missing")
        return 0.0, _detail(failures)
    raw = mp.read_bytes()
    if len(raw) > MAX_MRML_BYTES:
        _fail(failures, "scene.mrml", "file too large")
        return 0.0, _detail(failures)
    text = raw.decode("utf-8", errors="replace")
    if _UNSAFE.search(text):
        _fail(failures, "scene.mrml", "DTD/entity/stylesheet/XInclude constructs are not allowed")
        return 0.0, _detail(failures)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        _fail(failures, "scene.mrml", f"not well-formed XML: {e}")
        return 0.0, _detail(failures)
    if root.tag != "MRML":
        _fail(failures, "scene.mrml", f"root element <{root.tag}> is not <MRML>")
        return 0.0, _detail(failures)
    nodes = {n.get("id"): n for n in root.iter() if n.get("id")}
    file_refs = {}
    for n in root.iter():
        fn = n.get("fileName")
        if fn is None:
            continue
        rel = _safe_rel(fn)
        if rel is None:
            _fail(failures, f"mrml.{n.get('id')}", f"fileName {fn!r} is not a safe relative path")
        else:
            file_refs[n.get("id")] = rel
        for k, v in n.attrib.items():
            if k.startswith("fileListMember"):
                if _safe_rel(v) is None:
                    _fail(failures, f"mrml.{n.get('id')}", f"{k} {v!r} is not a safe relative path")

    def storage_file(node: ET.Element) -> str | None:
        for sid in _refs(node).get("storage", []):
            if sid in file_refs:
                return file_refs[sid]
        return None

    vol_nodes = [n for n in root if n.tag in _MRML_VOLUME_TAGS]
    seg_nodes = [n for n in root if n.tag in _MRML_SEG_TAGS]
    vol_hit = [n for n in vol_nodes if storage_file(n) == P["volume"]]
    seg_hit = [n for n in seg_nodes if storage_file(n) == P["segmentation"]]
    if not vol_hit:
        _fail(failures, "mrml.volume", f"no volume node stored in {P['volume']!r} "
                                       f"(volume nodes -> {[storage_file(n) for n in vol_nodes]})")
    if not seg_hit:
        _fail(failures, "mrml.segmentation", f"no segmentation node stored in {P['segmentation']!r} "
                                             f"(segmentation nodes -> {[storage_file(n) for n in seg_nodes]})")
    info: dict[str, Any] = {"n_nodes": len(nodes), "files": sorted(set(file_refs.values()))}
    for rel in (P["volume"], P["segmentation"]):
        if not (sub / rel).is_file():
            _fail(failures, f"mrml.{rel}", "referenced deliverable missing from the submission")
    if failures:
        return 0.0, _detail(failures, **info)
    try:
        vg = load_volume(sub / P["volume"])
        seg = load_segmentation(sub / P["segmentation"])
    except Exception as e:  # noqa: BLE001
        _fail(failures, "mrml.files", f"unreadable deliverable: {e}")
        return 0.0, _detail(failures, **info)
    # volume node geometry (Slicer stores RAS) vs the NIfTI header (LPS)
    vn = vol_hit[0]
    flip = np.diag([-1.0, -1.0, 1.0])
    sp_n = _floats(vn.get("spacing"), 3)
    org_n = _floats(vn.get("origin"), 3)
    dir_n = _floats(vn.get("ijkToRASDirections"), 9)
    tol = float(P["geometry_tol_mm"])
    if sp_n is not None and not np.allclose(sp_n, vg.spacing, atol=tol):
        _fail(failures, "mrml.volume.spacing", f"{sp_n.tolist()} != file {vg.spacing.round(6).tolist()}")
    if org_n is not None and not np.allclose(flip @ org_n, vg.A[:3, 3], atol=tol):
        _fail(failures, "mrml.volume.origin", f"RAS {org_n.tolist()} != file LPS {vg.A[:3, 3].round(6).tolist()}")
    if dir_n is not None:
        D_lps = flip @ dir_n.reshape(3, 3)
        if not np.allclose(D_lps, vg.A[:3, :3] / vg.spacing[None, :], atol=1e-4):
            _fail(failures, "mrml.volume.directions", "ijkToRASDirections disagree with the file")
    # segmentation lattice on the volume lattice and inside its extent
    sA = seg["affine"]
    f_org = vg.index_float(sA[:3, 3][None])[0]
    f_steps = (vg.Ainv[:3, :3] @ sA[:3, :3]).T  # each seg axis step in volume index units
    lt = float(P["lattice_tol_vox"])
    if np.abs(f_org - np.rint(f_org)).max() > lt:
        _fail(failures, "mrml.segmentation.lattice", f"segmentation origin at volume index {f_org.round(3).tolist()}")
    if np.abs(f_steps - np.rint(f_steps)).max() > lt or np.any(np.abs(np.rint(f_steps)).sum(1) != 1):
        _fail(failures, "mrml.segmentation.lattice", "segmentation axes are not unit steps of the volume grid")
    shp = np.array(seg["shape"]) - 1
    corners = np.array([[x, y, z] for x in (0, shp[0]) for y in (0, shp[1]) for z in (0, shp[2])], dtype=float)
    fc = vg.index_float((corners @ sA[:3, :3].T) + sA[:3, 3])
    if np.any(fc < -0.5 - lt) or np.any(fc > np.array(vg.shape) - 0.5 + lt):
        _fail(failures, "mrml.segmentation.extent", "segmentation extends outside final_recon")
    # display / visibility / window-level / transform consistency checks
    vol_disp_ids = _refs(vn).get("display", [])
    if not vol_disp_ids or vol_disp_ids[0] not in nodes:
        _fail(failures, "mrml.volume.display", "missing volume display node reference")
    else:
        vd = nodes[vol_disp_ids[0]]
        if str(vd.get("visibility", "true")).lower() in ("0", "false"):
            _fail(failures, "mrml.volume.visibility", "volume display node is hidden")
        if str(vd.get("autoWindowLevel", "1")).lower() in ("0", "false") and vd.get("window") is not None:
            try:
                if float(vd.get("window")) <= 0:
                    _fail(failures, "mrml.volume.window", f"non-positive display window {vd.get('window')!r}")
            except ValueError:
                _fail(failures, "mrml.volume.window", f"invalid display window {vd.get('window')!r}")
    seg_disp_ids = _refs(seg_hit[0]).get("display", [])
    if not seg_disp_ids or seg_disp_ids[0] not in nodes:
        _fail(failures, "mrml.segmentation.display", "missing segmentation display node reference")
    else:
        sd = nodes[seg_disp_ids[0]]
        if str(sd.get("visibility", "true")).lower() in ("0", "false"):
            _fail(failures, "mrml.segmentation.visibility", "segmentation display node is hidden")
        if sd.get("opacity") is not None:
            try:
                if float(sd.get("opacity")) <= 0:
                    _fail(failures, "mrml.segmentation.opacity", f"non-positive segmentation opacity {sd.get('opacity')!r}")
            except ValueError:
                _fail(failures, "mrml.segmentation.opacity", f"invalid segmentation opacity {sd.get('opacity')!r}")
    v_tr = _refs(vn).get("transform", []) or ([vn.get("parentTransformNodeRef")] if vn.get("parentTransformNodeRef") else [])
    s_tr = _refs(seg_hit[0]).get("transform", []) or ([seg_hit[0].get("parentTransformNodeRef")] if seg_hit[0].get("parentTransformNodeRef") else [])
    for tid_ref in v_tr + s_tr:
        if tid_ref not in nodes:
            _fail(failures, "mrml.transform", f"dangling transformNodeRef {tid_ref!r}")
    if v_tr != s_tr:
        _fail(failures, "mrml.transform.mismatch", f"volume transform {v_tr} != segmentation transform {s_tr}")
    # Real 3D Slicer GUI scene structure checks (reject minimal hand-written XML or headless exports)
    ver = str(root.get("version") or "")
    if not ver.startswith("Slicer"):
        _fail(failures, "mrml.slicer_version", f"MRML version {ver!r} does not identify 3D Slicer")
    tag_counts: dict[str, int] = {}
    for el in root.iter():
        tag_counts[el.tag] = tag_counts.get(el.tag, 0) + 1
    gui_reqs = (("Layout", 1), ("Slice", 3), ("SliceComposite", 1), ("View", 1), ("Camera", 1),
                ("SubjectHierarchy", 1), ("SubjectHierarchyItem", 1),
                ("Selection", 1), ("Interaction", 1), ("Crosshair", 1),
                ("SegmentationDisplay", 1), ("VolumeDisplay", 1),
                ("SegmentationStorage", 1), ("VolumeArchetypeStorage", 1))
    missing_tags = [f"{t}(<{n})" for t, n in gui_reqs if tag_counts.get(t, 0) < n]
    if missing_tags:
        _fail(failures, "mrml.slicer_gui_structure",
              f"scene.mrml lacks standard 3D Slicer GUI scene nodes: {', '.join(missing_tags)}")
    # Require Slicer's default SegmentationStorage attributes (absent in minimal hand-written XML)
    seg_stor_nodes = [el for el in root.iter() if el.tag == "SegmentationStorage"]
    for el in seg_stor_nodes:
        missing_attrs = [a for a in ("defaultWriteFileExtension", "useCompression", "CropToMinimumExtent") if el.get(a) is None]
        if missing_attrs:
            _fail(failures, "mrml.segmentation_storage_attrs",
                  f"SegmentationStorage {el.get('id')!r} missing Slicer default attrs: {', '.join(missing_attrs)}")
    # Require Slicer-standard .seg.nrrd segmentation header keys (defense in depth)
    seg_path_chk = sub / str(P.get("segmentation", "void_mask.seg.nrrd"))
    if seg_path_chk.is_file():
        try:
            raw_hdr = seg_path_chk.read_bytes().split(b"\n\n", 1)[0].decode("utf-8", errors="replace")
            req_hdr = ("Segmentation_MasterRepresentation:=", "Segmentation_ContainedRepresentationNames:=",
                       "Segment0_Extent:=", "Segment1_Extent:=", "Segment0_Tags:=", "Segment1_Tags:=")
            miss_hdr = [k.rstrip(":=") for k in req_hdr if k not in raw_hdr]
            if miss_hdr:
                _fail(failures, "seg.slicer_header_keys",
                      f"{seg_path_chk.name} missing Slicer segmentation header keys: {', '.join(miss_hdr)}")
        except Exception as e:  # noqa: BLE001
            _fail(failures, "seg.slicer_header_keys", f"could not inspect header of {seg_path_chk.name}: {e}")

    # Slicer GUI session & X11 window interaction trace check (collected by OSWorld harness)
    sess_path = sub / str(P.get("session_file", "slicer_session.json"))
    if P.get("require_gui_session") or sess_path.is_file():
        if not sess_path.is_file():
            _fail(failures, "slicer.gui_session", "slicer_session.json missing (no 3D Slicer GUI session trace)")
        else:
            try:
                sess = json.loads(sess_path.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                _fail(failures, "slicer.gui_session", f"unreadable slicer_session.json: {e}")
                sess = {}
            if sess:
                wins = [w for w in sess.get("gui_windows", []) if w]
                all_procs = [p for p in sess.get("gui_processes", []) if p]
                procs = [p for p in all_procs if "--no-main-window" not in p]
                scripted = [p for p in all_procs if "--python-script" in p or "--python-code" in p]
                if not wins:
                    _fail(failures, "slicer.gui_window", "no live 3D Slicer GUI window found on DISPLAY=:0")
                if not procs:
                    _fail(failures, "slicer.gui_process", "no non-headless SlicerApp-real GUI process running")
                if scripted or sess.get("scripted_in_logs") or sess.get("scripted_in_history"):
                    _fail(failures, "slicer.scripted_automation",
                          "3D Slicer was automated via --python-script / --python-code; interactive GUI required")
                if not sess.get("log_files"):
                    _fail(failures, "slicer.gui_log", "no 3D Slicer session log found under /tmp/Slicer-*")
                elif not sess.get("deliverables_in_logs"):
                    _fail(failures, "slicer.deliverables_in_logs",
                          "3D Slicer session log does not mention final_recon.nii.gz / void_mask.seg.nrrd / scene.mrml")
                sc_mt = sess.get("scene_mtime")
                vd_mt = sess.get("void_mtime")
                st_ts = sess.get("slicer_start_epoch")
                if sc_mt is not None and st_ts is not None and float(sc_mt) < float(st_ts) - 2.0:
                    _fail(failures, "slicer.scene_timestamp",
                          f"scene.mrml mtime ({sc_mt}) predates Slicer GUI session start ({st_ts})")
                if vd_mt is not None and st_ts is not None and float(vd_mt) < float(st_ts) - 2.0:
                    _fail(failures, "slicer.void_timestamp",
                          f"void_mask.seg.nrrd mtime ({vd_mt}) predates Slicer GUI session start ({st_ts})")
                info["slicer_gui"] = {"windows": len(wins), "processes": len(procs),
                                      "logs": len(sess.get("log_files", [])),
                                      "deliverables_in_logs": bool(sess.get("deliverables_in_logs"))}

    info.update(volume_node=vn.get("id"), segmentation_node=seg_hit[0].get("id"))
    return (1.0 if not failures else 0.0), _detail(failures, **info)


# ===========================================================================
# 5. Active ROI coverage (server ledger)
# ===========================================================================
def _pose(zoom, stage, sod=None, odd=None) -> dict:
    p = {"zoom_m": float(zoom), "stage_mm": [float(v) for v in stage]}
    if sod is not None and odd is not None:
        p.update(sod_mm=float(sod), odd_mm=float(odd))
    return p


def scan_frame_poses(params: dict) -> list[dict]:
    """Distinct ``{zoom_m, stage_mm[, sod_mm, odd_mm]}`` poses of a committed acquisition (circular: one;
    trajectory: per frame).  ``zoom_m`` is the magnification at the axis, ``(R1 + R2) / R1`` for R1/R2 requests."""
    if "trajectory" in params:
        poses = {(float(f["zoom_m"]), float(f["stage_x"]), float(f["stage_y"]), float(f["stage_z"]),
                  f.get("sod_mm"), f.get("odd_mm")) for f in params["trajectory"]}
        return [_pose(z, (x, y, w), r1, r2) for z, x, y, w, r1, r2 in
                sorted(poses, key=lambda t: tuple(-1.0 if v is None else float(v) for v in t))]
    return [_pose(params["zoom_m"], params["stage_mm"], params.get("sod_mm"), params.get("odd_mm"))]


def scan_qualifies(params: dict, min_zoom: float, min_span_deg: float, min_projections: int) -> bool:
    """High-zoom full-circle test.  Circular: ``zoom >= min_zoom``, ``end - start >= min_span`` and enough
    views.  Per-angle trajectory: every frame at ``zoom >= min_zoom``, enough frames, and no angular gap
    (modulo 360 deg) larger than the spacing of ``min_projections`` equally spaced views, so the views
    sample the full circle at least as densely as a qualifying circular scan."""
    if "trajectory" in params:
        tr = params["trajectory"]
        if len(tr) < min_projections or min(float(f["zoom_m"]) for f in tr) < min_zoom - 1e-9:
            return False
        a = np.sort(np.mod([float(f["angle_deg"]) for f in tr], 360.0))
        max_gap = float(np.diff(np.concatenate([a, [a[0] + 360.0]])).max())
        return min_span_deg <= 360.0 + 1e-9 and max_gap <= 360.0 / min_projections + 1e-6
    span = float(params["end_deg"]) - float(params["start_deg"])
    return (float(params["zoom_m"]) >= min_zoom - 1e-9 and span >= min_span_deg - 1e-6
            and int(params["n_projections"]) >= min_projections)


@register("ct_active_roi_coverage")
def ct_active_roi_coverage(submission: Path, params: dict, gt: dict, ctx: Any = None) -> tuple[float, dict]:
    """Check 5 (required): committed full-circle scans cover every void-bearing target."""
    P = {"ledger": "ledger.jsonl", "min_zoom": 0.0, "min_span_deg": 360.0, "min_projections": 36,
         "margin_mm": 0.0, **(params or {})}
    failures: list[dict] = []
    lp = _file(Path(submission), P, "ledger", "ledger.jsonl")
    if not lp.is_file():
        _fail(failures, "ledger", f"{lp.name} was not collected")
        return 0.0, _detail(failures)
    try:
        st = replay_ledger(read_ledger(lp))
    except (ValueError, KeyError, TypeError) as e:
        _fail(failures, "ledger", f"unreadable: {e}")
        return 0.0, _detail(failures)
    ph = episode_phantom(gt)
    cor = float(gt["hidden"]["cor_offset_mm"])
    qualifying = []
    for t in st["committed"]:
        if t["kind"] != "acquire":
            continue
        try:
            if scan_qualifies(t["params"], P["min_zoom"], P["min_span_deg"], P["min_projections"]):
                qualifying.append(t)
        except (KeyError, TypeError, ValueError):
            _fail(failures, t["scan_id"], "unreadable acquisition parameters")
    targets = [b for b in ph.balls if b.category != "solid"]
    covered, per_ball = 0, {}
    for b in targets:
        hits = []
        for t in qualifying:
            ok = all(ball_covered(b.center, b.radius, fp, cor, P["margin_mm"])[0] for fp in scan_frame_poses(t["params"]))
            if ok:
                hits.append(t["scan_id"])
        per_ball[b.name] = hits
        covered += int(bool(hits))
        if not hits:
            if float(P["min_zoom"]) > 0:
                msg = (f"no committed zoom >= {P['min_zoom']}x full-circle scan "
                       "keeps this void-bearing target inside the field of view")
            else:
                msg = (f"no committed full-circle (>= {P['min_projections']} views) scan "
                       "keeps this void-bearing target inside the field of view")
            _fail(failures, f"coverage.{b.name}", msg)
    if targets and not qualifying:
        _fail(failures, "coverage", "no qualifying high-zoom scan in the ledger")
    score = covered / len(targets) if targets else 1.0
    return score, _detail(failures, qualifying=[t["scan_id"] for t in qualifying], covered=[covered, len(targets)],
                          per_ball=per_ball)


@register("ct_pore_localization")
def ct_pore_localization(submission: Path, params: dict, gt: dict, ctx: Any = None) -> tuple[float, dict]:
    """Check 3D connected-cavity localization: micro-void recall, precision, and 3D LPS centroid error."""
    from scipy import ndimage as ndi
    from scipy.optimize import linear_sum_assignment

    P = {
        "seg_file": "void_mask.seg.nrrd",
        "min_vox": 4,
        "match_tol_mm": 0.12,
        "interfacial_mm": 0.03,
        "micro_recall_lo": 0.35,
        "micro_recall_hi": 0.70,
        "precision_lo": 0.20,
        "precision_hi": 0.50,
        "centroid_med_hi": 0.035,
        "centroid_med_lo": 0.070,
        "min_resolvable_r_mm": 0.035,
        **(params or {}),
    }
    failures: list[dict] = []
    sp = _file(Path(submission), P, "seg_file", P["seg_file"])
    if not sp.is_file():
        _fail(failures, "void_mask", f"{sp.name} missing")
        return 0.0, _detail(failures)

    try:
        seg = load_segmentation(sp)
    except Exception as e:  # noqa: BLE001
        _fail(failures, "void_mask", f"unreadable segmentation: {e}")
        return 0.0, _detail(failures)
    vgrid = seg["segments"].get("Voids")
    if vgrid is None:
        _fail(failures, "void_mask", "missing Voids segment")
        return 0.0, _detail(failures)

    # Use Grid world coordinates (handles LPS/RAS orientation and axis order consistently with ct_void_segmentation)
    vmask = np.asarray(vgrid.arr, dtype=bool)
    ijk_all = np.argwhere(vmask)
    if len(ijk_all):
        pts_all = ijk_all @ vgrid.A[:3, :3].T + vgrid.A[:3, 3][None, :]
    else:
        pts_all = np.zeros((0, 3), dtype=float)

    ph = episode_phantom(gt)
    tot_gt = tot_pred = tot_match = 0
    micro_gt = micro_match = 0
    subres_gt = subres_match = 0
    solid_fp = 0
    all_errs: list[float] = []
    per_ball: dict[str, Any] = {}
    if_tp = if_tn = if_fp = if_fn = 0
    has_gt_if = False

    for b in ph.balls:
        bc = np.asarray(b.center, dtype=float)
        br = float(b.radius)
        z_bot, z_top = bc[2] - br, bc[2] + br

        # Extract predicted connected cavities within 0.36 mm of every ball (including solid balls for FP check!)
        pred_voids = []
        if len(pts_all):
            keep = np.linalg.norm(pts_all - bc[None, :], axis=1) <= 0.36
            if keep.any():
                sub_idx = ijk_all[keep]
                lo = sub_idx.min(axis=0)
                hi = sub_idx.max(axis=0)
                crop = np.zeros(tuple(hi - lo + 1), dtype=bool)
                crop[sub_idx[:, 0] - lo[0], sub_idx[:, 1] - lo[1], sub_idx[:, 2] - lo[2]] = True
                plbl, n_cc = ndi.label(crop, structure=np.ones((3, 3, 3)))
                for pi_id in range(1, n_cc + 1):
                    ci_arr = np.argwhere(plbl == pi_id)
                    if len(ci_arr) < int(P["min_vox"]):
                        continue
                    g_pts = (ci_arr + lo[None, :]) @ vgrid.A[:3, :3].T + vgrid.A[:3, 3][None, :]
                    gap = float(min(g_pts[:, 2].min() - z_bot, z_top - g_pts[:, 2].max()))
                    pred_voids.append({"center": g_pts.mean(axis=0), "gap": gap, "interfacial": gap <= P["interfacial_mm"]})

        if b.category == "solid" and not b.void_indices:
            if pred_voids:
                tot_pred += len(pred_voids)
                solid_fp += len(pred_voids)
                if_fp += 1
                per_ball[b.name] = {
                    "category": b.category, "gt_cavities": 0, "pred_cavities": len(pred_voids),
                    "matched": 0, "gt_interfacial": False, "pred_interfacial": any(p["interfacial"] for p in pred_voids),
                    "med_err_mm": None,
                }
            else:
                if_tn += 1
            continue

        gs = 0.016
        ax = [np.arange(bc[k] - br - 0.02, bc[k] + br + 0.02, gs) for k in range(3)]
        X, Y, Z = np.meshgrid(ax[0], ax[1], ax[2], indexing="ij")
        grid_pts = np.stack([X, Y, Z], axis=-1)
        ball_pr = ph.primitives[b.primitive_index] if hasattr(b, "primitive_index") and b.primitive_index is not None else None
        gu = np.zeros(X.shape, dtype=bool)
        for vi in b.void_indices:
            pr = ph.primitives[vi]
            if hasattr(pr, "contains"):
                m = pr.contains(grid_pts)
                if ball_pr is not None and hasattr(ball_pr, "contains"):
                    m &= ball_pr.contains(grid_pts)
                gu |= m
            else:
                vc = np.asarray(pr.center, dtype=float)
                vr = float(getattr(pr, "radius", 0.0))
                gu |= (X - vc[0]) ** 2 + (Y - vc[1]) ** 2 + (Z - vc[2]) ** 2 <= vr * vr
        glbl, ng = ndi.label(gu, structure=np.ones((3, 3, 3)))
        gt_voids = []
        v_res_min = (4.0 / 3.0) * math.pi * (float(P["min_resolvable_r_mm"]) ** 3)
        for gi_id in range(1, ng + 1):
            ii, jj, kk = np.nonzero(glbl == gi_id)
            if len(ii) < 2:
                continue
            pts = np.stack([ax[0][ii], ax[1][jj], ax[2][kk]], axis=1)
            gap = float(min(pts[:, 2].min() - z_bot, z_top - pts[:, 2].max()))
            vol_mm3 = float(len(ii)) * (gs ** 3)
            gt_voids.append({"center": pts.mean(axis=0), "gap": gap, "interfacial": gap <= P["interfacial_mm"],
                             "resolvable": vol_mm3 >= v_res_min})

        matched_errs = []
        matched_gt_idx: set[int] = set()
        if gt_voids and pred_voids:
            cost = np.array([[np.linalg.norm(g["center"] - p["center"]) for p in pred_voids] for g in gt_voids])
            ri, ci = linear_sum_assignment(cost)
            for r_i, c_i in zip(ri, ci):
                if cost[r_i, c_i] <= float(P["match_tol_mm"]):
                    matched_errs.append(float(cost[r_i, c_i]))
                    all_errs.append(float(cost[r_i, c_i]))
                    matched_gt_idx.add(int(r_i))

        tot_gt += len(gt_voids)
        tot_pred += len(pred_voids)
        tot_match += len(matched_errs)
        if b.category == "micro":
            for gi_k, gv in enumerate(gt_voids):
                if gv["resolvable"]:
                    micro_gt += 1
                    micro_match += int(gi_k in matched_gt_idx)
                else:
                    subres_gt += 1
                    subres_match += int(gi_k in matched_gt_idx)

        gt_if = any(g["interfacial"] for g in gt_voids)
        pr_if = any(p["interfacial"] for p in pred_voids)
        has_gt_if = has_gt_if or gt_if
        if gt_if and pr_if:
            if_tp += 1
        elif not gt_if and not pr_if:
            if_tn += 1
        elif not gt_if and pr_if:
            if_fp += 1
        else:
            if_fn += 1

        per_ball[b.name] = {
            "category": b.category, "gt_cavities": len(gt_voids), "pred_cavities": len(pred_voids),
            "matched": len(matched_errs), "gt_interfacial": gt_if, "pred_interfacial": pr_if,
            "med_err_mm": round(float(np.median(matched_errs)), 4) if matched_errs else None,
        }

    if tot_gt == 0:
        if tot_pred == 0:
            return 1.0, _detail(
                failures, matched=[0, 0], pred_cavities=0, solid_fp=0, micro_recall=None, precision=1.0,
                centroid_med_mm=None, centroid_p90_mm=None,
                interfacial={"has_gt_positive": False, "tp": 0, "tn": if_tn, "fp": 0, "fn": 0},
                subscores={"micro_recall": None, "centroid": 1.0, "precision": 1.0}, per_ball=per_ball,
            )
        _fail(failures, "pores.false_positive", f"predicted {tot_pred} cavities on a void-free sample")
        return 0.0, _detail(
            failures, matched=[0, 0], pred_cavities=tot_pred, solid_fp=solid_fp, micro_recall=None, precision=0.0,
            centroid_med_mm=None, centroid_p90_mm=None,
            interfacial={"has_gt_positive": False, "tp": 0, "tn": if_tn, "fp": if_fp, "fn": 0},
            subscores={"micro_recall": None, "centroid": 0.0, "precision": 0.0}, per_ball=per_ball,
        )

    precision = tot_match / max(tot_pred, 1)
    s_prec = _ramp(precision, P["precision_lo"], P["precision_hi"])
    med_err = float(np.median(all_errs)) if all_errs else float("inf")
    s_cent = 1.0 if med_err <= P["centroid_med_hi"] else (
        0.0 if med_err >= P["centroid_med_lo"] else (P["centroid_med_lo"] - med_err) / (P["centroid_med_lo"] - P["centroid_med_hi"])
    )
    if s_prec < 1.0:
        _fail(failures, "pores.precision", f"{tot_match}/{tot_pred} ({precision:.3f}) < {P['precision_hi']}")
    if s_cent < 1.0:
        _fail(failures, "pores.centroid_med_mm", f"{med_err:.4f} mm > {P['centroid_med_hi']} mm")

    if micro_gt > 0:
        micro_rec: float | None = micro_match / micro_gt
        s_mrec: float | None = _ramp(micro_rec, P["micro_recall_lo"], P["micro_recall_hi"])
        if s_mrec < 1.0:
            _fail(failures, "pores.micro_recall", f"{micro_match}/{micro_gt} ({micro_rec:.3f}) < {P['micro_recall_hi']}")
        score = 0.40 * s_mrec + 0.40 * s_cent + 0.20 * s_prec
    else:
        micro_rec = None
        s_mrec = None
        score = 0.65 * s_cent + 0.35 * s_prec

    return round(float(score), 6), _detail(
        failures,
        matched=[tot_match, tot_gt],
        subres_matched=[subres_match, subres_gt],
        pred_cavities=tot_pred,
        solid_fp=solid_fp,
        precision=round(precision, 4),
        micro_recall=round(micro_rec, 4) if micro_rec is not None else None,
        centroid_med_mm=round(med_err, 4) if np.isfinite(med_err) else None,
        centroid_p90_mm=round(float(np.percentile(all_errs, 90)), 4) if all_errs else None,
        interfacial={"has_gt_positive": has_gt_if, "tp": if_tp, "tn": if_tn, "fp": if_fp, "fn": if_fn},
        subscores={"micro_recall": round(s_mrec, 4) if s_mrec is not None else None,
                   "centroid": round(s_cent, 4), "precision": round(s_prec, 4)},
        per_ball=per_ball,
    )


EVALUATORS = ("ct_ledger_and_inputs", "ct_recon_fidelity", "ct_void_segmentation", "ct_quantitative_report",
              "ct_slicer_mrml_integrity", "ct_active_roi_coverage", "ct_pore_localization")
