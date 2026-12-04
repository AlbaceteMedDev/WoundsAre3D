"""Shared pytest fixtures for PoC-woundscan/Backend/tests.

``runs`` serves tests/test_volume_lab.py and any test of your own in this folder (see
PoC-woundscan/Docs/LIDAR_VOLUME_GUIDE.md, section 8). volume_lab is imported inside the
fixture, so tests that do not use it are unaffected.
"""

import os
import sys

import pytest

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND not in sys.path:
    sys.path.append(BACKEND)               # volume_lab and a my_formulas.py kept next to it

VOLUME_LAB_FLAT_SYNTHETIC = ["ellipse-42x29x6", "round-30x30x4", "long-60x20x3"]


@pytest.fixture(scope="session")
def runs(tmp_path_factory):
    """Every pipeline run the volume_lab tests need, rendered and run once per session (in parallel).

    {key: (status dict, Scan)}. Keys: the three synthetic presets, "P4" and "P9" (all noise-free),
    "round k=0.97" and "round k=1.03" (noise-free, LiDAR scale error) and "stain" (zero volume,
    default noise). The runs go to a temporary directory.
    """
    from volume_lab import bench, load_scan
    from volume_lab import scenes as S

    cache = str(tmp_path_factory.mktemp("volume_lab_cache"))
    wanted = {name: S.get_scene(name, noise_mm=0.0) for name in VOLUME_LAB_FLAT_SYNTHETIC + ["P4", "P9"]}
    wanted["round k=0.97"] = S.get_scene("round-30x30x4", noise_mm=0.0, scale_k=0.97)
    wanted["round k=1.03"] = S.get_scene("round-30x30x4", noise_mm=0.0, scale_k=1.03)
    wanted["stain"] = S.get_scene("stain-40x30x0")                 # zero-volume scene, default noise
    sts = bench.run_scenes(list(wanted.values()), cache, jobs=min(4, os.cpu_count() or 1), log=lambda *a: None)
    out = {}
    for key, st in zip(wanted, sts):
        assert st["status"] == "COMPLETE", (key, st.get("error"))
        out[key] = (st, load_scan(st["out_dir"]))
    return out
