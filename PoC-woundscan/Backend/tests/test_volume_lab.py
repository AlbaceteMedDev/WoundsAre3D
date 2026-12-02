"""Tests for volume_lab: truth, formulas, sensitivities, the loader and the bench plug-in.

    cd PoC-woundscan/Backend && python -m pytest -q tests/test_volume_lab.py

Renders a handful of scenes, runs the real pipeline on them (tests/local_run.py with
a fake segmenter, no AWS) into a temporary directory, and checks the toolkit against exact
truth. Takes well under two minutes.
"""

import json
import math
import os
import sys
import textwrap

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)

from volume_lab import bench, load_frames, load_scan  # noqa: E402
from volume_lab import formulas as F  # noqa: E402
from volume_lab import scenes as S  # noqa: E402

FLAT_SYNTHETIC = ["ellipse-42x29x6", "round-30x30x4", "long-60x20x3"]
TWINS = ["P1", "P3", "P4", "P5", "P9"]


def _err(v, truth):
    return 100.0 * (v / truth - 1.0)


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    """Every pipeline run the tests need, rendered and run once (in parallel)."""
    cache = str(tmp_path_factory.mktemp("volume_lab_cache"))
    wanted = {name: S.get_scene(name, noise_mm=0.0) for name in FLAT_SYNTHETIC + ["P4", "P9"]}
    wanted["round k=0.97"] = S.get_scene("round-30x30x4", noise_mm=0.0, scale_k=0.97)
    wanted["round k=1.03"] = S.get_scene("round-30x30x4", noise_mm=0.0, scale_k=1.03)
    wanted["stain"] = S.get_scene("stain-40x30x0")                 # zero-volume scene, default noise
    sts = bench.run_scenes(list(wanted.values()), cache, jobs=min(4, os.cpu_count() or 1), log=lambda *a: None)
    out = {}
    for key, st in zip(wanted, sts):
        assert st["status"] == "COMPLETE", (key, st.get("error"))
        out[key] = (st, load_scan(st["out_dir"]))
    return out


# ----------------------------------------------------------------------------- truth

@pytest.mark.parametrize("name", FLAT_SYNTHETIC)
def test_synthetic_truth_converges(name):
    sc = S.synthetic_scene(name)
    closed = S.synthetic_truth(sc)
    coarse, fine = S.synthetic_truth_raycast(sc, 0.1), S.synthetic_truth_raycast(sc, 0.05)
    assert abs(coarse / fine - 1) < 1e-3                       # two resolutions agree within 0.1 %
    assert abs(fine / closed - 1) < 1e-3                       # and match the closed form
    # the rendered solid is larger than pi a b D / 2 (floor moved along the viewing rays)
    assert closed > math.pi * sc.length_mm * sc.width_mm * sc.depth_mm / 8


@pytest.mark.parametrize("pid", TWINS)
def test_twin_geometry_matches_truth_file(pid):
    coarse, fine = S.twin_geometry_check(pid, 0.1), S.twin_geometry_check(pid, 0.05)
    v1, v2 = coarse["volume_mm3"]["ours"], fine["volume_mm3"]["ours"]
    assert abs(v1 / v2 - 1) < 1e-3
    assert abs(fine["volume_mm3"]["rel_diff"]) < 1e-3          # cavity_volume_mm3 of truth_step.json
    assert abs(fine["opening_area_mm2"]["rel_diff"]) < 1e-3
    if "skin_area_mm2" in fine:                                 # P9: opening measured on the cylinder
        assert abs(fine["skin_area_mm2"]["rel_diff"]) < 1e-3


def test_ray_caster_sees_the_whole_cavity_or_less():
    p4 = S.twin_scene("P4")
    assert abs(S.visible_volume(p4, 0.1) / p4.truth_mm3() - 1) < 1e-3     # gentle walls: all visible
    p1 = S.twin_scene("P1", tilt_deg=20.0)
    assert S.visible_volume(p1, 0.1) < 0.995 * p1.truth_mm3()             # steep walls hide part


# ----------------------------------------------------------------------------- loader

def test_load_scan_reproduces_pipeline_numbers(runs):
    for key, (st, scan) in runs.items():
        checks = scan.check_against_pipeline()
        assert all(ok for _, _, ok in checks.values()), (key, checks)
        assert scan.depth_mm == scan.measurements["depth_mm"]
        assert round(scan.bed_area_mm2 / 100.0, 2) == scan.measurements["bed_area_cm2"]
        assert scan.best_frame == 4 and scan.segmentation_method.startswith("sam_vit_b")
    # a crop changes nothing per pixel
    st, scan = runs["round-30x30x4"]
    c = scan.cropped()
    assert c.w < scan.w and abs(F.frustum(c) - F.frustum(scan)) < 1e-6 * F.frustum(scan)


def test_load_frames_decodes_the_bundle(runs):
    st, scan = runs["P4"]
    frames = load_frames(st["bundle_dir"], strict=True)
    assert [f.index for f in frames] == [1, 2, 3, 4, 5]
    f = frames[3]
    assert f.depth_size == (256, 192) and f.rgb_size == (1920, 1440)
    assert abs(f.K_depth["fx"] - f.intrinsics["fx"] * 256 / 1920) < 1e-9
    assert f.valid().mean() > 0.9
    pts = f.points_mm()
    assert pts.shape == (192, 256, 3) and 150 < np.nanmedian(pts[..., 2]) < 260


# ----------------------------------------------------------------------------- formulas

@pytest.mark.parametrize("name", FLAT_SYNTHETIC)
def test_noise_free_flat_scenes(runs, name):
    st, scan = runs[name]
    assert abs(_err(F.frustum(scan), st["truth_mm3"])) < 1.0
    assert abs(_err(F.column_sum(scan), st["truth_mm3"])) < 3.0
    # with nothing raised above the plane the signed volume is the clipped one (to 0.05 %)
    clipped = float((np.clip(scan.recess_mm[scan.wound], 0, None) * scan.area_on_plane_mm2[scan.wound]).sum())
    assert abs(F.column_sum(scan) / clipped - 1) < 5e-4


def test_frustum_on_noise_free_twin(runs):
    st, scan = runs["P4"]
    assert abs(_err(F.frustum(scan), st["truth_mm3"])) < 1.0


def test_scale_gives_k_cubed(runs):
    _, s1 = runs["round-30x30x4"]
    for key, k in (("round k=0.97", 0.97), ("round k=1.03", 1.03)):
        _, sk = runs[key]
        for f in (F.frustum, F.column_sum, F.curved_lid):
            assert abs(f(sk) / f(s1) / k ** 3 - 1) < 2e-3, (key, f.__name__)
    # in software the scaling is exact
    assert abs(F.frustum(s1.scaled(1.03)) / F.frustum(s1) / 1.03 ** 3 - 1) < 1e-5


def test_lid_offset_moves_volume_by_area_times_offset(runs):
    _, scan = runs["ellipse-42x29x6"]
    area = scan.bed_area_mm2
    for f in (F.frustum, F.curved_lid):
        dv = f(scan.with_lid_offset(0.1)) - f(scan.with_lid_offset(-0.1))
        assert abs(dv / (0.2 * area) - 1) < 0.02, f.__name__
    dv = F.column_sum(scan.with_lid_offset(0.1)) - F.column_sum(scan.with_lid_offset(-0.1))
    assert 0.9 < dv / (0.2 * area) < 1.0                       # footprints shrink as the lid rises


def test_curved_lid_beats_plane_on_curved_limb(runs):
    st, scan = runs["P9"]
    plane_err = _err(F.frustum(scan), st["truth_mm3"])
    lid_err = _err(F.curved_lid(scan), st["truth_mm3"])
    assert abs(plane_err) > 20.0
    assert abs(lid_err) < 5.0
    assert abs(lid_err) < abs(plane_err) / 5


def test_clinical_baselines_use_reported_numbers(runs):
    _, scan = runs["round-30x30x4"]
    m = scan.measurements
    assert F.kundin(scan) == pytest.approx(0.327 * m["length_mm"] * m["width_mm"] * m["depth_mm"])
    assert F.half_ellipsoid(scan) == pytest.approx(math.pi / 6 * m["length_mm"] * m["width_mm"] * m["depth_mm"])


def test_uncertainty_is_unbiased_and_fast(runs):
    st, scan = runs["stain"]                                    # true volume 0
    r = F.with_uncertainty("frustum", scan, n=150, seed=3)
    assert r["seconds"] < 15
    assert r["ci95_mm3"][0] < r["nominal_mm3"] < r["ci95_mm3"][1]
    assert abs(r["mean_mm3"] - r["nominal_mm3"]) < 4 * r["sd_mm3"] / math.sqrt(r["n"]) + 1.0
    assert r["ci95_mm3"][0] < 0.0 < r["ci95_mm3"][1]            # the truth (0) is inside; nothing clipped
    _, round_scan = runs["round-30x30x4"]
    u = F.with_uncertainty("frustum", round_scan, n=100, sigma_k=0.0, lid=False, noise_mm=0.0)
    assert u["sd_mm3"] == pytest.approx(0.0, abs=1e-9)          # no error source, no spread


# ----------------------------------------------------------------------------- bench plug-in

def test_user_formula_plugs_into_the_bench(runs, tmp_path):
    st, scan = runs["round-30x30x4"]
    mod = tmp_path / "my_formulas.py"
    mod.write_text(textwrap.dedent('''
        import numpy as np

        def double_frustum(scan):
            """Twice the frustum volume (a test formula)."""
            from volume_lab.formulas import frustum
            return 2.0 * frustum(scan)
    '''))
    out = tmp_path / "out"
    res = bench.main(["--scan", st["out_dir"], "--formula", f"{mod}:double_frustum", "--truth-mm3",
                      str(st["truth_mm3"]), "--no-uncertainty", "--out", str(out)], log=lambda *a: None)
    assert res["volumes"]["double_frustum"] == pytest.approx(2.0 * F.frustum(scan))
    saved = json.loads((out / "scan_results.json").read_text())
    assert "double_frustum" in saved["volumes"]
    # module:function form, imported from the current directory
    cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        name, f = F.get_formula("my_formulas:double_frustum")
        assert name == "double_frustum" and f(scan) == pytest.approx(2.0 * F.frustum(scan))
    finally:
        os.chdir(cwd)
