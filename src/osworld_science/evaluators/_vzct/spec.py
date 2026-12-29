"""Self-contained instrument specification, parameter validation, and pricing for ct_tomo."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

TOTAL_BUDGET = 120.0
COARSE_COST = 15.0
SCOUT_COST = 0.5
SINGLE_SHOT_COST = 0.25
ACQ_BASE_COST = 2.0
ACQ_COST_PER_FRAME_UNIT = 0.35
KVP_REF = 115.0
DEFAULT_KVP = KVP_REF
DEFAULT_TIME_S = 1.0
DEFAULT_SDD_MM = 200.0
DEFAULT_SOD_MM = 100.0
DEFAULT_ODD_MM = 100.0
SOD_RANGE_MM = (35.0, 160.0)
ODD_RANGE_MM = (35.0, 165.0)
MAX_TRAJECTORY_FRAMES = 120
TRAJECTORY_KEYS = ("angle_deg", "zoom_m", "sod_mm", "odd_mm", "stage_x", "stage_y", "stage_z", "kvp", "time_s")

COARSE_PARAMS: dict[str, Any] = {
    "stage_mm": [0.0, 0.0, 0.0],
    "zoom_m": 1.8,
    "start_deg": 0.0,
    "end_deg": 360.0,
    "n_projections": 36,
    "kvp": 115.0,
    "time_s": 0.35,
}

LIMITS: dict[str, Any] = {
    "zoom_m": [1.5, 5.0],
    "stage_mm": [-10.0, 10.0],
    "n_projections": [2, 720],
    "kvp": [60.0, 150.0],
    "time_s": [0.05, 10.0],
    "angle_deg": [-720.0, 720.0],
    "max_span_deg": 360.0,
    "trajectory_frames": [2, MAX_TRAJECTORY_FRAMES],
}

GEOMETRY_LIMITS: dict[str, Any] = {
    "sod_mm": list(SOD_RANGE_MM),
    "odd_mm": list(ODD_RANGE_MM),
    "single_shot_angle_deg": [-360.0, 360.0],
}
_ALL_LIMITS: dict[str, Any] = {**LIMITS, **GEOMETRY_LIMITS}


@dataclass(frozen=True)
class ScannerConfig:
    sdd_mm: float = 200.0
    det_rows: int = 160
    det_cols: int = 160
    det_pitch_mm: float = 0.1

    def sod_mm(self, zoom_m: float) -> float:
        return self.sdd_mm / float(zoom_m)


class _DefaultSpectrum:
    @staticmethod
    def mu_ref() -> dict[str, float]:
        return {
            "fr4": 0.5085158863072478,
            "cu": 2.9260240107350435,
            "sn": 3.319501150706667,
        }


DEFAULT_SPECTRUM = _DefaultSpectrum()


class ParamError(ValueError):
    pass


def _f(x: Any, name: str) -> float:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise ParamError(f"{name} must be a number")
    v = float(x)
    if not math.isfinite(v):
        raise ParamError(f"{name} must be finite")
    return v


def _in(v: float, lo: float, hi: float, name: str) -> float:
    if not (lo - 1e-12 <= v <= hi + 1e-12):
        raise ParamError(f"{name}={v} outside [{lo}, {hi}]")
    return v


def _lim(x: Any, key: str, name: str | None = None) -> float:
    return round(_in(_f(x, name or key), *_ALL_LIMITS[key], name or key), 6)


def _given(src: dict[str, Any], key: str) -> bool:
    return src.get(key) is not None


def _geometry(src: dict[str, Any], inherit: dict[str, Any] | None = None, where: str = "") -> dict[str, Any]:
    if _given(src, "sod_mm") or _given(src, "odd_mm"):
        base = inherit if inherit and "sod_mm" in inherit else {"sod_mm": DEFAULT_SOD_MM, "odd_mm": DEFAULT_ODD_MM}
        sod = _lim(src.get("sod_mm", base["sod_mm"]) if _given(src, "sod_mm") else base["sod_mm"], "sod_mm",
                   f"{where}sod_mm")
        odd = _lim(src.get("odd_mm") if _given(src, "odd_mm") else base["odd_mm"], "odd_mm", f"{where}odd_mm")
        zoom = round((sod + odd) / sod, 6)
        if _given(src, "zoom_m") and abs(_f(src["zoom_m"], f"{where}zoom_m") - zoom) > 1e-6:
            raise ParamError(f"{where}zoom_m is derived from sod_mm and odd_mm ((R1 + R2) / R1 = {zoom:g})")
        return {"sod_mm": sod, "odd_mm": odd, "zoom_m": zoom}
    if _given(src, "zoom_m"):
        return {"zoom_m": _lim(src["zoom_m"], "zoom_m", f"{where}zoom_m")}
    return dict(inherit) if inherit else {"zoom_m": 2.0}


def _validate_trajectory(traj: Any, stage: list[float], geo: dict[str, Any], kvp: float,
                         time_s: float) -> list[dict[str, Any]]:
    lo, hi = LIMITS["trajectory_frames"]
    if not isinstance(traj, (list, tuple)) or not (lo <= len(traj) <= hi):
        raise ParamError(f"trajectory must be a list of {lo}..{hi} frames")
    out = []
    for k, f in enumerate(traj):
        if not isinstance(f, dict):
            raise ParamError(f"trajectory[{k}] must be an object")
        extra = set(f) - set(TRAJECTORY_KEYS)
        if extra:
            raise ParamError(f"trajectory[{k}] has unknown keys {sorted(extra)}")
        if "angle_deg" not in f:
            raise ParamError(f"trajectory[{k}] needs angle_deg")
        out.append({
            "angle_deg": _lim(f["angle_deg"], "angle_deg", f"trajectory[{k}].angle_deg"),
            **_geometry(f, geo, f"trajectory[{k}]."),
            "stage_x": _lim(f.get("stage_x", stage[0]), "stage_mm", f"trajectory[{k}].stage_x"),
            "stage_y": _lim(f.get("stage_y", stage[1]), "stage_mm", f"trajectory[{k}].stage_y"),
            "stage_z": _lim(f.get("stage_z", stage[2]), "stage_mm", f"trajectory[{k}].stage_z"),
            "kvp": _lim(f.get("kvp", kvp), "kvp", f"trajectory[{k}].kvp"),
            "time_s": _lim(f.get("time_s", time_s), "time_s", f"trajectory[{k}].time_s"),
        })
    angles = [f["angle_deg"] for f in out]
    if max(angles) - min(angles) > LIMITS["max_span_deg"] + 1e-9:
        raise ParamError("trajectory angles must span at most 360 deg")
    return out


def validate_params(kind: str, body: dict[str, Any]) -> dict[str, Any]:
    if kind not in ("single_shot", "reference", "scout", "acquire"):
        raise ParamError(f"unknown kind {kind!r}")
    stage = body.get("stage_mm", [0.0, 0.0, 0.0])
    if not isinstance(stage, (list, tuple)) or len(stage) != 3:
        raise ParamError("stage_mm must be [x, y, z]")
    st = [_lim(s, "stage_mm") for s in stage]
    geo = _geometry(body)
    kvp = _lim(body.get("kvp", DEFAULT_KVP), "kvp")
    t_raw = body.get("time_s")
    if t_raw is None:
        t_raw = body.get("exposure_units", DEFAULT_TIME_S)
    time_s = _lim(t_raw, "time_s")
    if kind == "single_shot":
        angle = _lim(body.get("angle_deg", 0.0), "single_shot_angle_deg", "angle_deg")
        return {"angle_deg": angle, "stage_mm": st, **geo, "kvp": kvp, "time_s": time_s}
    if kind == "reference":
        return {"stage_mm": [0.0, 0.0, 0.0], **geo, "kvp": kvp, "time_s": time_s, "reference": True}
    if kind == "scout":
        return {"stage_mm": st, **geo, "kvp": kvp, "time_s": time_s}
    if body.get("trajectory") is not None:
        traj = _validate_trajectory(body["trajectory"], st, geo, kvp, time_s)
        return {"trajectory": traj, "n_projections": len(traj)}
    start = round(_in(_f(body.get("start_deg", 0.0), "start_deg"), *LIMITS["angle_deg"], "start_deg"), 6)
    end = round(_in(_f(body.get("end_deg", 360.0), "end_deg"), *LIMITS["angle_deg"], "end_deg"), 6)
    if not (0.0 < end - start <= LIMITS["max_span_deg"] + 1e-9):
        raise ParamError("need start_deg < end_deg with a span of at most 360 deg")
    n_raw = body.get("n_projections", 60)
    if isinstance(n_raw, bool) or not isinstance(n_raw, (int, float)) or int(n_raw) != n_raw:
        raise ParamError("n_projections must be an integer")
    n = int(_in(float(n_raw), *LIMITS["n_projections"], "n_projections"))
    return {"stage_mm": st, **geo, "start_deg": start, "end_deg": end, "n_projections": n, "kvp": kvp,
            "time_s": time_s}


def acquire_cost(n_projections: int, time_s: float = DEFAULT_TIME_S, kvp: float = DEFAULT_KVP) -> float:
    return round(ACQ_BASE_COST + ACQ_COST_PER_FRAME_UNIT * float(n_projections) * (float(kvp) / KVP_REF) ** 2 * float(time_s), 6)


def trajectory_cost(frames: list[dict[str, Any]]) -> float:
    dose = sum((float(f["kvp"]) / KVP_REF) ** 2 * float(f["time_s"]) for f in frames)
    return round(ACQ_BASE_COST + ACQ_COST_PER_FRAME_UNIT * dose, 6)


def quote(kind: str, params: dict[str, Any]) -> float:
    if kind in ("single_shot", "reference"):
        return SINGLE_SHOT_COST
    if kind == "scout":
        return SCOUT_COST
    if kind == "acquire":
        if "trajectory" in params:
            return trajectory_cost(params["trajectory"])
        return acquire_cost(params["n_projections"], params["time_s"], params["kvp"])
    if kind == "coarse":
        return COARSE_COST
    raise ParamError(f"unknown kind {kind!r}")
