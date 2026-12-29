"""Unit tests for the self-contained VZCT evaluator (ct_tomo + _vzct)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from osworld_science.evaluators import ct_tomo
from osworld_science.evaluators._vzct import spec


def test_ct_tomo_self_contained_without_vzctsim(monkeypatch):
    monkeypatch.setitem(sys.modules, "vzctsim", None)
    mu = ct_tomo._mu_table()
    assert set(mu) == {0, 1, 2, 3} and mu[0] == 0.0 and mu[3] > mu[2] > mu[1] > 0.0
    fov = ct_tomo._fov_geometry(zoom=4.0, sod_mm=50.0, odd_mm=150.0)
    assert fov["sod"] == pytest.approx(50.0) and fov["sdd"] == pytest.approx(200.0)
    assert fov["r_fov"] > 0.0


def test_ct_ledger_and_inputs_unlimited_budget(tmp_path: Path, monkeypatch):
    monkeypatch.setitem(sys.modules, "vzctsim", None)
    sub = tmp_path / "sub"
    sub.mkdir()
    h_proj = "a" * 64
    h_flat = "b" * 64
    (sub / "scan_00_coarse.sha256").write_text(
        f"{h_proj}  projections.npy\n{h_flat}  flat.npy\n", encoding="utf-8"
    )
    acq_p = spec.validate_params("acquire", {"sod_mm": 50.0, "odd_mm": 150.0, "n_projections": 100, "time_s": 3.0})
    acq_cost = spec.quote("acquire", acq_p)
    assert acq_cost > 100.0
    recs = [
        {"seq": 0, "ts": 1.0, "event": "init", "total_budget": 0.0},
        {"seq": 1, "ts": 2.0, "event": "reserve", "txn": "t0", "request_id": "coarse",
         "scan_id": "scan_00_coarse", "kind": "coarse", "params": spec.COARSE_PARAMS, "cost": spec.COARSE_COST},
        {"seq": 2, "ts": 3.0, "event": "commit", "txn": "t0", "scan_id": "scan_00_coarse",
         "cost": spec.COARSE_COST, "files": {"projections.npy": h_proj, "flat.npy": h_flat}, "response": {}},
        {"seq": 3, "ts": 4.0, "event": "reserve", "txn": "t1", "request_id": "acq-1",
         "scan_id": "scan_01_acquire", "kind": "acquire", "params": acq_p, "cost": acq_cost},
        {"seq": 4, "ts": 5.0, "event": "commit", "txn": "t1", "scan_id": "scan_01_acquire",
         "cost": acq_cost, "files": {"projections.npy": "c" * 64}, "response": {}},
    ]
    (sub / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    gt = {
        "total_budget": 0.0,
        "protected_inputs": {"scan_00_coarse/projections.npy": h_proj, "scan_00_coarse/flat.npy": h_flat},
    }
    score, detail = ct_tomo.ct_ledger_and_inputs(sub, {}, gt)
    assert score == 1.0 and detail["n_failures"] == 0 and detail["spent"] > 100.0

    # Tampered coarse hash must fail the gate.
    (sub / "scan_00_coarse.sha256").write_text(
        f"{'0' * 64}  projections.npy\n{h_flat}  flat.npy\n", encoding="utf-8"
    )
    score_bad, detail_bad = ct_tomo.ct_ledger_and_inputs(sub, {}, gt)
    assert score_bad == 0.0 and detail_bad["n_failures"] >= 1
