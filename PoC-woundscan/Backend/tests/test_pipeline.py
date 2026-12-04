"""Offline tests for the wound-scan pipeline (no AWS needed).

    cd PoC-woundscan/Backend/tests && python -m pytest -q
"""

import json
import os
import sys

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "lambdas", "step_functions", "shared"))

import local_run  # noqa: E402
import synthetic  # noqa: E402
from woundlib import imaging, narration  # noqa: E402


@pytest.mark.parametrize("preset", sorted(synthetic.PRESETS))
def test_synthetic_measurements_match_ground_truth(tmp_path, preset):
    L, W, D, dist, tilt, rot = synthetic.PRESETS[preset]
    bundle = tmp_path / "bundle"
    gt = synthetic.make_bundle(str(bundle), L, W, D, dist, tilt, rot)
    m = local_run.run(str(bundle), str(tmp_path / "out"), sam="fake", narrate="template")
    assert abs(m["length_mm"] - gt["length_mm"]) <= 1.0
    assert abs(m["width_mm"] - gt["width_mm"]) <= 1.0
    assert abs(m["depth_mm"] - gt["depth_mm"]) <= 0.5
    assert abs(m["bed_area_cm2"] - gt["bed_area_cm2"]) / gt["bed_area_cm2"] <= 0.05
    assert abs(m["peri_wound_area_cm2"] - gt["peri_wound_area_cm2"]) / gt["peri_wound_area_cm2"] <= 0.05
    assert abs(m["volume_ml"] - gt["volume_ml"]) / gt["volume_ml"] <= 0.08
    out = tmp_path / "out" / "assets" / "processed" / "local-scan"
    for f in ("measurements.json", "diagram_top.svg", "diagram_cross.png", "narration.txt"):
        assert (out / f).stat().st_size > 0, f
    ve = json.loads((out / "measurements.json").read_text())["volume_estimate"]
    assert ve["isEstimate"] is True
    assert ve["confidence"] == ("medium" if m["depth_mm"] >= 7.0 else "low")
    pre = json.loads((tmp_path / "out" / "state" / "work" / "local-scan" / "preprocess.json").read_text())
    assert pre["bestFrame"] == 4          # synthetic bundles make frame 4 the sharp one


def test_sweep_multiview_recovers_cavity_depth(tmp_path, monkeypatch):
    """A sweep capture whose LiDAR reads the cavity far too shallow (blurred, as on the
    real phantoms): multi-view stereo must recover depth and volume."""
    bundle = tmp_path / "sweep"
    gt = synthetic.make_sweep_bundle(str(bundle), 30.0, 24.0, 10.0, frames=7, lidar_blur_px=7)
    monkeypatch.setenv("MULTIVIEW_DEPTH", "0")
    lidar = local_run.run(str(bundle), str(tmp_path / "out_lidar"), sam="fake", narrate="skip")
    monkeypatch.setenv("MULTIVIEW_DEPTH", "1")
    m = local_run.run(str(bundle), str(tmp_path / "out_mv"), sam="fake", narrate="skip")
    q = m["meta"]["quality"]
    assert q["depthSource"] == "multiview", q["multiview"]
    assert lidar["depth_mm"] < 0.7 * gt["depth_mm"]                  # the LiDAR failure is reproduced
    assert abs(m["depth_mm"] - gt["depth_mm"]) <= 1.0
    assert abs(m["volume_ml"] - gt["volume_ml"]) / gt["volume_ml"] <= 0.12
    assert abs(m["bed_area_cm2"] - gt["bed_area_cm2"]) / gt["bed_area_cm2"] <= 0.05
    assert m["volume_estimate"]["confidence"] == "medium"
    assert "multi-view" in m["volume_estimate"]["method"]


def test_burst_capture_keeps_lidar_depth(tmp_path):
    """Burst captures (camera barely moves) must skip stereo and report LiDAR depth."""
    bundle = tmp_path / "burst"
    synthetic.make_bundle(str(bundle), *synthetic.PRESETS["round-30x30x4"][:5])
    m = local_run.run(str(bundle), str(tmp_path / "out"), sam="fake", narrate="skip")
    assert m["meta"]["quality"]["depthSource"] == "lidar"
    assert not m["meta"]["quality"]["multiview"]["used"]


def test_pose_convention_and_view_selection():
    from woundlib import multiview
    # ARKit camera at (0.1, 0, 0) m looking straight down -Z(world): columns x, y, z, t.
    ar = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0.1, 0, 0, 1]
    T = multiview.pose_cv(ar)
    assert np.allclose(T[:3, 3], [100, 0, 0])
    assert np.allclose(T[:3, 2], [0, 0, -1])            # OpenCV forward = ARKit -Z
    assert np.allclose(T[:3, 1], [0, -1, 0])            # OpenCV down = ARKit -Y
    ref = np.eye(4)
    poses = {i: np.eye(4) for i in range(1, 8)}
    for i, x in enumerate([-40, -25, -10, 3, 12, 30, 45], start=1):
        poses[i][0, 3] = x
    chosen = [i for i, _ in multiview.select_views(ref, poses, max_views=4)]
    assert 4 not in chosen                              # 3 mm baseline is too short
    assert 7 in chosen and 1 in chosen                  # both ends of the sweep


def test_frame_count_from_session():
    from woundlib import steps
    assert steps.frame_count({}) == 5
    assert steps.frame_count({"session": {"frameCount": 30}}) == 30
    assert steps.frame_count({"session": {"frameCount": "999"}}) == steps.MAX_FRAME_COUNT
    assert steps.frame_count({"session": {"frameCount": "x"}}) == 5


def test_volume_confidence():
    from woundlib import geometry
    good_q = {"wound_valid_fraction": 0.95, "plane_source": "peri_wound_ring"}
    assert geometry.volume_confidence({"depth_mm": 12.0}, good_q) == ("medium", [])
    conf, why = geometry.volume_confidence({"depth_mm": 3.0}, good_q)
    assert conf == "low" and len(why) == 1
    # the shallow-depth rule describes LiDAR smoothing; stereo-refined depth is exempt
    assert geometry.volume_confidence({"depth_mm": 3.0}, {**good_q, "depthSource": "multiview"}) == ("medium", [])
    conf, why = geometry.volume_confidence({"depth_mm": 12.0}, {"wound_valid_fraction": 0.5,
                                                               "plane_source": "wide_annulus"})
    assert conf == "low" and len(why) == 2


def test_depth_grid_inference():
    for (w, h), (W, H) in [((256, 192), (1920, 1440)), ((256, 144), (3840, 2160))]:
        d, c = imaging.decode_depth(np.zeros(w * h, "<f4").tobytes(), np.zeros(w * h, np.uint8).tobytes(), W, H)
        assert d.shape == (h, w) and c.shape == (h, w)


def test_labelling_and_holes():
    m = np.zeros((20, 20), bool)
    m[2:8, 2:8] = True
    m[12:18, 12:18] = True
    m[4:6, 4:6] = False                      # a hole
    lab = imaging.label(m)
    assert lab.max() == 2
    filled = imaging.fill_holes(m)
    assert filled[4:6, 4:6].all()
    comp = imaging.component_at(m, 15, 15)
    assert comp[12:18, 12:18].all() and not comp[2:8, 2:8].any()


def test_narration_checks():
    m = {"length_mm": 42.3, "width_mm": 28.7, "bed_area_cm2": 9.84, "depth_mm": 6.2, "peri_wound_area_cm2": 31.42,
         "volume_ml": 2.95}
    assert narration.check(narration.template(m), m) == []
    bad = narration.template(m) + " This should heal well."
    assert any("clinical term" in p for p in narration.check(bad, m))
    assert any("missing value" in p for p in narration.check(narration.template({**m, "depth_mm": 7.0}), m))
    assert narration.clean("**Length** ‑ 42.3 mm") == "Length - 42.3 mm"
