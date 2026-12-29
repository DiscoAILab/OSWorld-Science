"""Procedural analytical phantoms built from closed-form primitives.

Coordinate convention
---------------------
All phantom coordinates are metric (mm) in a right-handed object frame ``(x, y, z)``:

* ``z`` is parallel to the scanner rotation axis (vertical, detector ``v``),
* the PCB lies in the ``x-y`` plane, ball layer centred on ``z = 0``,
* the PCB/BGA array is centred on the origin.

When exported to NIfTI via SimpleITK the object frame is used verbatim as the ITK
physical (LPS) frame, i.e. ``x -> L``, ``y -> P``, ``z -> S``.

Material exclusivity
--------------------
Every primitive owns exactly one material (``None`` == vacuum/void).  A primitive may
be *carved* out of a ``parent`` primitive that fully contains it (e.g. a void inside a
solder ball, a Cu via inside the FR4 board).  The occupied region of a primitive is its
own volume minus the volumes of its children, so materials never overlap.  The forward
projector exploits this: ``L[parent.material] -= L(child)`` per ray.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

# Material vocabulary (order defines path-length / attenuation table columns).
MATERIALS: tuple[str, ...] = ("fr4", "cu", "sn")
MATERIAL_LABELS: dict[str, int] = {name: i + 1 for i, name in enumerate(MATERIALS)}  # 0 == air/void

FAIL_VF_THRESHOLD: float = 0.25


# ---------------------------------------------------------------------------
# Primitives
# ---------------------------------------------------------------------------
@dataclass
class Primitive:
    """Base class for analytical solid primitives."""

    material: str | None
    parent: int | None = None
    tag: str = ""

    def aabb(self) -> tuple[np.ndarray, np.ndarray]:  # pragma: no cover - abstract
        raise NotImplementedError

    def volume(self) -> float:  # pragma: no cover - abstract
        raise NotImplementedError

    def contains(self, pts: np.ndarray) -> np.ndarray:  # pragma: no cover - abstract
        """Boolean inside-test for points ``(..., 3)``."""
        raise NotImplementedError

    def chord(self, o: np.ndarray, d: np.ndarray, t_max: np.ndarray) -> np.ndarray:  # pragma: no cover
        """Intersection length of segments ``o + t d, t in [0, t_max]`` (``d`` unit) with the primitive."""
        raise NotImplementedError

    def corners(self) -> np.ndarray:
        lo, hi = self.aabb()
        return np.array(
            [[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])],
            dtype=np.float64,
        )


def _clip_interval(t0: np.ndarray, t1: np.ndarray, t_max: np.ndarray) -> np.ndarray:
    return np.maximum(np.minimum(t1, t_max) - np.maximum(t0, 0.0), 0.0)


@dataclass
class Box(Primitive):
    """Box ``[lo, hi]`` (axis-aligned when ``rot_mat is None``, else rotated around its centre)."""

    lo: np.ndarray = field(default_factory=lambda: np.zeros(3))
    hi: np.ndarray = field(default_factory=lambda: np.ones(3))
    rot_mat: np.ndarray | None = None

    def aabb(self):
        lo, hi = np.asarray(self.lo, float), np.asarray(self.hi, float)
        if self.rot_mat is None:
            return lo, hi
        c = 0.5 * (lo + hi)
        h = 0.5 * (hi - lo)
        ext = np.abs(np.asarray(self.rot_mat, float)) @ h
        return c - ext, c + ext

    def volume(self) -> float:
        return float(np.prod(np.asarray(self.hi) - np.asarray(self.lo)))

    def contains(self, pts):
        if self.rot_mat is None:
            return np.all((pts >= self.lo) & (pts <= self.hi), axis=-1)
        c = 0.5 * (np.asarray(self.lo, float) + np.asarray(self.hi, float))
        h = 0.5 * (np.asarray(self.hi, float) - np.asarray(self.lo, float))
        loc = (pts - c) @ np.asarray(self.rot_mat, float)
        return np.all(np.abs(loc) <= h, axis=-1)

    def chord(self, o, d, t_max):
        if self.rot_mat is None:
            lo, hi = np.asarray(self.lo), np.asarray(self.hi)
            oo, dd_in = o, d
        else:
            c = 0.5 * (np.asarray(self.lo, float) + np.asarray(self.hi, float))
            h = 0.5 * (np.asarray(self.hi, float) - np.asarray(self.lo, float))
            lo, hi = -h, h
            R = np.asarray(self.rot_mat, float)
            oo = (o - c) @ R
            dd_in = d @ R
        dd = np.where(np.abs(dd_in) < 1e-12, 1e-12, dd_in)
        inv = 1.0 / dd
        ta = (lo - oo) * inv
        tb = (hi - oo) * inv
        t0 = np.minimum(ta, tb).max(axis=-1)
        t1 = np.maximum(ta, tb).min(axis=-1)
        return _clip_interval(t0, t1, t_max)


@dataclass
class CylinderZ(Primitive):
    """Right circular cylinder with axis parallel to ``z``."""

    center_xy: np.ndarray = field(default_factory=lambda: np.zeros(2))
    radius: float = 1.0
    z0: float = 0.0
    z1: float = 1.0

    def aabb(self):
        c = np.asarray(self.center_xy, float)
        r = self.radius
        return np.array([c[0] - r, c[1] - r, self.z0]), np.array([c[0] + r, c[1] + r, self.z1])

    def volume(self) -> float:
        return float(np.pi * self.radius**2 * (self.z1 - self.z0))

    def contains(self, pts):
        dx = pts[..., 0] - self.center_xy[0]
        dy = pts[..., 1] - self.center_xy[1]
        return (dx * dx + dy * dy <= self.radius**2) & (pts[..., 2] >= self.z0) & (pts[..., 2] <= self.z1)

    def chord(self, o, d, t_max):
        ox = o[..., 0] - self.center_xy[0]
        oy = o[..., 1] - self.center_xy[1]
        dx, dy, dz = d[..., 0], d[..., 1], d[..., 2]
        a = dx * dx + dy * dy
        b = ox * dx + oy * dy
        c = ox * ox + oy * oy - self.radius**2
        disc = b * b - a * c
        hit = (disc > 0.0) & (a > 1e-14)
        a_safe = np.where(hit, a, 1.0)
        sq = np.sqrt(np.where(hit, disc, 0.0))
        tr0 = np.where(hit, (-b - sq) / a_safe, 0.0)
        tr1 = np.where(hit, (-b + sq) / a_safe, 0.0)
        # Rays parallel to the axis: inside the disk for all t, else miss.
        par = a <= 1e-14
        inside_par = par & (c <= 0.0)
        tr0 = np.where(inside_par, -np.inf, tr0)
        tr1 = np.where(inside_par, np.inf, tr1)
        dz_s = np.where(np.abs(dz) < 1e-12, 1e-12, dz)
        za = (self.z0 - o[..., 2]) / dz_s
        zb = (self.z1 - o[..., 2]) / dz_s
        t0 = np.maximum(tr0, np.minimum(za, zb))
        t1 = np.minimum(tr1, np.maximum(za, zb))
        out = _clip_interval(t0, t1, t_max)
        return np.where(hit | inside_par, out, 0.0)


@dataclass
class Ellipsoid(Primitive):
    """Ellipsoid ``|R^T (x - c) / a| <= 1``; a sphere when all semi-axes are equal."""

    center: np.ndarray = field(default_factory=lambda: np.zeros(3))
    semi_axes: np.ndarray = field(default_factory=lambda: np.ones(3))
    rotation: np.ndarray = field(default_factory=lambda: np.eye(3))

    @property
    def bounding_radius(self) -> float:
        return float(np.max(self.semi_axes))

    def aabb(self):
        # Exact AABB of a rotated ellipsoid: half-extent_i = sqrt(sum_j (R_ij a_j)^2)
        ext = np.sqrt(((np.asarray(self.rotation) * np.asarray(self.semi_axes)[None, :]) ** 2).sum(axis=1))
        c = np.asarray(self.center, float)
        return c - ext, c + ext

    def volume(self) -> float:
        return float(4.0 / 3.0 * np.pi * np.prod(self.semi_axes))

    def _local(self, v):
        return (v @ np.asarray(self.rotation)) / np.asarray(self.semi_axes)

    def contains(self, pts):
        q = self._local(pts - np.asarray(self.center))
        return np.einsum("...i,...i->...", q, q) <= 1.0

    def chord(self, o, d, t_max):
        oq = self._local(o - np.asarray(self.center))
        dq = self._local(d)
        a = (dq * dq).sum(axis=-1)
        b = (oq * dq).sum(axis=-1)
        c = (oq * oq).sum(axis=-1) - 1.0
        disc = b * b - a * c
        hit = disc > 0.0
        sq = np.sqrt(np.where(hit, disc, 0.0))
        t0 = (-b - sq) / a
        t1 = (-b + sq) / a
        return np.where(hit, _clip_interval(t0, t1, t_max), 0.0)


@dataclass
class ClippedEllipsoid(Ellipsoid):
    """Ellipsoid clipped by two parallel planes ``z_lo <= z_local <= z_hi`` in its local frame."""

    z_lo: float = -1e9
    z_hi: float = 1e9

    def volume(self) -> float:
        a, b, c = (float(v) for v in self.semi_axes)
        z1 = max(-c, min(c, float(self.z_lo)))
        z2 = max(-c, min(c, float(self.z_hi)))
        if z2 <= z1:
            return 0.0
        return float(np.pi * a * b * ((z2 - z1) - (z2**3 - z1**3) / (3.0 * c * c)))

    def aabb(self):
        # Conservative tight-enough AABB along world axes using exact slab clip in local z.
        lo, hi = super().aabb()
        c = float(self.semi_axes[2])
        if np.allclose(self.rotation, np.eye(3), atol=1e-9):
            cz = float(self.center[2])
            lo[2] = max(lo[2], cz + max(-c, float(self.z_lo)))
            hi[2] = min(hi[2], cz + min(c, float(self.z_hi)))
        return lo, hi

    def contains(self, pts):
        loc = (pts - np.asarray(self.center)) @ np.asarray(self.rotation)
        q = loc / np.asarray(self.semi_axes)
        inside_e = np.einsum("...i,...i->...", q, q) <= 1.0
        return inside_e & (loc[..., 2] >= float(self.z_lo)) & (loc[..., 2] <= float(self.z_hi))

    def chord(self, o, d, t_max):
        R = np.asarray(self.rotation)
        cc = np.asarray(self.center)
        loc_o = (o - cc) @ R
        loc_d = d @ R
        sa = np.asarray(self.semi_axes)
        oq = loc_o / sa
        dq = loc_d / sa
        a = (dq * dq).sum(axis=-1)
        b = (oq * dq).sum(axis=-1)
        c = (oq * oq).sum(axis=-1) - 1.0
        disc = b * b - a * c
        hit = disc > 0.0
        sq = np.sqrt(np.where(hit, disc, 0.0))
        a_safe = np.where(hit & (a > 1e-14), a, 1.0)
        t0 = np.where(hit, (-b - sq) / a_safe, 0.0)
        t1 = np.where(hit, (-b + sq) / a_safe, 0.0)
        # Intersect with local z slab [z_lo, z_hi]
        dz = loc_d[..., 2]
        oz = loc_o[..., 2]
        par = np.abs(dz) < 1e-12
        dz_s = np.where(par, 1e-12, dz)
        za = (float(self.z_lo) - oz) / dz_s
        zb = (float(self.z_hi) - oz) / dz_s
        tz0 = np.where(par, np.where((oz >= self.z_lo) & (oz <= self.z_hi), -np.inf, np.inf), np.minimum(za, zb))
        tz1 = np.where(par, np.where((oz >= self.z_lo) & (oz <= self.z_hi), np.inf, -np.inf), np.maximum(za, zb))
        t0 = np.maximum(t0, tz0)
        t1 = np.minimum(t1, tz1)
        return np.where(hit, _clip_interval(t0, t1, t_max), 0.0)


@dataclass
class SphereCut(Ellipsoid):
    """Sphere (equal ``semi_axes``) intersected with half-spaces ``(x - center) . n_k <= h_k``.

    ``cuts`` is a ``(k, 4)`` array of rows ``[n_x, n_y, n_z, h]`` (``n`` unit).  Used to tile a fused
    pore cluster (union of pairwise-overlapping spheres) into *disjoint* pieces along the pairwise
    radical planes, so the carved-children projector (``L[parent] -= L(child)``) and the label
    painter stay exact.  ``volume()`` is closed-form, assuming the removed caps are pairwise
    disjoint (true for radical-plane cuts of a cluster with no triple overlaps).
    """

    cuts: np.ndarray = field(default_factory=lambda: np.zeros((0, 4)))

    @property
    def radius(self) -> float:
        return float(self.semi_axes[0])

    def volume(self) -> float:
        r = self.radius
        v = 4.0 / 3.0 * np.pi * r**3
        for h in np.asarray(self.cuts, dtype=np.float64).reshape(-1, 4)[:, 3]:
            hh = float(np.clip(h, -r, r))
            cap = r - hh  # height of the removed spherical cap
            v -= np.pi * cap * cap * (3.0 * r - cap) / 3.0
        return float(v)

    def contains(self, pts):
        inside = super().contains(pts)
        rel = pts - np.asarray(self.center)
        for row in np.asarray(self.cuts, dtype=np.float64).reshape(-1, 4):
            inside = inside & ((rel @ row[:3]) <= row[3])
        return inside

    def chord(self, o, d, t_max):
        oq = self._local(o - np.asarray(self.center))
        dq = self._local(d)
        a = (dq * dq).sum(axis=-1)
        b = (oq * dq).sum(axis=-1)
        c = (oq * oq).sum(axis=-1) - 1.0
        disc = b * b - a * c
        hit = disc > 0.0
        sq = np.sqrt(np.where(hit, disc, 0.0))
        t0 = (-b - sq) / a
        t1 = (-b + sq) / a
        rel_o = o - np.asarray(self.center)
        for row in np.asarray(self.cuts, dtype=np.float64).reshape(-1, 4):
            s0 = rel_o @ row[:3]
            sd = d @ row[:3]
            par = np.abs(sd) < 1e-12
            t_star = (row[3] - s0) / np.where(par, 1.0, sd)
            t1 = np.where(~par & (sd > 0.0), np.minimum(t1, t_star), t1)
            t0 = np.where(~par & (sd < 0.0), np.maximum(t0, t_star), t0)
            hit = hit & ~(par & (s0 > row[3]))
        return np.where(hit, _clip_interval(t0, t1, t_max), 0.0)


def sphere_lens_volume(r1: float, r2: float, d: float) -> float:
    """Closed-form volume of the intersection of two spheres (radii ``r1``, ``r2``, centre distance ``d``)."""
    r1, r2, d = float(r1), float(r2), float(d)
    if d >= r1 + r2:
        return 0.0
    if d <= abs(r1 - r2):
        return 4.0 / 3.0 * np.pi * min(r1, r2) ** 3
    return float(np.pi * (r1 + r2 - d) ** 2 * (d * d + 2.0 * d * (r1 + r2) - 3.0 * (r1 - r2) ** 2) / (12.0 * d))


def sphere(center, radius: float, material: str | None, parent: int | None = None, tag: str = "") -> Ellipsoid:
    return Ellipsoid(
        material=material,
        parent=parent,
        tag=tag,
        center=np.asarray(center, dtype=np.float64),
        semi_axes=np.full(3, float(radius)),
        rotation=np.eye(3),
    )


# ---------------------------------------------------------------------------
# Phantoms
# ---------------------------------------------------------------------------
@dataclass
class Phantom:
    """Generic analytical phantom: a flat list of (possibly carved) primitives."""

    primitives: list[Primitive]
    seed: int | None = None
    name: str = "phantom"
    metadata: dict[str, Any] = field(default_factory=dict)
    materials: tuple[str, ...] = MATERIALS

    def __post_init__(self) -> None:
        self.validate_hierarchy()

    def validate_hierarchy(self) -> None:
        for i, p in enumerate(self.primitives):
            if p.material is not None and p.material not in self.materials:
                raise ValueError(f"primitive {i} ({p.tag}) has unknown material {p.material!r}")
            if p.parent is not None:
                if not (0 <= p.parent < i):
                    raise ValueError(f"primitive {i} ({p.tag}) parent must precede it")
                plo, phi = self.primitives[p.parent].aabb()
                lo, hi = p.aabb()
                if np.any(lo < plo - 1e-9) or np.any(hi > phi + 1e-9):
                    raise ValueError(f"primitive {i} ({p.tag}) is not contained in its parent AABB")

    def material_index(self, material: str | None) -> int:
        return -1 if material is None else self.materials.index(material)

    def bounds(self) -> tuple[np.ndarray, np.ndarray]:
        los, his = zip(*(p.aabb() for p in self.primitives))
        return np.min(los, axis=0), np.max(his, axis=0)

    def children(self) -> dict[int, list[int]]:
        out: dict[int, list[int]] = {}
        for i, p in enumerate(self.primitives):
            if p.parent is not None:
                out.setdefault(p.parent, []).append(i)
        return out

    def material_label_at(self, pts: np.ndarray) -> np.ndarray:
        """Material label (0 = air/void, 1.. = ``MATERIALS``) at points ``(..., 3)``.

        Primitives are painted in order; children (which follow their parents) overwrite.
        """
        pts = np.asarray(pts, dtype=np.float64)
        lab = np.zeros(pts.shape[:-1], dtype=np.uint8)
        for p in self.primitives:
            m = p.contains(pts)
            lab[m] = 0 if p.material is None else self.materials.index(p.material) + 1
        return lab

    def occupancy_count(self, pts: np.ndarray) -> np.ndarray:
        """Number of primitives whose *occupied* (carved) region contains each point.

        For a consistent phantom this is <= 1 everywhere (``0`` for air/voids).
        """
        pts = np.asarray(pts, dtype=np.float64)
        inside = [p.contains(pts) for p in self.primitives]
        kids = self.children()
        cnt = np.zeros(pts.shape[:-1], dtype=np.int32)
        for i, p in enumerate(self.primitives):
            if p.material is None:
                continue
            occ = inside[i].copy()
            for k in kids.get(i, []):
                occ &= ~inside[k]
            cnt += occ
        return cnt


@dataclass
class BallSpec:
    ball_id: int
    name: str
    row: int
    col: int
    center: np.ndarray
    radius: float
    primitive_index: int
    void_indices: list[int]
    category: str  # "failing" | "micro" | "solid"
    v_envelope_mm3: float
    v_void_mm3: float

    @property
    def void_fraction(self) -> float:
        return self.v_void_mm3 / self.v_envelope_mm3

    @property
    def failing(self) -> bool:
        return self.void_fraction > FAIL_VF_THRESHOLD


@dataclass
class PCBPhantom(Phantom):
    """PCB + BGA package phantom with per-ball void ground truth."""

    balls: list[BallSpec] = field(default_factory=list)

    def ground_truth_metrics(self) -> list[dict[str, Any]]:
        return [
            {
                "ball_id": b.ball_id,
                "name": b.name,
                "row": b.row,
                "col": b.col,
                "center_mm": [float(v) for v in b.center],
                "radius_mm": float(b.radius),
                "category": b.category,
                "envelope_volume_mm3": float(b.v_envelope_mm3),
                "void_volume_mm3": float(b.v_void_mm3),
                "void_fraction": float(b.void_fraction),
                "failing": bool(b.failing),
            }
            for b in self.balls
        ]


def _random_rotation(rng: np.random.Generator) -> np.ndarray:
    q = rng.normal(size=4)
    q /= np.linalg.norm(q)
    w, x, y, z = q
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]
    )


def _place_voids(
    rng: np.random.Generator,
    ball_center: np.ndarray,
    ball_radius: float,
    target_vf: float,
    kind: str,
    margin_frac: float = 0.04,
    max_tries: int = 8000,
    ball_vol: float | None = None,
) -> list[tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """Return ``[(center, semi_axes, rotation), ...]`` of non-overlapping voids fully inside the ball.

    Containment / non-overlap are guaranteed conservatively via bounding spheres of radius ``ball_radius``.
    The total void volume equals ``target_vf * (ball_vol or 4/3*pi*R^3)`` exactly.
    """
    R = ball_radius
    r_in = R * (1.0 - margin_frac)
    r_vol = (3.0 * ball_vol / (4.0 * np.pi)) ** (1.0 / 3.0) if ball_vol is not None else R
    if kind == "failing":
        # One dominant (randomly oriented, mildly ellipsoidal) gas void: at VF > 0.25 it
        # occupies the core, leaving no room for additional disjoint satellites.
        w = np.array([1.0])
    elif kind == "crack":
        # Flattened pad-interface delamination crack (aspect ~2.3:1, shallow tilt)
        w = np.array([1.0])
    elif kind == "hybrid":
        # Dominant void (~0.22) + 5 micro-pores (~0.055) = ~0.275 > 0.25 (missing micro flips verdict!)
        n_m = 5
        wm = rng.uniform(0.75, 1.25, size=n_m)
        wm = 0.20 * wm / wm.sum()
        w = np.concatenate([[0.80], wm])
    else:  # micro-voids: 5-7 small pores near the resolution limit (r ~ 38-48 um)
        n = int(rng.integers(5, 8))
        w = rng.uniform(0.65, 1.35, size=n)
    w = w / w.sum()
    vf_parts = target_vf * w

    for _ in range(50):
        placed: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
        ok = True
        for vf in sorted(vf_parts, reverse=True):
            r_eq = r_vol * vf ** (1.0 / 3.0)
            if kind == "crack" and vf == max(vf_parts):
                a0 = min(1.22, max(1.01, 0.90 * r_in / r_eq))
                a1 = min(1.16, max(1.01, a0 * 0.95))
                aspect = np.array([a0, a1, 1.0 / (a0 * a1)])
                tilt = np.deg2rad(float(rng.uniform(-12.0, 12.0)))
                ct, st = np.cos(tilt), np.sin(tilt)
                rot = np.array([[ct, 0.0, st], [0.0, 1.0, 0.0], [-st, 0.0, ct]])
            elif kind == "failing" and vf == max(vf_parts):
                max_a = max(1.0, 0.92 * r_in / r_eq)
                aspect = rng.uniform(min(0.88, max_a), min(1.12, max_a), size=3)
                aspect /= np.prod(aspect) ** (1.0 / 3.0)
                if float(aspect.max()) * r_eq >= r_in:
                    aspect = np.ones(3)
                rot = _random_rotation(rng)
            else:
                aspect = np.ones(3)
                rot = np.eye(3)
            semi = r_eq * aspect
            rb = float(semi.max())
            slack = r_in - rb
            if slack <= 0:
                ok = False
                break
            for _try in range(max_tries // 50):
                off = rng.uniform(-1.0, 1.0, size=3)
                nrm = np.linalg.norm(off)
                if nrm > 1.0 or nrm < 1e-6:
                    continue
                if kind == "hybrid" and vf == max(vf_parts):
                    off = off / nrm * rng.uniform(0.85, 0.98)
                elif kind == "crack" and vf == max(vf_parts):
                    off = np.array([rng.uniform(-0.20, 0.20), rng.uniform(-0.20, 0.20), rng.choice([-1.0, 1.0]) * rng.uniform(0.65, 0.88)])
                    off = off / max(1.0, float(np.linalg.norm(off)) / 0.95)
                c = ball_center + off * slack
                if all(np.linalg.norm(c - pc) >= rb + float(ps.max()) + 0.012 * R for pc, ps, _ in placed):
                    placed.append((c, semi, rot))
                    break
            else:
                ok = False
                break
        if ok:
            return placed
    raise RuntimeError("failed to place voids; relax constraints")


def _fused_cluster_unit(rng: np.random.Generator, n_sph: int) -> tuple[np.ndarray, np.ndarray, float] | None:
    """Unit-hub (``r0 = 1``) non-collinear fused pore cluster in a ball-local frame.

    A hub sphere plus ``n_sph - 1`` satellites, each overlapping *only* the hub (satellites are
    mutually disjoint, so there are no triple overlaps).  Satellites lie near the local ``x-y``
    (pad) plane, at a 85-135 deg opening angle, giving a V-shaped (non-convex) pore.
    Returns ``(centers (n, 3), radii (n,), union_volume)``, hub first.
    """
    n_sat = n_sph - 1
    k = rng.uniform(0.48, 0.66, size=n_sat)  # satellite / hub radius ratio
    u = rng.uniform(0.74, 0.86, size=n_sat)  # centre distance / (r0 + r_i): partial overlap
    d = u * (1.0 + k)
    az0 = float(rng.uniform(0.0, 2.0 * np.pi))
    opening = np.deg2rad(float(rng.uniform(85.0, 135.0)))
    dirs = []
    for i in range(n_sat):
        az = az0 + (opening if i == 1 else 0.0)
        el = np.deg2rad(float(rng.uniform(-14.0, 14.0)))
        dirs.append(np.array([np.cos(el) * np.cos(az), np.cos(el) * np.sin(az), np.sin(el)]))
    centers = np.vstack([np.zeros(3)] + [d[i] * dirs[i] for i in range(n_sat)])
    radii = np.concatenate([[1.0], k])
    # Satellites must be disjoint (no triple overlap) with a visible neck between them.
    for i in range(1, n_sph):
        for j in range(i + 1, n_sph):
            if np.linalg.norm(centers[i] - centers[j]) < radii[i] + radii[j] + 0.18:
                return None
    vol = 4.0 / 3.0 * np.pi * float(np.sum(radii**3))
    vol -= sum(sphere_lens_volume(1.0, k[i], d[i]) for i in range(n_sat))
    return centers, radii, float(vol)


def _cluster_pieces(centers: np.ndarray, radii: np.ndarray) -> list[np.ndarray]:
    """Radical-plane cuts tiling a hub+satellite cluster into disjoint pieces (one ``(k, 4)`` array per sphere)."""
    cuts: list[list[np.ndarray]] = [[] for _ in range(len(radii))]
    for i in range(1, len(radii)):
        dv = centers[i] - centers[0]
        dist = float(np.linalg.norm(dv))
        n = dv / dist
        x0 = (dist * dist + radii[0] ** 2 - radii[i] ** 2) / (2.0 * dist)  # radical plane, from the hub centre
        if not (-radii[0] < x0 < radii[0] and -radii[i] < dist - x0 < radii[i]):
            raise RuntimeError("degenerate fused-pore overlap")
        cuts[0].append(np.array([n[0], n[1], n[2], x0]))
        cuts[i].append(np.array([-n[0], -n[1], -n[2], dist - x0]))
    return [np.array(c, dtype=np.float64).reshape(-1, 4) for c in cuts]


def _place_irregular_voids(
    rng: np.random.Generator,
    ball_prim: Ellipsoid,
    v_env: float,
    target_vf: float | None,
    n_cluster: int,
    n_pores: int,
    pore_r: tuple[float, float],
    with_cap: bool,
    max_tries: int = 4000,
) -> list[Primitive]:
    """Fused pore cluster + sub-resolution pores (+ optional pad-interface cap void) strictly inside a ball.

    All pieces are pairwise disjoint (the cluster is tiled along its radical planes), so the total
    void volume is exactly ``sum(prim.volume())`` == spheres - closed-form lenses (+ pores + cap).
    ``target_vf`` (None: pores/cap only) is hit exactly by solving the cluster hub radius.
    """
    center = np.asarray(ball_prim.center, dtype=np.float64)
    rot = np.asarray(ball_prim.rotation, dtype=np.float64)
    semi = np.asarray(ball_prim.semi_axes, dtype=np.float64)
    clipped = isinstance(ball_prim, ClippedEllipsoid)
    z_clip = float(min(ball_prim.z_hi, -ball_prim.z_lo)) if clipped else float(semi[2])
    lim_r = 0.95 * float(semi.min())
    lim_z = 0.95 * z_clip
    gap = 0.035  # surface gap between separate cavities (> 2 grid cells of the 16 um grader grid)

    def _fits(p: np.ndarray, r: float) -> bool:
        return float(np.linalg.norm(p)) + r <= lim_r and abs(float(p[2])) + r <= lim_z

    def _world(p: np.ndarray) -> np.ndarray:
        return center + rot @ p

    for attempt in range(max_tries):
        n_p = max(0, n_pores - attempt // 600)
        placed: list[tuple[np.ndarray, float]] = []  # bounding spheres (local) of placed cavities
        prims: list[Primitive] = []
        v_fixed = 0.0
        # (1) Pad-interface cap void on the flat (truncated) face.
        if with_cap and clipped and attempt < max_tries // 2:
            sign_z = 1.0 if rng.integers(0, 2) == 0 else -1.0
            rxy = float(rng.uniform(0.045, 0.070))
            rzc = float(rng.uniform(0.024, 0.034))
            off = np.array([rng.uniform(-0.012, 0.012), rng.uniform(-0.012, 0.012),
                            sign_z * (z_clip - 0.65 * rzc)])
            ok_cap = True
            for s in np.linspace(-1.0, 0.65, 12):  # lateral containment at every depth of the cap
                zl = abs(float(off[2]) + sign_z * s * rzc)
                rad_cap = rxy * np.sqrt(max(0.0, 1.0 - s * s)) + float(np.hypot(off[0], off[1]))
                rad_ball = 0.95 * float(min(semi[0], semi[1])) * np.sqrt(max(0.0, 1.0 - (zl / semi[2]) ** 2))
                if rad_cap > rad_ball:
                    ok_cap = False
                    break
            if ok_cap:
                cap = ClippedEllipsoid(material=None, tag="interfacial_cap", center=_world(off),
                                       semi_axes=np.array([rxy, rxy, rzc]), rotation=rot,
                                       z_lo=(-rzc if sign_z > 0 else -0.65 * rzc),
                                       z_hi=(0.65 * rzc if sign_z > 0 else rzc))
                prims.append(cap)
                placed.append((off, rxy))
                v_fixed += cap.volume()
        # (2) Sub-resolution pore radii (volume known before the cluster is solved).
        pr = rng.uniform(pore_r[0], pore_r[1], size=n_p) if n_p else np.zeros(0)
        v_fixed += float(np.sum(4.0 / 3.0 * np.pi * pr**3))
        # (3) Fused cluster, hub radius solved for the exact target volume.
        if target_vf is not None and n_cluster >= 2:
            unit = _fused_cluster_unit(rng, n_cluster)
            if unit is None:
                continue
            uc, ur, uvol = unit
            v_cl = target_vf * v_env - v_fixed
            if v_cl <= 0.0:
                continue
            r0 = (v_cl / uvol) ** (1.0 / 3.0)
            cc, rr = uc * r0, ur * r0
            # Centre the cluster's bounding box, then jitter within the remaining slack.
            mid = 0.5 * ((cc - rr[:, None]).min(axis=0) + (cc + rr[:, None]).max(axis=0))
            shift = -mid + rng.uniform(-0.02, 0.02, size=3) * np.array([1.0, 1.0, 0.5])
            cc = cc + shift
            if not all(_fits(cc[i], rr[i]) for i in range(len(rr))):
                continue
            if any(np.linalg.norm(cc[i] - pc) < rr[i] + pr_ + gap for i in range(len(rr)) for pc, pr_ in placed):
                continue
            for i, ct in enumerate(_cluster_pieces(cc, rr)):
                prims.append(SphereCut(material=None, tag="fused" if i == 0 else "fused_lobe",
                                       center=_world(cc[i]), semi_axes=np.full(3, rr[i]), rotation=np.eye(3),
                                       cuts=np.column_stack([ct[:, :3] @ rot.T, ct[:, 3]]) if len(ct) else ct))
            placed.extend((cc[i], float(rr[i])) for i in range(len(rr)))
        elif target_vf is not None:
            continue
        # (4) Sub-resolution pores in the remaining room (e.g. the notch of the V-shaped cluster).
        ok = True
        for r_p in sorted(pr, reverse=True):
            for _ in range(400):
                p = rng.uniform(-lim_r, lim_r, size=3)
                if _fits(p, r_p) and all(np.linalg.norm(p - pc) >= r_p + pr_ + gap for pc, pr_ in placed):
                    placed.append((p, float(r_p)))
                    prims.append(sphere(_world(p), float(r_p), None, tag="subres"))
                    break
            else:
                ok = False
                break
        if ok:
            return prims
    raise RuntimeError("failed to place irregular voids; relax constraints")


def generate_pcb_bga_phantom(
    seed: int,
    grid_n: int = 4,
    layout_seed: int | None = None,
    pitch_mm: float = 1.10,
    ball_radius_mm: float = 0.25,
    board_size_mm: float = 8.5,
    board_thickness_mm: float = 0.8,
    package_thickness_mm: float = 0.35,
    pad_thickness_mm: float = 0.035,
    micro_only: bool = False,
    crack_mode: bool = False,
    all_pass: bool = False,
    borderline_vf: bool = False,
    interfacial_voids: bool = False,
    ball_truncation: bool = False,
    void_shape: bool = False,
    interfacial_cap_voids: bool = False,
    irregular_voids: bool = False,
    subres_micro_voids: bool = False,
) -> PCBPhantom:
    """Procedural PCB/BGA phantom.

    ``layout_seed`` (default ``seed``) controls the geometric layout (jitter, vias, traces);
    ``seed`` controls the defect distribution, enabling paired "same layout, different
    defects" seeds.

    Defects: 1-2 failing balls (``VF in [0.28, 0.42]``), exactly 1 micro-void ball
    (``VF in [0.09, 0.14]``), the remaining balls are solid distractors (``VF == 0``).

    Opt-in hardening (independent stream ``SeedSequence([seed, 4])``; off == legacy output):

    * ``irregular_voids``: failing balls carry a fused, non-convex V-shaped pore cluster (hub +
      2 overlapping lobes, pairwise overlaps only) at ``VF in [0.265, 0.295]``; the first micro
      ball becomes a borderline *passing* ball (``VF in [0.195, 0.230]``) with the same morphology,
      so convex-hull / ellipsoid-fit volume over-estimation flips its verdict.
    * ``subres_micro_voids``: micro pores of radius 18-26 um (partial-volume washout at a single
      wide ~37 um/px scan; resolved by a targeted M >= 4.5 ROI scan).
    """
    if grid_n not in (3, 4):
        raise ValueError("grid_n must be 3 or 4")
    lay = np.random.default_rng(np.random.SeedSequence([int(layout_seed if layout_seed is not None else seed), 1]))
    dfx = np.random.default_rng(np.random.SeedSequence([int(seed), 2]))
    hrd = np.random.default_rng(np.random.SeedSequence([int(seed), 3]))
    irr = (np.random.default_rng(np.random.SeedSequence([int(seed), 4]))
           if (irregular_voids or subres_micro_voids) else None)
    borderline_made = False

    R0 = ball_radius_mm
    # Unknown board mounting pose (in-plane rotation 4-14 deg + xyz shift) from layout_seed.
    board_rot_deg = float(lay.choice([-1.0, 1.0]) * lay.uniform(4.0, 14.0))
    board_shift = np.array([float(lay.uniform(-0.35, 0.35)), float(lay.uniform(-0.35, 0.35)), float(lay.uniform(-0.03, 0.03))])
    rot_rad = np.deg2rad(board_rot_deg)
    ca, sa = float(np.cos(rot_rad)), float(np.sin(rot_rad))

    def _pose_xy(xy: np.ndarray) -> np.ndarray:
        x, y = float(xy[0]), float(xy[1])
        return np.array([ca * x - sa * y + board_shift[0], sa * x + ca * y + board_shift[1]], dtype=np.float64)

    dz_b = float(board_shift[2])
    warp_amp = float(lay.choice([-1.0, 1.0]) * lay.uniform(0.06, 0.10))
    max_warp = abs(warp_amp) + 0.045
    z_pad_bot_top = -R0 - 0.004 + dz_b - max_warp  # board/package cleared for saddle warpage + non-spherical balls
    z_board_top = z_pad_bot_top - pad_thickness_mm
    z_board_bot = z_board_top - board_thickness_mm
    z_pad_top_bot = R0 + 0.004 + dz_b + max_warp
    z_pkg_bot = z_pad_top_bot + pad_thickness_mm
    z_pkg_top = z_pkg_bot + package_thickness_mm

    half_arr = 0.5 * (grid_n - 1) * pitch_mm
    pkg_half = half_arr + 0.5 * pitch_mm + 0.15

    prims: list[Primitive] = []
    hb = 0.5 * board_size_mm
    board_idx = len(prims)
    prims.append(Box(material="fr4", tag="board",
                     lo=np.array([-hb + board_shift[0], -hb + board_shift[1], z_board_bot]),
                     hi=np.array([hb + board_shift[0], hb + board_shift[1], z_board_top])))
    pkg_idx = len(prims)
    prims.append(
        Box(material="fr4", tag="package",
            lo=np.array([-pkg_half + board_shift[0], -pkg_half + board_shift[1], z_pkg_bot]),
            hi=np.array([pkg_half + board_shift[0], pkg_half + board_shift[1], z_pkg_top]))
    )

    # --- Cu vias through the board (interstitial positions) -----------------
    via_xy: list[np.ndarray] = []
    inter = [(-half_arr - 0.5 * pitch_mm) + k * pitch_mm for k in range(grid_n + 1)]
    cand = [np.array([x, y]) for x in inter for y in inter]
    lay.shuffle(cand)
    n_vias = int(lay.integers(grid_n + 2, 2 * grid_n + 2))
    via_r = 0.09
    for c in cand[:n_vias]:
        c = _pose_xy(c + lay.uniform(-0.05, 0.05, size=2))
        via_xy.append(c)
        prims.append(CylinderZ(material="cu", parent=board_idx, tag="via", center_xy=c, radius=via_r, z0=z_board_bot, z1=z_board_top))

    # --- Inner-layer Cu traces inside the board (avoid vias) ----------------
    trace_w, trace_t = 0.08, 0.03
    inner_z = [z_board_top - board_thickness_mm / 3.0, z_board_top - 2.0 * board_thickness_mm / 3.0]
    n_traces, tries = 0, 0
    trace_rects: list[tuple[np.ndarray, np.ndarray, float]] = []
    while n_traces < 6 and tries < 500:
        tries += 1
        along_x = bool(lay.integers(0, 2))
        length = lay.uniform(1.0, 2.5)
        c = lay.uniform(-half_arr - 0.6, half_arr + 0.6, size=2)
        zc = inner_z[int(lay.integers(0, 2))]
        half = np.array([length / 2, trace_w / 2]) if along_x else np.array([trace_w / 2, length / 2])
        lo2, hi2 = c - half, c + half
        lo2_p = _pose_xy(lo2)
        hi2_p = _pose_xy(hi2)
        lo2_b = np.minimum(lo2_p, hi2_p)
        hi2_b = np.maximum(lo2_p, hi2_p)
        if any(
            (lo2_b[0] - via_r - 0.03 < v[0] < hi2_b[0] + via_r + 0.03) and (lo2_b[1] - via_r - 0.03 < v[1] < hi2_b[1] + via_r + 0.03)
            for v in via_xy
        ):
            continue
        if np.any(lo2_b < -hb + board_shift[:2]) or np.any(hi2_b > hb + board_shift[:2]):
            continue
        if any(
            abs(zc - zt) < trace_t + 1e-6 and np.all(lo2_b - 0.03 < thi) and np.all(hi2_b + 0.03 > tlo)
            for tlo, thi, zt in trace_rects
        ):
            continue  # keep traces on the same layer disjoint
        trace_rects.append((lo2_b, hi2_b, zc))
        prims.append(
            Box(
                material="cu",
                parent=board_idx,
                tag="trace",
                lo=np.array([lo2_b[0], lo2_b[1], zc - trace_t / 2]),
                hi=np.array([hi2_b[0], hi2_b[1], zc + trace_t / 2]),
            )
        )
        n_traces += 1

    # --- Defect assignment ---------------------------------------------------
    n_balls = grid_n * grid_n
    if all_pass:
        n_fail = 0
        n_micro = 1
    elif borderline_vf:
        n_fail = 2
        n_micro = 2
    elif micro_only:
        n_fail = 1
        n_micro = 2 if grid_n == 3 else 3
    elif crack_mode:
        n_fail = 3
        n_micro = 1 if grid_n == 3 else int(dfx.integers(1, 3))
    else:
        n_fail = int(dfx.integers(2, 4))
        n_micro = 1 if grid_n == 3 else int(dfx.integers(1, 3))
    categories = ["solid"] * n_balls
    if grid_n == 4 and (n_fail + n_micro) >= 2:
        # Spread defects across opposite corners so 2 centered scans cannot cover everything.
        tl = [0, 1, 4, 5]
        br = [10, 11, 14, 15]
        p_tl = int(dfx.choice(tl))
        p_br = int(dfx.choice(br))
        rest = [i for i in range(n_balls) if i not in (p_tl, p_br)]
        dfx.shuffle(rest)
        picked = [p_tl, p_br] + rest[: (n_fail + n_micro - 2)]
        dfx.shuffle(picked)
        for k in picked[:n_fail]:
            categories[k] = "failing"
        for k in picked[n_fail:]:
            categories[k] = "micro"
    else:
        order = dfx.permutation(n_balls)
        for k in order[:n_fail]:
            categories[k] = "failing"
        for k in order[n_fail : n_fail + n_micro]:
            categories[k] = "micro"

    solid_idxs = [i for i, cat in enumerate(categories) if cat == "solid"]
    dfx.shuffle(solid_idxs)
    small_distractor = solid_idxs[0] if len(solid_idxs) >= 1 else -1
    cu_distractor = solid_idxs[1] if len(solid_idxs) >= 2 else -1

    # --- Balls, pads, voids -------------------------------------------------
    balls: list[BallSpec] = []
    row_names = "ABCD"
    pad_r = 0.20
    fail_targets: list[float] = []
    for f_i in range(n_fail):
        if f_i == 0:
            # Hybrid threshold ball: dominant (~0.22) + micro-pores (~0.06) -> ~0.28 > 0.25
            fail_targets.append(float(dfx.uniform(0.270, 0.290)))
        else:
            fail_targets.append(float(dfx.uniform(0.30, 0.42)))
    fail_cursor = 0
    for idx in range(n_balls):
        r, c = divmod(idx, grid_n)
        x = -half_arr + c * pitch_mm + lay.uniform(-0.01, 0.01)
        y = half_arr - r * pitch_mm + lay.uniform(-0.01, 0.01)
        xy = _pose_xy(np.array([x, y]))
        R = R0 * (1.0 + lay.uniform(-0.012, 0.012))  # stays within the 4 um pad clearances
        if idx == small_distractor:
            R = R0 * 0.84  # smaller-radius solid distractor mimicking coarse-scan deficit
        warp_local = float(np.clip(warp_amp * ((x / 1.5) ** 2 - 0.5 * (y / 1.5) ** 2), -max_warp + 0.035, max_warp - 0.035))
        dz_w = dz_b + warp_local
        center = np.array([xy[0], xy[1], dz_w])
        # Non-spherical reflow solder joint: tri-axial deformation, warpage-coupled slump/stretch, and 4-10 deg shear tilt
        # Always draw from `lay` unconditionally so `layout_seed` determines ball poses independently of `seed`.
        rx = R * float(lay.uniform(0.95, 1.09))
        ry = R * float(lay.uniform(0.95, 1.09))
        rz = R * float(lay.uniform(0.94, 0.97) if warp_local < 0 else lay.uniform(1.02, 1.08))
        tilt_rad = np.deg2rad(float(lay.uniform(4.0, 10.0)))
        phi_t = float(lay.uniform(0.0, 2.0 * np.pi))
        skew_xy = lay.uniform(-0.022, 0.022, size=2)
        if idx == small_distractor:
            rx = ry = rz = R
            rot_ball = np.eye(3)
            skew_xy = np.zeros(2)
        else:
            if categories[idx] == "failing" and fail_cursor == 0:
                rx, ry, rz = max(rx, 0.98 * R), max(ry, 0.98 * R), max(rz, 0.98 * R)
                rx, ry, rz = min(rx, 1.04 * R), min(ry, 1.04 * R), min(rz, 1.04 * R)
            ax = np.array([np.cos(phi_t), np.sin(phi_t), 0.0])
            ct_b, st_b = float(np.cos(tilt_rad)), float(np.sin(tilt_rad))
            K = np.array([[0.0, -ax[2], ax[1]], [ax[2], 0.0, -ax[0]], [-ax[1], ax[0], 0.0]])
            rot_ball = np.eye(3) + st_b * K + (1.0 - ct_b) * (K @ K)
        if ball_truncation:
            trunc_f = float(hrd.uniform(0.86, 0.92))
            z_clip = trunc_f * rz
            ball_prim = ClippedEllipsoid(material="sn", tag=f"ball:{idx}", center=center,
                                         semi_axes=np.array([rx, ry, rz], dtype=np.float64), rotation=rot_ball,
                                         z_lo=-z_clip, z_hi=z_clip)
            # Seat pads at the exact clipped-cap plane (no wedge air gap on tilted balls).
            hz = float(z_clip * abs(rot_ball[2, 2]))
            prims.append(CylinderZ(material="cu", tag=f"pad_bot:{idx}", center_xy=center[:2] - 0.5 * skew_xy, radius=pad_r,
                                   z0=z_board_top, z1=dz_w - hz))
            prims.append(CylinderZ(material="cu", tag=f"pad_top:{idx}", center_xy=center[:2] + 0.5 * skew_xy, radius=pad_r,
                                   z0=dz_w + hz, z1=z_pkg_bot))
        else:
            ball_prim = Ellipsoid(material="sn", tag=f"ball:{idx}", center=center,
                                  semi_axes=np.array([rx, ry, rz], dtype=np.float64), rotation=rot_ball)
            hz = float(ball_prim.aabb()[1][2] - center[2])
            prims.append(CylinderZ(material="cu", tag=f"pad_bot:{idx}", center_xy=center[:2] - 0.5 * skew_xy, radius=pad_r,
                                   z0=z_board_top, z1=dz_w - hz - 0.004))
            prims.append(CylinderZ(material="cu", tag=f"pad_top:{idx}", center_xy=center[:2] + 0.5 * skew_xy, radius=pad_r,
                                   z0=dz_w + hz + 0.004, z1=z_pkg_bot))
        b_idx = len(prims)
        prims.append(ball_prim)
        if idx == cu_distractor:
            # Cu-core distractor: lower attenuation than Sn in coarse scan, zero gas void
            prims.append(sphere(center, min(0.145, min(rx, ry, rz) * 0.65), "cu", parent=b_idx, tag=f"cu_core:{idx}"))
        cat = categories[idx]
        void_ids: list[int] = []
        v_env = float(ball_prim.volume())
        r_safe = float(min(rx, ry, rz))
        if cat != "solid":
            if cat == "failing":
                is_hybrid = (fail_cursor == 0) and not crack_mode and not borderline_vf
                is_crack = crack_mode or ((fail_cursor == 1) and not borderline_vf)
                target = float(dfx.uniform(0.275, 0.305)) if borderline_vf else fail_targets[fail_cursor]
                fail_cursor += 1
                place_kind = "hybrid" if is_hybrid else ("crack" if is_crack else "failing")
            elif borderline_vf:
                target = float(dfx.uniform(0.195, 0.225))
                place_kind = "failing"
            else:
                target = float(dfx.uniform(0.035, 0.060))
                place_kind = "micro"
            irr_plan = None  # (target_vf | None, n_cluster, n_pores)
            if irr is not None:
                if cat == "failing" and irregular_voids:
                    irr_plan = (float(irr.uniform(0.265, 0.295)), 3, 0)
                elif cat != "failing" and irregular_voids and not borderline_made:
                    borderline_made = True
                    irr_plan = (float(irr.uniform(0.195, 0.230)), 3, int(irr.integers(2, 5)) if subres_micro_voids else 0)
                elif cat != "failing" and subres_micro_voids:
                    irr_plan = (None, 0, int(irr.integers(10, 16)))
            if irr_plan is not None:
                for vp in _place_irregular_voids(irr, ball_prim, v_env, irr_plan[0], irr_plan[1], irr_plan[2],
                                                 (0.018, 0.026), with_cap=interfacial_cap_voids):
                    vp.parent = b_idx
                    vp.tag = f"void:{idx}:{vp.tag}"
                    void_ids.append(len(prims))
                    prims.append(vp)
                if irr_plan[0] is not None:
                    v_now = float(sum(prims[i].volume() for i in void_ids))
                    if abs(v_now / v_env - irr_plan[0]) > 1e-9:
                        raise RuntimeError(f"irregular void volume mismatch on ball {idx}")
            placed_voids = [] if irr_plan is not None else _place_voids(dfx, center, r_safe, target, place_kind, ball_vol=v_env)
            final_voids: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
            for vi_k, (vc, vs, vr) in enumerate(placed_voids):
                vc_use = np.asarray(vc, dtype=np.float64).copy()
                vs_use = np.asarray(vs, dtype=np.float64).copy()
                # If truncated ball, ensure void stays strictly inside z_clip slab
                if isinstance(ball_prim, ClippedEllipsoid):
                    max_r_now = float(np.max(vs_use))
                    lim_z = float(ball_prim.z_hi) * 0.96 - max_r_now
                    if lim_z > 0.0:
                        loc_vc = (vc_use - center) @ rot_ball
                        if abs(float(loc_vc[2])) > lim_z:
                            loc_vc[2] = float(np.sign(loc_vc[2]) * lim_z)
                            vc_use = center + rot_ball @ loc_vc
                if void_shape:
                    ar = float(hrd.uniform(0.70, 1.40))
                    vs_cand = np.array([vs_use[0] * (ar ** (-1.0 / 3.0)), vs_use[1] * (ar ** (-1.0 / 3.0)), vs_use[2] * (ar ** (2.0 / 3.0))])
                    max_r_cand = float(np.max(vs_cand))
                    inside_ok = (np.linalg.norm(vc_use - center) + max_r_cand < r_safe * 0.94)
                    if inside_ok and isinstance(ball_prim, ClippedEllipsoid):
                        loc_vc = (vc_use - center) @ rot_ball
                        inside_ok = (abs(float(loc_vc[2])) + max_r_cand < float(ball_prim.z_hi) * 0.96)
                    no_ov_prev = all(np.linalg.norm(vc_use - fvc) > max_r_cand + float(np.max(fvs)) + 0.002 for fvc, fvs, _ in final_voids)
                    no_ov_next = all(np.linalg.norm(vc_use - pvc) > max_r_cand + float(np.max(pvs)) + 0.002 for pvc, pvs, _ in placed_voids[vi_k + 1:])
                    if inside_ok and no_ov_prev and no_ov_next:
                        vs_use = vs_cand
                final_voids.append((vc_use, vs_use, vr))
                void_ids.append(len(prims))
                prims.append(Ellipsoid(material=None, parent=b_idx, tag=f"void:{idx}", center=vc_use, semi_axes=vs_use, rotation=vr))
            if irr_plan is None and interfacial_cap_voids and cat in ("micro", "failing") and isinstance(ball_prim, ClippedEllipsoid):
                # Add one pad-interface flattened void (aspect ratio strictly < 4.0 to avoid crack shortcut path)
                sign_z = 1.0 if int(hrd.integers(0, 2)) == 0 else -1.0
                rxy_cap = float(hrd.uniform(0.050, 0.080))
                rz_cap = float(hrd.uniform(0.025, 0.036))  # max ratio 0.080 / 0.025 = 3.2 < 4.0
                z_surf = sign_z * float(ball_prim.z_hi)
                local_off = np.array([float(hrd.uniform(-0.015, 0.015)),
                                      float(hrd.uniform(-0.015, 0.015)),
                                      z_surf - sign_z * (rz_cap * 0.65)], dtype=np.float64)
                cc_cap = center + rot_ball @ local_off
                # Strict non-overlap with existing voids (full lateral radius + 5 um margin)
                if all(np.linalg.norm(cc_cap - prims[j].center) > float(np.max(prims[j].semi_axes)) + rxy_cap + 0.005 for j in void_ids):
                    void_ids.append(len(prims))
                    prims.append(ClippedEllipsoid(
                        material=None, parent=b_idx, tag=f"void:{idx}:interfacial_cap",
                        center=cc_cap, semi_axes=np.array([rxy_cap, rxy_cap, rz_cap], dtype=np.float64),
                        rotation=rot_ball,
                        z_lo=(-rz_cap if sign_z > 0 else -rz_cap * 0.65),
                        z_hi=(rz_cap * 0.65 if sign_z > 0 else rz_cap),
                    ))
            if irr_plan is None and interfacial_voids and cat == "micro" and not any(b.category == "micro" and any("interfacial" in prims[j].tag for j in b.void_indices) for b in balls):
                # Add a dedicated interfacial gas void near the top or bottom pad (gap 5..20 um <= 30 um).
                sign_z = 1.0 if (idx % 2 == 0) else -1.0
                rz_if = float(dfx.uniform(0.032, 0.042))
                rxy_if = float(dfx.uniform(0.055, 0.070))
                gap_if = float(dfx.uniform(0.005, 0.018))
                cz_if = float(center[2]) + sign_z * (r_safe - gap_if - rz_if)
                cx_if = float(center[0]) + float(dfx.uniform(-0.04, 0.04))
                cy_if = float(center[1]) + float(dfx.uniform(-0.04, 0.04))
                void_ids.append(len(prims))
                prims.append(Ellipsoid(
                    material=None, parent=b_idx, tag=f"void:{idx}:interfacial",
                    center=np.array([cx_if, cy_if, cz_if]),
                    semi_axes=np.array([rxy_if, rxy_if, rz_if]),
                    rotation=np.eye(3),
                ))
        v_void = float(sum(prims[i].volume() for i in void_ids))
        balls.append(
            BallSpec(
                ball_id=idx,
                name=f"{row_names[r]}{c + 1}",
                row=r,
                col=c,
                center=center,
                radius=R,
                primitive_index=b_idx,
                void_indices=void_ids,
                category=cat,
                v_envelope_mm3=v_env,
                v_void_mm3=v_void,
            )
        )

    # --- Asymmetric orientation fiducial (pin-1 marker near ball A1) ---------
    fid_xy = _pose_xy(np.array([-pkg_half + 0.22, pkg_half - 0.22]))
    prims.append(CylinderZ(material="cu", tag="fiducial_pin1", center_xy=fid_xy, radius=0.12, z0=z_pkg_top, z1=z_pkg_top + 0.06))
    # Second, smaller marker on the board (breaks the mirror symmetry of the pin-1 dot).
    fid2_xy = _pose_xy(np.array([pkg_half + 0.35, pkg_half - 0.10]))
    prims.append(Box(material="cu", tag="fiducial_bar", lo=np.array([fid2_xy[0] - 0.06, fid2_xy[1] - 0.25, z_board_top]),
                     hi=np.array([fid2_xy[0] + 0.06, fid2_xy[1] + 0.25, z_board_top + 0.04])))

    return PCBPhantom(
        primitives=prims,
        seed=int(seed),
        name="pcb_bga",
        metadata={
            "grid_n": grid_n,
            "pitch_mm": pitch_mm,
            "layout_seed": int(layout_seed if layout_seed is not None else seed),
            "board_rot_deg": board_rot_deg,
            "board_shift_mm": board_shift.tolist(),
            "z_board": (z_board_bot, z_board_top),
            "z_package": (z_pkg_bot, z_pkg_top),
            "fiducial_pin1_xy": fid_xy.tolist(),
            "fail_vf_threshold": FAIL_VF_THRESHOLD,
        },
        balls=balls,
    )


# ---------------------------------------------------------------------------
# Ground-truth rasterisation
# ---------------------------------------------------------------------------
@dataclass
class GroundTruth:
    """Voxelised ground truth on a ``(nz, ny, nx)`` grid (index order ``[z, y, x]``)."""

    solder_envelope: np.ndarray  # bool
    voids: np.ndarray  # bool
    ball_labels: np.ndarray  # int16, 0 = background, ball_id + 1
    spacing_mm: tuple[float, float, float]  # (sx, sy, sz)
    origin_mm: tuple[float, float, float]  # centre of voxel [0, 0, 0] as (x, y, z)
    metrics: list[dict[str, Any]]


def voxel_centers(shape, voxel_size_mm, origin_mm) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    nz, ny, nx = shape
    vs = np.broadcast_to(np.asarray(voxel_size_mm, dtype=np.float64), (3,))
    o = np.asarray(origin_mm, dtype=np.float64)
    return o[0] + vs[0] * np.arange(nx), o[1] + vs[1] * np.arange(ny), o[2] + vs[2] * np.arange(nz)


def _sub_slices(prim: Primitive, xs, ys, zs):
    lo, hi = prim.aabb()
    sl = []
    for ax, arr in zip((2, 1, 0), (zs, ys, xs)):
        i0 = int(np.searchsorted(arr, lo[ax], side="left"))
        i1 = int(np.searchsorted(arr, hi[ax], side="right"))
        sl.append(slice(i0, i1))
    return tuple(sl)


def _paint(mask: np.ndarray, prim: Primitive, xs, ys, zs, value=True) -> None:
    sz, sy, sx = _sub_slices(prim, xs, ys, zs)
    if sz.start >= sz.stop or sy.start >= sy.stop or sx.start >= sx.stop:
        return
    Z, Y, X = np.meshgrid(zs[sz], ys[sy], xs[sx], indexing="ij")
    inside = prim.contains(np.stack([X, Y, Z], axis=-1))
    sub = mask[sz, sy, sx]
    sub[inside] = value


def rasterize_ground_truth(
    phantom: PCBPhantom,
    shape: tuple[int, int, int],
    voxel_size_mm: float | tuple[float, float, float],
    origin_mm: tuple[float, float, float],
) -> GroundTruth:
    """Rasterise ``SolderEnvelope`` / ``Voids`` masks by voxel-centre inside tests.

    ``shape`` is ``(nz, ny, nx)``; ``origin_mm`` is the ``(x, y, z)`` centre of voxel
    ``[0, 0, 0]``; ``voxel_size_mm`` is scalar or ``(sx, sy, sz)``.
    Per-ball metrics include the exact analytical volumes and the voxelised estimates.
    """
    xs, ys, zs = voxel_centers(shape, voxel_size_mm, origin_mm)
    vs = np.broadcast_to(np.asarray(voxel_size_mm, dtype=np.float64), (3,))
    vox_vol = float(np.prod(vs))
    env = np.zeros(shape, dtype=bool)
    voids = np.zeros(shape, dtype=bool)
    labels = np.zeros(shape, dtype=np.int16)
    metrics = phantom.ground_truth_metrics()
    for b, m in zip(phantom.balls, metrics):
        prim = phantom.primitives[b.primitive_index]
        sl = _sub_slices(prim, xs, ys, zs)
        bmask = np.zeros(shape, dtype=bool)
        _paint(bmask, prim, xs, ys, zs)
        # Exclude any non-void child material (e.g. inner FR4 core of a hollow Cu via barrel)
        for ci, cp in enumerate(phantom.primitives):
            if cp.parent == b.primitive_index and cp.material is not None:
                cmask = np.zeros(shape, dtype=bool)
                _paint(cmask, cp, xs, ys, zs)
                bmask &= ~cmask
        vmask = np.zeros(shape, dtype=bool)
        for vi in b.void_indices:
            _paint(vmask, phantom.primitives[vi], xs, ys, zs)
        vmask &= bmask
        env |= bmask
        voids |= vmask
        labels[bmask] = b.ball_id + 1
        n_env = int(bmask[sl].sum())
        n_void = int(vmask[sl].sum())
        m["voxel_envelope_volume_mm3"] = n_env * vox_vol
        m["voxel_void_volume_mm3"] = n_void * vox_vol
        m["voxel_void_fraction"] = (n_void / n_env) if n_env else float("nan")
        lo, hi = prim.aabb()
        m["fully_in_grid"] = bool(
            lo[0] >= xs[0] and hi[0] <= xs[-1] and lo[1] >= ys[0] and hi[1] <= ys[-1] and lo[2] >= zs[0] and hi[2] <= zs[-1]
        )
    return GroundTruth(
        solder_envelope=env,
        voids=voids,
        ball_labels=labels,
        spacing_mm=(float(vs[0]), float(vs[1]), float(vs[2])),
        origin_mm=tuple(float(v) for v in origin_mm),
        metrics=metrics,
    )


def rasterize_materials(
    phantom: Phantom,
    shape: tuple[int, int, int],
    voxel_size_mm: float | tuple[float, float, float],
    origin_mm: tuple[float, float, float],
) -> np.ndarray:
    """Material label volume ``(nz, ny, nx)`` (0 air/void, 1 fr4, 2 cu, 3 sn)."""
    xs, ys, zs = voxel_centers(shape, voxel_size_mm, origin_mm)
    lab = np.zeros(shape, dtype=np.uint8)
    for p in phantom.primitives:
        v = 0 if p.material is None else phantom.materials.index(p.material) + 1
        _paint(lab, p, xs, ys, zs, value=v)
    return lab


def generate_qfn_phantom(
    seed: int,
    layout_seed: int | None = None,
    board_size_mm: float = 8.5,
    board_thickness_mm: float = 0.8,
    package_thickness_mm: float = 0.45,
    pad_thickness_mm: float = 0.035,
    pad_size_mm: float = 2.2,
    solder_height_mm: float = 0.18,
    qfn_mode: str = "thermal_pad",
) -> PCBPhantom:
    """Procedural QFN (Quad Flat No-leads) phantom with a large central thermal pad + perimeter leads."""
    lay = np.random.default_rng(np.random.SeedSequence([int(layout_seed if layout_seed is not None else seed), 101]))
    dfx = np.random.default_rng(np.random.SeedSequence([int(seed), 202]))

    board_rot_deg = float(lay.choice([-1.0, 1.0]) * lay.uniform(4.0, 14.0))
    board_shift = np.array([float(lay.uniform(-0.30, 0.30)), float(lay.uniform(-0.30, 0.30)),
                            float(lay.uniform(-0.02, 0.02))])
    rot_rad = np.deg2rad(board_rot_deg)
    ca, sa = float(np.cos(rot_rad)), float(np.sin(rot_rad))
    R_z = np.array([[ca, -sa, 0.0], [sa, ca, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)

    def _pose_xy(xy: np.ndarray) -> np.ndarray:
        return np.array([ca * float(xy[0]) - sa * float(xy[1]) + board_shift[0],
                         sa * float(xy[0]) + ca * float(xy[1]) + board_shift[1]], dtype=np.float64)

    def _rot_box(material: str, tag: str, cx: float, cy: float, z0: float, z1: float,
                 sx: float, sy: float, parent: int | None = None) -> Box:
        wxy = _pose_xy(np.array([cx, cy]))
        return Box(material=material, parent=parent, tag=tag,
                   lo=np.array([wxy[0] - 0.5 * sx, wxy[1] - 0.5 * sy, z0]),
                   hi=np.array([wxy[0] + 0.5 * sx, wxy[1] + 0.5 * sy, z1]),
                   rot_mat=R_z)

    dz_b = float(board_shift[2])
    z_sn_bot = -0.5 * solder_height_mm + dz_b
    z_sn_top = 0.5 * solder_height_mm + dz_b
    z_board_top = z_sn_bot - pad_thickness_mm
    z_board_bot = z_board_top - board_thickness_mm
    z_pkg_bot = z_sn_top + pad_thickness_mm
    z_pkg_top = z_pkg_bot + package_thickness_mm

    prims: list[Primitive] = []
    prims.append(_rot_box("fr4", "board", 0.0, 0.0, z_board_bot, z_board_top, board_size_mm, board_size_mm))
    pkg_size = 4.4
    prims.append(_rot_box("fr4", "package", 0.0, 0.0, z_pkg_bot, z_pkg_top, pkg_size, pkg_size))

    # Central thermal pad (Cu bottom + Sn solder + Cu top)
    prims.append(_rot_box("cu", "pad_bot:0", 0.0, 0.0, z_board_top, z_sn_bot, pad_size_mm, pad_size_mm))
    prims.append(_rot_box("cu", "pad_top:0", 0.0, 0.0, z_sn_top, z_pkg_bot, pad_size_mm, pad_size_mm))
    pad_sn_idx = len(prims)
    pad_sn_prim = _rot_box("sn", "thermal_pad:0", 0.0, 0.0, z_sn_bot, z_sn_top, pad_size_mm, pad_size_mm)
    prims.append(pad_sn_prim)

    # 16 perimeter leads (4 per side) + 1 solder bridge on one side
    offsets = [-1.05, -0.35, 0.35, 1.05]
    lead_pos = 1.90
    z_mid = dz_b + 0.015
    bridge_side = int(dfx.integers(0, 4))
    bridge_pair = int(dfx.integers(0, 3))
    lead_defect_info: tuple[int, np.ndarray, float, float] | None = None
    for side in range(4):
        for k, off in enumerate(offsets):
            if side == 0:
                lx, ly, sx, sy = off, lead_pos, 0.24, 0.48
            elif side == 1:
                lx, ly, sx, sy = off, -lead_pos, 0.24, 0.48
            elif side == 2:
                lx, ly, sx, sy = -lead_pos, off, 0.48, 0.24
            else:
                lx, ly, sx, sy = lead_pos, off, 0.48, 0.24
            lsn_idx = len(prims)
            lsn_prim = _rot_box("sn", f"lead_sn:{side}_{k}", lx, ly, z_board_top, z_mid, sx, sy)
            prims.append(lsn_prim)
            if qfn_mode == "lead_defect" and side == bridge_side and k == bridge_pair:
                wxy = _pose_xy(np.array([lx, ly]))
                lc = np.array([wxy[0], wxy[1], 0.5 * (z_board_top + z_mid)])
                lead_defect_info = (lsn_idx, lc, float(lsn_prim.volume()), sx)
            prims.append(_rot_box("cu", f"lead_cu:{side}_{k}", lx, ly, z_mid, z_pkg_bot, sx, sy))
        if side == bridge_side:
            mid_off = 0.5 * (offsets[bridge_pair] + offsets[bridge_pair + 1])
            gap_w = 0.70 - 0.24 - 0.01
            if side in (0, 1):
                bx, by, bsx, bsy = mid_off, (lead_pos if side == 0 else -lead_pos), gap_w, 0.36
            else:
                bx, by, bsx, bsy = (-lead_pos if side == 2 else lead_pos), mid_off, 0.36, gap_w
            prims.append(_rot_box("sn", f"solder_bridge:{side}", bx, by, z_board_top, z_mid - 0.01, bsx, bsy))

    # Voids inside the central Sn thermal pad
    target_vf = float(dfx.uniform(0.10, 0.15)) if qfn_mode == "lead_defect" else float(dfx.uniform(0.26, 0.31))
    v_env = float(pad_sn_prim.volume())
    cols_v, rows_v = (2, 3) if int(dfx.integers(0, 2)) == 0 else (3, 2)
    n_voids = int(dfx.integers(5, 7))
    cells = [(ix, iy) for ix in range(cols_v) for iy in range(rows_v)]
    dfx.shuffle(cells)
    cells = cells[:n_voids]
    w = dfx.uniform(0.80, 1.20, size=n_voids)
    w /= w.sum()
    vf_parts = target_vf * w
    half_pad = 0.5 * pad_size_mm - 0.03
    half_z = 0.5 * solder_height_mm - 0.005
    cw, ch = 2.0 * half_pad / cols_v, 2.0 * half_pad / rows_v
    void_ids: list[int] = []
    for (ix, iy), vf in zip(cells, vf_parts):
        vol_v = float(vf * v_env)
        cx0 = -half_pad + (ix + 0.5) * cw
        cy0 = -half_pad + (iy + 0.5) * ch
        rz_v = min(half_z * 0.94, float(dfx.uniform(0.068, 0.080)))
        r_xy = float(np.sqrt(max(3.0 * vol_v / (4.0 * np.pi * rz_v), 1e-6)))
        asp = float(np.clip(cw / ch, 0.80, 1.25)) ** 0.5
        rx_v = min(0.46 * cw, r_xy * asp)
        ry_v = min(0.46 * ch, r_xy / asp)
        rz_v = min(half_z * 0.96, float(3.0 * vol_v / (4.0 * np.pi * rx_v * ry_v)))
        lx = cx0 + float(dfx.uniform(-0.46 * cw + rx_v, 0.46 * cw - rx_v))
        ly = cy0 + float(dfx.uniform(-0.46 * ch + ry_v, 0.46 * ch - ry_v))
        lz = float(dfx.uniform(-(half_z - rz_v), half_z - rz_v))
        w_c = np.array([ca * lx - sa * ly + board_shift[0], sa * lx + ca * ly + board_shift[1], dz_b + lz])
        void_ids.append(len(prims))
        prims.append(Ellipsoid(material=None, parent=pad_sn_idx, tag="void:0", center=w_c,
                               semi_axes=np.array([rx_v, ry_v, rz_v]), rotation=R_z))

    # Asymmetric orientation fiducials
    fid_xy = _pose_xy(np.array([-0.5 * pkg_size + 0.25, 0.5 * pkg_size - 0.25]))
    prims.append(CylinderZ(material="cu", tag="fiducial_pin1", center_xy=fid_xy, radius=0.12,
                           z0=z_pkg_top, z1=z_pkg_top + 0.06))
    fid2_xy = _pose_xy(np.array([0.5 * pkg_size + 0.40, 0.5 * pkg_size - 0.15]))
    prims.append(Box(material="cu", tag="fiducial_bar",
                     lo=np.array([fid2_xy[0] - 0.06, fid2_xy[1] - 0.25, z_board_top]),
                     hi=np.array([fid2_xy[0] + 0.06, fid2_xy[1] + 0.25, z_board_top + 0.04]),
                     rot_mat=R_z))

    v_void = float(sum(prims[i].volume() for i in void_ids))
    pad_ball = BallSpec(
        ball_id=0, name="THERMAL_PAD", row=0, col=0,
        center=np.array([board_shift[0], board_shift[1], dz_b]),
        radius=float(0.5 * pad_size_mm * np.sqrt(2.0)), primitive_index=pad_sn_idx, void_indices=void_ids,
        category="failing" if (v_void / v_env) > FAIL_VF_THRESHOLD else "micro",
        v_envelope_mm3=v_env, v_void_mm3=v_void,
    )
    balls = [pad_ball]
    if lead_defect_info is not None:
        lsn_idx, lc, lv_env, lsx = lead_defect_info
        hz_l = 0.5 * (z_mid - z_board_top) - 0.008
        semi_l = np.array([0.105 if lsx < 0.3 else 0.21, 0.21 if lsx < 0.3 else 0.105, hz_l])
        lvoid_idx = len(prims)
        prims.append(Ellipsoid(material=None, parent=lsn_idx, tag="void:lead", center=lc, semi_axes=semi_l, rotation=R_z))
        lv_void = float(prims[lvoid_idx].volume())
        balls.append(BallSpec(
            ball_id=1, name="LEAD_DEFECT", row=0, col=1, center=lc,
            radius=0.28, primitive_index=lsn_idx, void_indices=[lvoid_idx],
            category="failing" if (lv_void / lv_env) > FAIL_VF_THRESHOLD else "micro",
            v_envelope_mm3=lv_env, v_void_mm3=lv_void,
        ))
    meta = {
        "kind": "qfn", "grid_n": 1, "pad_size_mm": pad_size_mm, "solder_height_mm": solder_height_mm,
        "board_size_mm": board_size_mm, "board_thickness_mm": board_thickness_mm,
        "package_thickness_mm": package_thickness_mm, "pad_thickness_mm": pad_thickness_mm,
        "z_board": [z_board_bot, z_board_top],
        "board_rotation_deg": board_rot_deg, "board_shift_mm": board_shift.tolist(),
        "bridge_side": bridge_side, "bridge_pair": bridge_pair,
    }
    ph = PCBPhantom(primitives=prims, balls=balls, metadata=meta)
    ph.validate_hierarchy()
    return ph


def generate_cupillar_phantom(
    seed: int,
    layout_seed: int | None = None,
    grid_n: int = 3,
    pitch_mm: float = 0.90,
    pillar_radius_mm: float = 0.14,
    board_size_mm: float = 8.5,
    board_thickness_mm: float = 0.8,
    package_thickness_mm: float = 0.35,
    pillar_height_mm: float = 0.22,
    cap_height_mm: float = 0.18,
) -> PCBPhantom:
    """Procedural Cu-Pillar micro-bump array: cylindrical Cu pillars + Sn solder caps with internal voids."""
    lay = np.random.default_rng(np.random.SeedSequence([int(layout_seed if layout_seed is not None else seed), 301]))
    dfx = np.random.default_rng(np.random.SeedSequence([int(seed), 302]))

    board_rot_deg = float(lay.choice([-1.0, 1.0]) * lay.uniform(4.0, 14.0))
    board_shift = np.array([float(lay.uniform(-0.30, 0.30)), float(lay.uniform(-0.30, 0.30)),
                            float(lay.uniform(-0.02, 0.02))])
    rot_rad = np.deg2rad(board_rot_deg)
    ca, sa = float(np.cos(rot_rad)), float(np.sin(rot_rad))
    R_z = np.array([[ca, -sa, 0.0], [sa, ca, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)

    def _pose_xy(xy: np.ndarray) -> np.ndarray:
        return np.array([ca * float(xy[0]) - sa * float(xy[1]) + board_shift[0],
                         sa * float(xy[0]) + ca * float(xy[1]) + board_shift[1]], dtype=np.float64)

    dz_b = float(board_shift[2])
    z_pillar_bot = dz_b - 0.5 * (pillar_height_mm + cap_height_mm)
    z_cap_bot = z_pillar_bot + pillar_height_mm
    z_cap_top = z_cap_bot + cap_height_mm
    z_board_top = z_pillar_bot - 0.03
    z_board_bot = z_board_top - board_thickness_mm
    z_pkg_bot = z_cap_top + 0.03
    z_pkg_top = z_pkg_bot + package_thickness_mm

    prims: list[Primitive] = []
    prims.append(Box(material="fr4", tag="board", rot_mat=R_z,
                     lo=np.array([-0.5 * board_size_mm + board_shift[0], -0.5 * board_size_mm + board_shift[1], z_board_bot]),
                     hi=np.array([0.5 * board_size_mm + board_shift[0], 0.5 * board_size_mm + board_shift[1], z_board_top])))
    pkg_s = grid_n * pitch_mm + 0.8
    prims.append(Box(material="fr4", tag="package", rot_mat=R_z,
                     lo=np.array([-0.5 * pkg_s + board_shift[0], -0.5 * pkg_s + board_shift[1], z_pkg_bot]),
                     hi=np.array([0.5 * pkg_s + board_shift[0], 0.5 * pkg_s + board_shift[1], z_pkg_top])))

    n_bumps = grid_n * grid_n
    order = dfx.permutation(n_bumps)
    categories = ["solid"] * n_bumps
    categories[int(order[0])] = "failing"
    categories[int(order[1])] = "failing"
    categories[int(order[2])] = "micro"

    half_arr = 0.5 * (grid_n - 1) * pitch_mm
    row_names = "ABCD"
    balls: list[BallSpec] = []
    for idx in range(n_bumps):
        r, c = divmod(idx, grid_n)
        x = -half_arr + c * pitch_mm + float(lay.uniform(-0.01, 0.01))
        y = half_arr - r * pitch_mm + float(lay.uniform(-0.01, 0.01))
        xy = _pose_xy(np.array([x, y]))
        prims.append(CylinderZ(material="cu", tag=f"pillar:{idx}", center_xy=xy, radius=pillar_radius_mm,
                               z0=z_board_top, z1=z_cap_bot))
        cap_idx = len(prims)
        cap_prim = CylinderZ(material="sn", tag=f"cap:{idx}", center_xy=xy, radius=pillar_radius_mm + 0.005,
                             z0=z_cap_bot, z1=z_cap_top)
        prims.append(cap_prim)
        prims.append(CylinderZ(material="cu", tag=f"pad_top:{idx}", center_xy=xy, radius=pillar_radius_mm + 0.01,
                               z0=z_cap_top, z1=z_pkg_bot))
        cat = categories[idx]
        v_env = float(cap_prim.volume())
        void_ids: list[int] = []
        cap_c = np.array([xy[0], xy[1], 0.5 * (z_cap_bot + z_cap_top)])
        if cat != "solid":
            target = float(dfx.uniform(0.28, 0.36)) if cat == "failing" else float(dfx.uniform(0.05, 0.08))
            n_v = 1 if cat == "failing" else 4
            w = np.ones(1) if n_v == 1 else dfx.uniform(0.7, 1.3, size=n_v)
            w /= w.sum()
            for k_v, vf in enumerate(target * w):
                vol_v = float(vf * v_env)
                rz_v = min(0.5 * cap_height_mm - 0.01, (3.0 * vol_v / (4.0 * np.pi)) ** (1.0 / 3.0) * 0.85)
                r_xy = float(np.sqrt(max(3.0 * vol_v / (4.0 * np.pi * rz_v), 1e-6)))
                r_xy = min(r_xy, pillar_radius_mm * 0.90)
                rz_v = min(0.5 * cap_height_mm - 0.008, float(3.0 * vol_v / (4.0 * np.pi * r_xy * r_xy)))
                off_xy = np.zeros(2) if n_v == 1 else np.array([
                    0.06 * np.cos(2.0 * np.pi * k_v / n_v),
                    0.06 * np.sin(2.0 * np.pi * k_v / n_v),
                ])
                void_ids.append(len(prims))
                prims.append(Ellipsoid(material=None, parent=cap_idx, tag=f"void:{idx}",
                                       center=cap_c + np.array([off_xy[0], off_xy[1], 0.0]),
                                       semi_axes=np.array([r_xy, r_xy, rz_v]), rotation=np.eye(3)))
        v_void = float(sum(prims[i].volume() for i in void_ids))
        balls.append(BallSpec(
            ball_id=idx, name=f"{row_names[r]}{c + 1}", row=r, col=c, center=cap_c,
            radius=max(pillar_radius_mm + 0.005, 0.5 * cap_height_mm),
            primitive_index=cap_idx, void_indices=void_ids, category=cat,
            v_envelope_mm3=v_env, v_void_mm3=v_void,
        ))
    fid_xy = _pose_xy(np.array([-0.5 * pkg_s + 0.22, 0.5 * pkg_s - 0.22]))
    prims.append(CylinderZ(material="cu", tag="fiducial_pin1", center_xy=fid_xy, radius=0.12, z0=z_pkg_top, z1=z_pkg_top + 0.06))
    fid2_xy = _pose_xy(np.array([0.5 * pkg_s + 0.35, 0.5 * pkg_s - 0.10]))
    prims.append(Box(material="cu", tag="fiducial_bar", rot_mat=R_z,
                     lo=np.array([fid2_xy[0] - 0.06, fid2_xy[1] - 0.25, z_board_top]),
                     hi=np.array([fid2_xy[0] + 0.06, fid2_xy[1] + 0.25, z_board_top + 0.04])))
    meta = {
        "kind": "cupillar", "grid_n": grid_n, "pitch_mm": pitch_mm,
        "z_board": [z_board_bot, z_board_top], "board_rotation_deg": board_rot_deg,
        "board_shift_mm": board_shift.tolist(),
    }
    ph = PCBPhantom(primitives=prims, balls=balls, metadata=meta)
    ph.validate_hierarchy()
    return ph


def generate_via_phantom(
    seed: int,
    layout_seed: int | None = None,
    grid_n: int = 2,
    pitch_mm: float = 1.80,
    via_outer_r_mm: float = 0.25,
    via_inner_r_mm: float = 0.11,
    board_size_mm: float = 8.5,
    board_thickness_mm: float = 0.90,
) -> PCBPhantom:
    """Procedural multilayer PCB Plated Through-Hole (PTH) via array with barrel/ring cracks."""
    lay = np.random.default_rng(np.random.SeedSequence([int(layout_seed if layout_seed is not None else seed), 401]))
    dfx = np.random.default_rng(np.random.SeedSequence([int(seed), 402]))

    board_rot_deg = float(lay.choice([-1.0, 1.0]) * lay.uniform(4.0, 14.0))
    board_shift = np.array([float(lay.uniform(-0.25, 0.25)), float(lay.uniform(-0.25, 0.25)),
                            float(lay.uniform(-0.02, 0.02))])
    rot_rad = np.deg2rad(board_rot_deg)
    ca, sa = float(np.cos(rot_rad)), float(np.sin(rot_rad))
    R_z = np.array([[ca, -sa, 0.0], [sa, ca, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)

    def _pose_xy(xy: np.ndarray) -> np.ndarray:
        return np.array([ca * float(xy[0]) - sa * float(xy[1]) + board_shift[0],
                         sa * float(xy[0]) + ca * float(xy[1]) + board_shift[1]], dtype=np.float64)

    dz_b = float(board_shift[2])
    z_bot = dz_b - 0.5 * board_thickness_mm
    z_top = dz_b + 0.5 * board_thickness_mm

    prims: list[Primitive] = []
    board_idx = len(prims)
    prims.append(Box(material="fr4", tag="board", rot_mat=R_z,
                     lo=np.array([-0.5 * board_size_mm + board_shift[0], -0.5 * board_size_mm + board_shift[1], z_bot]),
                     hi=np.array([0.5 * board_size_mm + board_shift[0], 0.5 * board_size_mm + board_shift[1], z_top])))

    n_vias = grid_n * grid_n
    order = dfx.permutation(n_vias)
    categories = ["solid"] * n_vias
    categories[int(order[0])] = "failing"
    categories[int(order[1])] = "failing"

    half_arr = 0.5 * (grid_n - 1) * pitch_mm
    row_names = "AB"
    balls: list[BallSpec] = []
    for idx in range(n_vias):
        r, c = divmod(idx, grid_n)
        x = -half_arr + c * pitch_mm
        y = half_arr - r * pitch_mm
        xy = _pose_xy(np.array([x, y]))
        via_idx = len(prims)
        # Carve FR4 board first with the via cylinder, then place Cu barrel + inner FR4 plug
        via_prim = CylinderZ(material="cu", parent=board_idx, tag=f"via_barrel:{idx}", center_xy=xy,
                             radius=via_outer_r_mm, z0=z_bot, z1=z_top)
        prims.append(via_prim)
        core_prim = CylinderZ(material="fr4", parent=via_idx, tag=f"via_core:{idx}", center_xy=xy,
                              radius=via_inner_r_mm, z0=z_bot, z1=z_top)
        prims.append(core_prim)
        cat = categories[idx]
        v_env = float(via_prim.volume() - core_prim.volume())
        void_ids: list[int] = []
        via_c = np.array([xy[0], xy[1], dz_b])
        if cat == "failing":
            # 6 non-overlapping barrel cracks at 60-deg intervals strictly inside the Cu wall (VF ~ 0.28 > 0.25)
            wall_mid = 0.5 * (via_inner_r_mm + via_outer_r_mm)
            wall_half = 0.5 * (via_outer_r_mm - via_inner_r_mm) - 0.004
            ang0 = float(dfx.uniform(0, 2 * np.pi))
            for k_c in range(6):
                ang = ang0 + k_c * (np.pi / 3.0)
                zc = dz_b + float(dfx.uniform(-0.04, 0.04))
                cc = np.array([xy[0] + wall_mid * np.cos(ang), xy[1] + wall_mid * np.sin(ang), zc])
                semi_c = np.array([wall_half, wall_half, 0.37])
                void_ids.append(len(prims))
                prims.append(Ellipsoid(material=None, parent=via_idx, tag=f"void:{idx}", center=cc,
                                       semi_axes=semi_c, rotation=np.eye(3)))
        v_void = float(sum(prims[i].volume() for i in void_ids))
        balls.append(BallSpec(
            ball_id=idx, name=f"{row_names[r]}{c + 1}", row=r, col=c, center=via_c,
            radius=max(via_outer_r_mm, 0.5 * board_thickness_mm), primitive_index=via_idx, void_indices=void_ids, category=cat,
            v_envelope_mm3=v_env, v_void_mm3=v_void,
        ))
    fid_xy = _pose_xy(np.array([-half_arr - 0.45, half_arr + 0.45]))
    prims.append(CylinderZ(material="cu", tag="fiducial_pin1", center_xy=fid_xy, radius=0.12, z0=z_top, z1=z_top + 0.06))
    fid2_xy = _pose_xy(np.array([half_arr + 0.65, half_arr + 0.45]))
    prims.append(Box(material="cu", tag="fiducial_bar", rot_mat=R_z,
                     lo=np.array([fid2_xy[0] - 0.06, fid2_xy[1] - 0.25, z_top]),
                     hi=np.array([fid2_xy[0] + 0.06, fid2_xy[1] + 0.25, z_top + 0.04])))
    meta = {
        "kind": "via", "grid_n": grid_n, "pitch_mm": pitch_mm,
        "z_board": [z_bot, z_top], "board_rotation_deg": board_rot_deg,
        "board_shift_mm": board_shift.tolist(),
    }
    ph = PCBPhantom(primitives=prims, balls=balls, metadata=meta)
    ph.validate_hierarchy()
    return ph


def generate_mar_porosity_phantom(
    seed: int,
    layout_seed: int | None = None,
    board_size_mm: float = 8.5,
    board_thickness_mm: float = 0.8,
    mar_pass: bool = False,
) -> PCBPhantom:
    """Heavy Cu busbars flanking a porous Sn solder block (beam hardening + metal streak artifact challenge)."""
    lay = np.random.default_rng(np.random.SeedSequence([int(layout_seed if layout_seed is not None else seed), 501]))
    dfx = np.random.default_rng(np.random.SeedSequence([int(seed), 502]))

    board_rot_deg = float(lay.choice([-1.0, 1.0]) * lay.uniform(4.0, 14.0))
    board_shift = np.array([float(lay.uniform(-0.25, 0.25)), float(lay.uniform(-0.25, 0.25)),
                            float(lay.uniform(-0.02, 0.02))])
    rot_rad = np.deg2rad(board_rot_deg)
    ca, sa = float(np.cos(rot_rad)), float(np.sin(rot_rad))
    R_z = np.array([[ca, -sa, 0.0], [sa, ca, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)

    def _pose_xy(xy: np.ndarray) -> np.ndarray:
        return np.array([ca * float(xy[0]) - sa * float(xy[1]) + board_shift[0],
                         sa * float(xy[0]) + ca * float(xy[1]) + board_shift[1]], dtype=np.float64)

    def _rot_box(mat: str, tag: str, cx: float, cy: float, z0: float, z1: float, sx: float, sy: float) -> Box:
        wxy = _pose_xy(np.array([cx, cy]))
        return Box(material=mat, tag=tag, rot_mat=R_z,
                   lo=np.array([wxy[0] - 0.5 * sx, wxy[1] - 0.5 * sy, z0]),
                   hi=np.array([wxy[0] + 0.5 * sx, wxy[1] + 0.5 * sy, z1]))

    dz_b = float(board_shift[2])
    z_blk_bot, z_blk_top = dz_b - 0.14, dz_b + 0.14
    z_board_top = z_blk_bot - 0.03
    z_board_bot = z_board_top - board_thickness_mm

    prims: list[Primitive] = []
    prims.append(_rot_box("fr4", "board", 0.0, 0.0, z_board_bot, z_board_top, board_size_mm, board_size_mm))
    # Two heavy Cu busbars creating severe metal streak / beam-hardening artifacts
    prims.append(_rot_box("cu", "busbar_left", -1.95, 0.0, z_board_top, z_blk_top + 0.25, 1.10, 3.20))
    prims.append(_rot_box("cu", "busbar_right", 1.95, 0.0, z_board_top, z_blk_top + 0.25, 1.10, 3.20))
    blk_idx = len(prims)
    blk_prim = _rot_box("sn", "solder_block:0", 0.0, 0.0, z_blk_bot, z_blk_top, 2.0, 2.0)
    prims.append(blk_prim)

    v_env = float(blk_prim.volume())
    target_vf = float(dfx.uniform(0.11, 0.14)) if mar_pass else float(dfx.uniform(0.27, 0.33))
    cols_v, rows_v = 2, 3
    cells = [(ix, iy) for ix in range(cols_v) for iy in range(rows_v)]
    w = dfx.uniform(0.8, 1.2, size=6)
    w /= w.sum()
    half_xy, half_z = 0.96, 0.13
    cw, ch = 2.0 * half_xy / cols_v, 2.0 * half_xy / rows_v
    void_ids: list[int] = []
    for (ix, iy), vf in zip(cells, target_vf * w):
        vol_v = float(vf * v_env)
        cx0 = -half_xy + (ix + 0.5) * cw
        cy0 = -half_xy + (iy + 0.5) * ch
        rz_v = min(half_z * 0.92, float(dfx.uniform(0.08, 0.11)))
        r_xy = float(np.sqrt(max(3.0 * vol_v / (4.0 * np.pi * rz_v), 1e-6)))
        rx_v, ry_v = min(0.45 * cw, r_xy), min(0.45 * ch, r_xy)
        rz_v = min(half_z * 0.96, float(3.0 * vol_v / (4.0 * np.pi * rx_v * ry_v)))
        lx = cx0 + float(dfx.uniform(-0.45 * cw + rx_v, 0.45 * cw - rx_v))
        ly = cy0 + float(dfx.uniform(-0.45 * ch + ry_v, 0.45 * ch - ry_v))
        lz = float(dfx.uniform(-(half_z - rz_v), half_z - rz_v))
        w_c = np.array([ca * lx - sa * ly + board_shift[0], sa * lx + ca * ly + board_shift[1], dz_b + lz])
        void_ids.append(len(prims))
        prims.append(Ellipsoid(material=None, parent=blk_idx, tag="void:0", center=w_c,
                               semi_axes=np.array([rx_v, ry_v, rz_v]), rotation=R_z))

    fid_xy = _pose_xy(np.array([-1.15, 1.15]))
    prims.append(CylinderZ(material="cu", tag="fiducial_pin1", center_xy=fid_xy, radius=0.12, z0=z_board_top, z1=z_board_top + 0.06))
    v_void = float(sum(prims[i].volume() for i in void_ids))
    blk_ball = BallSpec(
        ball_id=0, name="SOLDER_BLOCK", row=0, col=0,
        center=np.array([board_shift[0], board_shift[1], dz_b]),
        radius=float(np.sqrt(2.0)), primitive_index=blk_idx, void_indices=void_ids,
        category="failing" if (v_void / v_env) > FAIL_VF_THRESHOLD else "micro",
        v_envelope_mm3=v_env, v_void_mm3=v_void,
    )
    meta = {
        "kind": "mar_porosity", "grid_n": 1, "pad_size_mm": 2.0,
        "z_board": [z_board_bot, z_board_top], "board_rotation_deg": board_rot_deg,
        "board_shift_mm": board_shift.tolist(),
    }
    ph = PCBPhantom(primitives=prims, balls=[blk_ball], metadata=meta)
    ph.validate_hierarchy()
    return ph
