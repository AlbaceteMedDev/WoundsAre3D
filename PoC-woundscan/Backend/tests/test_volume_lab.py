"""Tests for volume_lab: truth, formulas, sensitivities, uncertainty, the loader and the bench.

    cd PoC-woundscan/Backend && python -m pytest -q tests/test_volume_lab.py

Renders a handful of scenes, runs the real pipeline on them (tests/local_run.py with
a fake segmenter, no AWS) into a temporary directory, and checks the toolkit against exact
truth. The pipeline runs are the session fixture ``runs`` in tests/conftest.py. Takes
about half a minute.
"""

import json
import math
import os
import shutil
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


# runs: every pipeline run these tests need, built once per session, is in tests/conftest.py.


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


def test_bundled_truth_matches_the_repository_files():
    """volume_lab/phantoms must equal the fields volume_lab uses from docs/phantoms, exactly.

    If this fails, the truth files changed: refresh the copy with
    ``python -c "from volume_lab import scenes; scenes.write_bundled_truth()"``.
    """
    src = S.repo_phantoms_dir()
    if src is None:
        pytest.skip("docs/phantoms is not in this checkout; the bundled copy is what the toolkit uses")
    expected = S.bundled_truth_records(src)
    assert sorted(expected) == sorted(S.TRUTH_FILES)
    for fn, rows in expected.items():
        with open(os.path.join(S.BUNDLED_PHANTOMS_DIR, fn)) as f:
            bundled = json.load(f)
        assert bundled == rows, f"{fn} differs from docs/phantoms; run scenes.write_bundled_truth()"
    ids = [r["id"] for rows in expected.values() for r in rows]
    assert ids == [f"P{i}" for i in range(1, 11)] + [f"W{i}" for i in range(1, 9)]


def test_truth_lookup_order(monkeypatch, tmp_path):
    """$VOLUME_LAB_PHANTOMS first, then the repository's docs/phantoms, then the bundled copy."""
    monkeypatch.delenv("VOLUME_LAB_PHANTOMS", raising=False)
    if S.repo_phantoms_dir() is not None:
        assert S.phantoms_dir() == S.repo_phantoms_dir()
    monkeypatch.setattr(S, "repo_phantoms_dir", lambda: None)          # a copy of PoC-woundscan alone
    assert S.phantoms_dir() == S.BUNDLED_PHANTOMS_DIR
    assert S.truth_volume_mm3("P4") == 11309.734
    assert S.phantom_truth("P10")["with_lid"]["L1"]["visible"] == 6785.84
    assert S.phantom_truth("W4")["total_volume_mm3"] > S.truth_volume_mm3("W4")
    assert S.cavity("P9").cyl == 60.0                                  # twin geometry comes from it too
    monkeypatch.setenv("VOLUME_LAB_PHANTOMS", S.BUNDLED_PHANTOMS_DIR)
    assert S.phantoms_dir() == S.BUNDLED_PHANTOMS_DIR
    monkeypatch.setenv("VOLUME_LAB_PHANTOMS", str(tmp_path))           # set, but holds no truth file
    with pytest.raises(FileNotFoundError):
        S.phantoms_dir()


def test_scene_labels_show_every_override():
    for name in S.DEFAULT_SCENES:
        assert S.get_scene(name).label == name
    assert S.get_scene("P5", noise_mm=0.0, distance_mm=150.0).label == "P5 noise=0 dist=150"
    assert S.get_scene("P4", distance_mm=250.0, tilt_deg=10.0).label == "P4 dist=250 tilt=10"
    sc = S.get_scene("ellipse-42x29x6", depth_mm=3.0, noise_mm=0.0)
    assert sc.label == "ellipse-42x29x6 noise=0 size=42.3x28.7x3"
    assert sc.key() != S.get_scene("ellipse-42x29x6", noise_mm=0.0).key()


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


def test_load_scan_finds_the_scan_in_every_layout(runs, tmp_path):
    """The layouts of LIDAR_VOLUME_GUIDE.md section 3, built from one run: the scan id is found without help."""
    st, scan = runs["round-30x30x4"]
    sid = "c68f781e-0000-4000-8000-000000000001"
    work = os.path.join(st["out_dir"], "state", "work", "local-scan")
    meas = os.path.join(st["out_dir"], "assets", "processed", "local-scan", "measurements.json")
    frames = os.path.join(st["out_dir"], "assets", "scans", "local-scan", "frames")
    flat, bucket, fetch = tmp_path / "flat", tmp_path / "bucket", tmp_path / "fetch"
    shutil.copytree(work, flat)                                          # aws s3 sync .../work/<id>/ DIR/
    shutil.copy(meas, flat)
    shutil.copytree(work, bucket / "work" / sid)                         # DIR/work/<id>/ + DIR/processed/<id>/
    os.makedirs(bucket / "processed" / sid)
    shutil.copy(meas, bucket / "processed" / sid)
    os.makedirs(fetch / sid)                                             # fiducial_scale_check's DIR/<id>/
    for fn in ("preprocess.npz", "segment.npz"):                         # (no geometry.npz: plane refitted)
        shutil.copy(os.path.join(work, fn), fetch / sid)
    shutil.copy(meas, fetch / sid)
    v = F.frustum(scan)
    for d, want in ((flat, "local-scan"), (bucket, sid), (fetch, sid)):
        s = load_scan(str(d))
        assert s.scan_id == want and F.frustum(s) == pytest.approx(v, rel=1e-9), d
        assert all(ok for _, _, ok in s.check_against_pipeline().values()), d
    with pytest.raises(FileNotFoundError, match="frames/"):              # no raw frames copied: a clear error
        load_scan(str(flat)).frames()
    shutil.copytree(frames, flat / "frames")                             # aws s3 sync .../scans/<id>/frames/ DIR/frames/
    assert [f.index for f in load_scan(str(flat)).frames()] == [1, 2, 3, 4, 5]
    shutil.copytree(bucket / "work" / sid, bucket / "work" / "another-scan")
    with pytest.raises(ValueError, match="scan id"):                     # two scans: the id must be given
        load_scan(str(bucket))
    assert load_scan(str(bucket), sid).scan_id == sid
    # the bench's --scan finds the id too, and warns that most of P10 is out of sight
    res = bench.main(["--scan", str(fetch), "--truth-id", "P10", "--no-uncertainty", "--only", "frustum",
                      "--out", str(tmp_path / "out")], log=lambda *a: None)
    assert res["volumes"]["frustum"] == pytest.approx(v, rel=1e-9)
    assert res["truth_notes"] and "6785.8" in res["truth_notes"][0]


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
    assert scan.with_lid_offset(0.1).with_lid_offset(0.1).lid_offset_mm == 0.1     # it sets, not adds

    def frustum_ring_median_lid(s):                            # LIDAR_VOLUME_GUIDE.md section 8
        base = s.with_lid_offset(0.0)
        shift = float(np.median(base.height_mm[base.ring & base.valid]))
        return F.frustum(s.with_lid_offset(shift + s.lid_offset_mm))

    for f in (F.frustum, F.curved_lid, frustum_ring_median_lid):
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


def _preprocess_like_pipeline(z_mm, sigma_mm, rng, w, h):
    """steps.preprocess on one frame: noise, 5 % dropouts, confidence filter, 3x3 median, in-painting, resampling."""
    from woundlib import imaging
    d = ((z_mm + rng.normal(0.0, sigma_mm, z_mm.shape)) / 1000.0).astype(np.float32)
    conf = np.full(z_mm.shape, 2, np.uint8)
    conf[rng.random(z_mm.shape) < 0.05] = 0
    valid = np.isfinite(d) & (d > 0.05) & (d < 3.0) & (conf >= 1)
    d = imaging.median3(d, valid)
    v = np.isfinite(d)
    d, _ = imaging.fill_invalid(np.nan_to_num(d), v, iterations=96)
    return imaging.resample_bilinear(d, w, h), imaging.resample_nearest(v, w, h)


def test_uncertainty_spread_matches_replicate_scans(runs):
    """with_uncertainty's spread (scale off) must match the spread of real replicate scans:
    fresh 0.4 mm LiDAR noise through the pipeline's own pre-processing, plane refitted each time."""
    from woundlib import geometry
    _, base = runs["P4"]                                       # noise-free twin: masks and intrinsics
    z, _, _ = S.render_twin_depth(S.twin_scene("P4", noise_mm=0.0))
    rng = np.random.default_rng(5)
    vols, first = [], None
    for i in range(60):
        dep, val = _preprocess_like_pipeline(z, 0.4, rng, base.w, base.h)
        s = base.replace(depth_m=dep, valid=val)
        n, d = geometry.fit_plane(s.points_mm[s.ring & s.valid])
        e1, e2 = geometry.plane_basis(n, base.e1)
        s = s.replace(plane_n=n, plane_d=d, e1=e1, e2=e2)
        vols.append(F.frustum(s))
        first = first or s
    u = F.with_uncertainty("frustum", first, n=150, sigma_k=0.0, seed=1)
    ratio = float(np.std(vols, ddof=1)) / u["sd_mm3"]
    assert 0.7 < ratio < 1.4, ratio
    assert 0.3 < u["settings"]["noise_mm_lidar_px"] < 0.5      # the auto estimate recovers the raw 0.4 mm


# ----------------------------------------------------------------------------- bench plug-in

PROBE = "_volume_lab_plugin_probe"                             # a module name no developer will pick


def test_user_formula_plugs_into_the_bench(runs, tmp_path):
    st, scan = runs["round-30x30x4"]
    mod = tmp_path / f"{PROBE}.py"
    mod.write_text(textwrap.dedent('''
        import numpy as np

        def double_frustum(scan):
            """Twice the frustum volume (a test formula)."""
            from volume_lab.formulas import frustum
            return 2.0 * frustum(scan)

        def frustum_under_a_formula_name_this_long(scan):
            """The frustum volume (a layout test)."""
            from volume_lab.formulas import frustum
            return frustum(scan)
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
        name, f = F.get_formula(f"{PROBE}:double_frustum")
        assert name == "double_frustum" and f(scan) == pytest.approx(2.0 * F.frustum(scan))
    finally:
        os.chdir(cwd)
        sys.modules.pop(PROBE, None)
        while str(tmp_path) in sys.path:
            sys.path.remove(str(tmp_path))
    # a long formula name keeps the scoreboard's columns aligned
    long_name = "frustum_under_a_formula_name_this_long"
    res = bench.main(["--scan", st["out_dir"], "--formula", f"{mod}:{long_name}", "--no-uncertainty",
                      "--out", str(out)], log=lambda *a: None)
    lines = (out / "scan_scoreboard.txt").read_text().splitlines()
    head = next(ln for ln in lines if ln.startswith("formula"))
    row = next(ln for ln in lines if ln.startswith(long_name))
    end = head.index("volume mm3") + len("volume mm3")
    assert row[len(long_name)] == " " and row[:end].endswith(f"{res['volumes'][long_name]:.1f}")
