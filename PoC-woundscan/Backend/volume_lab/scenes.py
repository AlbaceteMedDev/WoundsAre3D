r"""Synthetic test scenes with an exact known volume, written as iOS capture bundles.

Every scene is written in the exact upload format (frame_{1..5}_{rgb.jpg, depth.bin,
confidence.bin, intrinsics.json, metadata.json}), so the real pipeline runs on it
(tests/local_run.py with a fake segmenter that thresholds the red wound colour).

Two families:

* ``synthetic`` - the PoC's own presets, rendered by ``tests/synthetic.py``
  (``make_bundle``): an elliptical paraboloid cavity in a tilted skin plane. That
  renderer moves each floor point along its viewing ray, so the rendered solid is
  slightly larger than :math:`\pi a b D/2`. Its exact volume, with
  :math:`|d| = \text{distance}\cdot\cos(\text{tilt})` the camera-to-plane distance, is

  .. math:: V = \pi a b\left(\frac{D}{2} + \frac{D^2}{3|d|} + \frac{D^3}{12|d|^2}\right)

  (``synthetic_truth``), cross-checked by a fine ray-cast frustum sum.

* ``twin`` - digital twins of the printed phantoms P1-P5 and P7-P9 (docs/phantoms). The
  cavity of each is the analytic surface defined in docs/phantoms/make_phantoms_step.py,
  cut into a flat skin surface (a 60 mm-radius cylinder for P9), and every depth pixel is
  found by true ray casting. As printed, the skin is the top of an 80 mm block standing
  on a table (``block_mm=0`` gives unbounded skin instead), so a 20 mm ring around the
  wider cavities runs off the block, as it will on a real scan. Truth is
  ``cavity_volume_mm3`` from docs/phantoms/truth_step.json, so the same number scores a
  real scan of the printed part. ``twin_geometry_check`` integrates the analytic height
  field to prove the definitions match that file; ``visible_volume`` gives the part of
  the cavity one camera can see (less than the truth when steep walls hide some of it).

The phantom truth (geometry and truth fields of truth_step.json and truth_lifelike.json)
is read from $VOLUME_LAB_PHANTOMS if set, else from the repository's docs/phantoms, else
from the copy bundled in volume_lab/phantoms (``phantoms_dir``), so the toolkit also works
in a copy of PoC-woundscan alone. ``write_bundled_truth`` refreshes that copy, and a test
checks it still matches docs/phantoms.

Options on every scene: camera distance, tilt and rotation; depth noise; random
confidence dropouts; a contiguous invalid hole (specular glare); and a LiDAR depth
scale factor ``k`` (it biases the depth only; the truth is unchanged).

The pipeline runs with ``fake_sam``: tests/local_run.py's colour threshold plus the
block's top face as a second object, so steps.segment finds a "container" and takes
the wound-locator path it takes on real phantom scans.
"""

from __future__ import annotations

import contextlib
import dataclasses
import glob
import hashlib
import io
import json
import math
import os
import shutil
import sys
import time
import types

import numpy as np
from PIL import Image, ImageFilter

from . import BACKEND_DIR, SHARED_DIR, TESTS_DIR

if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)
import synthetic  # noqa: E402  (PoC-woundscan/Backend/tests/synthetic.py)

SCENES_VERSION = "1"

# The twins use a 4:3 frame (the iOS app asks ARKit for a 1920-px-wide format,
# ARLiDARCaptureSession.swift preferredVideoFormat) with synthetic.py's focal length and
# principal-point offset scaled to 1920 px. This is a modelling choice, not a measured
# iPhone calibration.
TWIN_RGB_W, TWIN_RGB_H = 1920, 1440
TWIN_DEPTH_W, TWIN_DEPTH_H = 256, 192
TWIN_FX = TWIN_FY = synthetic.FX / 2.0
TWIN_CX = (synthetic.CX + 0.5) / 2.0 - 0.5
TWIN_CY = (TWIN_RGB_H / 2.0 - 0.5) + ((synthetic.CY + 0.5) / 2.0 - 0.5 - (synthetic.RGB_H / 4.0 - 0.5))

SKIN_RGB = np.array([224, 182, 160], dtype=np.float64)       # synthetic.py's colours, so the
BED_RGB = np.array([150, 40, 45], dtype=np.float64)          # fake segmenter's threshold works the same
TABLE_RGB = np.array([46, 48, 54], dtype=np.float64)         # what the printed block stands on
PHANTOM_BLOCK_MM = 80.0                                      # make_phantoms_step.py: L = 80.0 (block side)

EXTRA_PRESETS = {
    # a painted ellipse on flat skin: zero volume, for bias checks
    "stain-40x30x0": (40.0, 30.0, 0.0, 220, 8, 20),
}
SYNTHETIC_PRESETS = dict(synthetic.PRESETS, **EXTRA_PRESETS)
TWIN_KINDS = ("hemisphere", "cone", "paraboloid", "lobed", "stadium")
DEFAULT_SCENES = ["ellipse-42x29x6", "round-30x30x4", "long-60x20x3", "P1", "P3", "P4", "P5", "P9"]
TWIN_DEFAULTS = dict(distance_mm=200.0, tilt_deg=8.0, rot_deg=20.0)


# ============================================================================ phantom truth

REPO_ROOT = os.path.dirname(os.path.dirname(BACKEND_DIR))                  # PoC-woundscan's parent
BUNDLED_PHANTOMS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "phantoms")
TRUTH_FILES = ("truth_step.json", "truth_lifelike.json")
# The geometry and truth fields volume_lab uses, per truth file. volume_lab/phantoms holds
# exactly these fields of every record with a truth volume (write_bundled_truth).
BUNDLED_TRUTH_FIELDS = {
    "truth_step.json": ("id", "geometry", "height_mm", "cavity_volume_mm3", "opening_area_mm2", "opening_area_note",
                        "skin_area_mm2", "max_depth_mm", "truth_note", "with_lid", "chamber_volume_mm3",
                        "chamber_area_mm2", "chamber_depth_mm"),
    "truth_lifelike.json": ("id", "name", "wound", "block_mm", "skin_plane_z_mm", "volume_mm3", "total_volume_mm3",
                            "undermining", "area_mm2", "perimeter_mm", "length_mm", "width_mm", "longest_mm",
                            "longest_angle_deg", "width_across_longest_mm", "max_depth_mm", "bed_surface_area_mm2"),
}


def repo_phantoms_dir():
    """docs/phantoms at the root of the repository that holds this package, or None."""
    d = os.path.join(REPO_ROOT, "docs", "phantoms")
    return d if os.path.exists(os.path.join(d, "truth_step.json")) else None


def phantoms_dir():
    """Directory the phantom truth is read from.

    In this order: $VOLUME_LAB_PHANTOMS when set, the repository's docs/phantoms when
    found, else the copy bundled with the package (volume_lab/phantoms).
    """
    env = os.environ.get("VOLUME_LAB_PHANTOMS")
    if env:
        if not os.path.exists(os.path.join(env, "truth_step.json")):
            raise FileNotFoundError(f"VOLUME_LAB_PHANTOMS={env} holds no truth_step.json; unset it to use "
                                    "docs/phantoms or the copy bundled in volume_lab/phantoms")
        return env
    return repo_phantoms_dir() or BUNDLED_PHANTOMS_DIR


_TRUTH_CACHE = {}


def load_truth(d=None):
    """{id: record} from the truth files in ``d`` (default ``phantoms_dir()``); records gain ``_file``."""
    d = os.path.abspath(d or phantoms_dir())
    if d not in _TRUTH_CACHE:
        recs = {}
        for fn in TRUTH_FILES:
            p = os.path.join(d, fn)
            if os.path.exists(p):
                with open(p) as f:
                    for row in json.load(f):
                        recs[row["id"]] = dict(row, _file=fn)
        _TRUTH_CACHE[d] = recs
    return _TRUTH_CACHE[d]


def phantom_truth(pid):
    """The truth record of a printed part: truth_step.json (P*) or truth_lifelike.json (W*)."""
    recs = load_truth()
    if pid not in recs:
        raise KeyError(f"{pid} is not in the phantom truth files in {phantoms_dir()}")
    return recs[pid]


def bundled_truth_records(src_dir):
    """What volume_lab/phantoms must hold for the truth files in ``src_dir``: {file name: [record, ...]}.

    Every record with a truth volume (P1-P10, W1-W8), reduced to ``BUNDLED_TRUTH_FIELDS``.
    """
    out = {}
    for fn, keep in BUNDLED_TRUTH_FIELDS.items():
        with open(os.path.join(src_dir, fn)) as f:
            rows = json.load(f)
        out[fn] = [{k: r[k] for k in keep if k in r} for r in rows if "cavity_volume_mm3" in r or "volume_mm3" in r]
    return out


def write_bundled_truth(src_dir=None, dst_dir=BUNDLED_PHANTOMS_DIR):
    """Refresh the bundled copy (volume_lab/phantoms) from docs/phantoms after the truth files change."""
    src_dir = src_dir or repo_phantoms_dir()
    if src_dir is None:
        raise FileNotFoundError("docs/phantoms not found at the repository root; pass src_dir")
    os.makedirs(dst_dir, exist_ok=True)
    for fn, rows in bundled_truth_records(src_dir).items():
        with open(os.path.join(dst_dir, fn), "w") as f:
            json.dump(rows, f, indent=1)
            f.write("\n")
    _TRUTH_CACHE.pop(os.path.abspath(dst_dir), None)


def truth_volume_mm3(pid):
    """Truth volume for a part id: cavity_volume_mm3 (P1-P10) or volume_mm3 (W1-W8, visible part).

    P10's cavity_volume_mm3 includes an undermined pocket no single camera view sees (its
    ``with_lid`` entry splits it into visible and hidden); W4's volume_mm3 leaves its pocket
    out (``total_volume_mm3`` includes it).
    """
    t = phantom_truth(pid)
    return float(t["cavity_volume_mm3"] if "cavity_volume_mm3" in t else t["volume_mm3"])


# ============================================================================ scene spec

@dataclasses.dataclass(frozen=True)
class Scene:
    """What to render. Units: mm and degrees; ``scale_k`` multiplies every depth sample."""

    name: str
    family: str                       # "synthetic" or "twin"
    distance_mm: float
    tilt_deg: float
    rot_deg: float
    noise_mm: float = 0.4             # Gaussian depth noise per sample per frame (synthetic.py default)
    dropout: float = 0.05             # fraction of samples given confidence 0 (synthetic.py default)
    hole_mm: float = 0.0              # radius of a contiguous invalid patch (glare)
    hole_offset_mm: tuple = (0.0, 0.0)  # its centre, in the cavity's own axes
    scale_k: float = 1.0              # LiDAR depth scale error
    seed: int = 1
    depth_supersample: int = 1        # 1 = point sampling at the depth-pixel centre (as synthetic.py)
    block_mm: float = PHANTOM_BLOCK_MM  # twins: side of the printed block on its table; 0 = unbounded skin
    length_mm: float = 0.0            # synthetic family only
    width_mm: float = 0.0
    depth_mm: float = 0.0

    @property
    def variant(self):
        """What differs from the scene's defaults, e.g. ``noise=0 dist=150``: shown in labels and cache names."""
        bits = []
        if self.noise_mm != 0.4:
            bits.append(f"noise={self.noise_mm:g}")
        if self.dropout != 0.05:
            bits.append(f"drop={self.dropout:g}")
        if self.hole_mm:
            bits.append(f"hole={self.hole_mm:g}")
        if self.scale_k != 1.0:
            bits.append(f"k={self.scale_k:g}")
        if self.seed != 1:
            bits.append(f"seed={self.seed}")
        if self.family == "synthetic" and self.name in SYNTHETIC_PRESETS:
            L, W, D, dist, tilt, rot = (float(v) for v in SYNTHETIC_PRESETS[self.name])
            if (self.length_mm, self.width_mm, self.depth_mm) != (L, W, D):
                bits.append(f"size={self.length_mm:g}x{self.width_mm:g}x{self.depth_mm:g}")
        else:
            dist, tilt, rot = TWIN_DEFAULTS["distance_mm"], TWIN_DEFAULTS["tilt_deg"], TWIN_DEFAULTS["rot_deg"]
        if self.distance_mm != dist:
            bits.append(f"dist={self.distance_mm:g}")
        if self.tilt_deg != tilt:
            bits.append(f"tilt={self.tilt_deg:g}")
        if self.rot_deg != rot:
            bits.append(f"rot={self.rot_deg:g}")
        if self.family == "twin" and self.block_mm != PHANTOM_BLOCK_MM:
            bits.append(f"block={self.block_mm:g}")
        return " ".join(bits)

    @property
    def label(self):
        return f"{self.name} {self.variant}".strip()

    def key(self):
        src = json.dumps(dataclasses.asdict(self), sort_keys=True) + SCENES_VERSION + _source_hash(
            [__file__, synthetic.__file__])
        return hashlib.sha1(src.encode()).hexdigest()[:12]

    def truth_mm3(self):
        """Exact volume of the rendered cavity (independent of noise, holes and k)."""
        if self.family == "synthetic":
            return synthetic_truth(self)
        return truth_volume_mm3(self.name)

    def truth_source(self):
        if self.family == "synthetic":
            return "closed form of the ray-displaced paraboloid (scenes.synthetic_truth)"
        return f"{phantom_truth(self.name)['_file']} cavity_volume_mm3"


def synthetic_scene(name, **opts):
    """A tests/synthetic.py preset (or EXTRA_PRESETS) as a Scene; ``opts`` override the defaults."""
    L, W, D, dist, tilt, rot = SYNTHETIC_PRESETS[name]
    base = dict(name=name, family="synthetic", distance_mm=float(dist), tilt_deg=float(tilt), rot_deg=float(rot),
                length_mm=float(L), width_mm=float(W), depth_mm=float(D), block_mm=0.0)
    opts = {k: v for k, v in opts.items() if k != "block_mm"}      # synthetic.py's skin is unbounded
    base.update({k: v for k, v in opts.items() if v is not None})
    return Scene(**base)


def twin_scene(pid, **opts):
    """Digital twin of printed phantom ``pid`` (P1-P5, P7-P9) as a Scene."""
    cav = cavity(pid)                       # validates the id
    base = dict(name=cav.pid, family="twin", **TWIN_DEFAULTS)
    base.update({k: v for k, v in opts.items() if v is not None})
    return Scene(**base)


def get_scene(name, **opts):
    """Scene by name: a synthetic preset name or a phantom id (P1...)."""
    if name in SYNTHETIC_PRESETS:
        return synthetic_scene(name, **opts)
    return twin_scene(name, **opts)


def available_scenes():
    twins = []
    try:
        for i in range(1, 11):
            pid = f"P{i}"
            try:
                cavity(pid)
                twins.append(pid)
            except (KeyError, ValueError):
                pass
    except FileNotFoundError:
        pass
    return sorted(SYNTHETIC_PRESETS) + twins


# ============================================================================ synthetic family truth

def _synthetic_axes(tilt_deg, rot_deg):
    """Plane normal and ellipse axes in camera coordinates, exactly as synthetic._surface."""
    t = math.radians(tilt_deg)
    n = np.array([0.0, math.sin(t), -math.cos(t)])
    e1 = np.array([1.0, 0.0, 0.0])
    e2 = np.cross(n, e1)
    r = math.radians(rot_deg)
    ax1 = math.cos(r) * e1 + math.sin(r) * e2
    ax2 = np.cross(n, ax1)
    return n, ax1, ax2


def synthetic_truth(scene):
    """Closed-form volume of the solid synthetic._surface renders (rays, not normals).

    The cavity is the set of points on viewing rays between the plane and the floor,
    where the floor point sits ``r = D (1 - q)`` below the plane. A cone from the camera
    to a plane patch dA at perpendicular distance |d| holds |d| dA / 3, and scaling the
    ray by ``lambda = 1 + r / |d|`` scales that by lambda^3, so
    V = |d|/3 * integral (lambda^3 - 1) dA, which integrates over the ellipse to the
    expression in the module docstring.
    """
    a, b, D = scene.length_mm / 2.0, scene.width_mm / 2.0, scene.depth_mm
    hd = scene.distance_mm * math.cos(math.radians(scene.tilt_deg))
    return math.pi * a * b * (D / 2.0 + D * D / (3.0 * hd) + D ** 3 / (12.0 * hd * hd))


def synthetic_truth_raycast(scene, pixel_mm=0.05):
    """Fine ray-cast frustum sum of the same solid, using synthetic._surface itself.

    A virtual camera with the scene's pose and pixels ``pixel_mm`` wide on the skin
    covers the cavity; each pixel adds (z1^3 - z0^3) / (3 f^2) between the plane (z0)
    and the floor (z1). Converges to ``synthetic_truth`` as ``pixel_mm`` shrinks.
    """
    a, b, D = scene.length_mm / 2.0, scene.width_mm / 2.0, scene.depth_mm
    n, ax1, ax2 = _synthetic_axes(scene.tilt_deg, scene.rot_deg)
    p0 = np.array([0.0, 0.0, scene.distance_mm])
    th = np.linspace(0, 2 * math.pi, 721)
    rim = p0 + (a * np.cos(th))[:, None] * ax1 + (b * np.sin(th))[:, None] * ax2
    un, vn = rim[:, 0] / rim[:, 2], rim[:, 1] / rim[:, 2]
    f = scene.distance_mm / pixel_mm
    pad = 3.0 / f
    u0, u1, v0, v1 = un.min() - pad, un.max() + pad, vn.min() - pad, vn.max() + pad
    w, h = int(math.ceil((u1 - u0) * f)), int(math.ceil((v1 - v0) * f))
    cx, cy = -u0 * f, -v0 * f
    z1, inside = synthetic._surface(w, h, f, f, cx, cy, scene.distance_mm, scene.tilt_deg, a, b, D, scene.rot_deg)
    z0, _ = synthetic._surface(w, h, f, f, cx, cy, scene.distance_mm, scene.tilt_deg, a, b, 0.0, scene.rot_deg)
    z0, z1 = z0[inside], z1[inside]
    return float(((z1 - z0) * (z1 * z1 + z1 * z0 + z0 * z0)).sum() / (3.0 * f * f))


def _synthetic_plane_coords(scene, w, h, fx, fy, cx, cy):
    """In-plane coordinates (s1, s2) along the ellipse axes of each pixel's plane hit (mm)."""
    n, ax1, ax2 = _synthetic_axes(scene.tilt_deg, scene.rot_deg)
    p0 = np.array([0.0, 0.0, scene.distance_mm])
    u = (np.arange(w, dtype=np.float64)[None, :] - cx) / fx
    v = (np.arange(h, dtype=np.float64)[:, None] - cy) / fy
    rx, ry = u + 0 * v, v + 0 * u
    tt = (n @ p0) / (n[0] * rx + n[1] * ry + n[2])
    X = np.stack([rx * tt, ry * tt, tt], -1) - p0
    return X @ ax1, X @ ax2


# ============================================================================ phantom cavities

class Cavity:
    """Analytic cavity of a printed phantom, in a skin frame (mm).

    Frame: origin on the skin directly above the cavity centre (for P9, on the
    cylinder's crown), x and y as in make_phantoms_step.py, z out of the part (towards
    the camera). ``top(x)`` is the skin height (0, or the cylinder of P9); ``depth(x, y)``
    the cavity depth measured vertically below the skin, exactly as make_phantoms_step.py
    builds it (P9's paraboloid is sheared vertically, so its depth is measured from the
    local cylinder surface). With ``block_mm`` the skin is the top of a block that wide
    standing on a table ``part_height`` below the crown, as printed; without it the skin
    is unbounded (P9's cylinder then meets the table plane).
    """

    def __init__(self, pid, block_mm=0.0):
        t = phantom_truth(pid)
        g = t.get("geometry", {})
        kind = g.get("kind")
        if kind not in TWIN_KINDS:
            raise ValueError(f"{pid} ({kind}) has no single-view twin: only {', '.join(TWIN_KINDS)} cavities")
        self.pid, self.kind, self.g = pid, kind, g
        self.part_height = float(g["height"])
        self.cyl = float(g["cyl"]) if g.get("cyl") else None
        self.half = float(block_mm) / 2.0 if block_mm else None
        self.truth = t
        self.max_depth = float(g.get("R") if kind == "hemisphere" else g["h"])

    def in_footprint(self, x, y):
        """True on the block's top face (everywhere when the skin is unbounded)."""
        if self.half is None:
            return np.ones(np.broadcast(np.asarray(x), np.asarray(y)).shape, dtype=bool)
        return (np.abs(x) <= self.half) & (np.abs(y) <= self.half)

    # -- skin
    def top(self, x):
        x = np.asarray(x, dtype=np.float64)
        if not self.cyl:
            return np.zeros_like(x)
        Rc = self.cyl
        with np.errstate(invalid="ignore"):
            z = np.sqrt(np.maximum(Rc * Rc - x * x, 0.0)) - Rc
        return np.where(np.abs(x) < Rc, np.maximum(z, -self.part_height), -self.part_height)

    def top_slope(self, x):
        """d top / dx (only P9's cylinder is not flat)."""
        x = np.asarray(x, dtype=np.float64)
        if not self.cyl:
            return np.zeros_like(x)
        Rc = self.cyl
        z = self.top(x)
        on_cyl = z > -self.part_height
        with np.errstate(divide="ignore", invalid="ignore"):
            s = -x / np.sqrt(np.maximum(Rc * Rc - x * x, 1e-12))
        return np.where(on_cyl, s, 0.0)

    # -- opening and depth
    def _polar(self, x, y):
        return np.hypot(x, y), np.arctan2(y, x)

    def rim_radius(self, theta):
        g = self.g
        if self.kind in ("hemisphere", "cone"):
            return np.full_like(np.asarray(theta, dtype=np.float64), g["R"])
        if self.kind == "lobed":
            th = np.asarray(theta, dtype=np.float64)
            return g["R0"] * (1 + sum(A * np.cos(m * th + p) for m, A, p in g["lobes"]))
        raise NotImplementedError

    def depth(self, x, y):
        """Vertical depth (mm) of the cavity below the skin at (x, y); 0 outside the opening."""
        x = np.asarray(x, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64)
        g, k = self.g, self.kind
        if k == "hemisphere":
            d = np.sqrt(np.maximum(g["R"] ** 2 - x * x - y * y, 0.0))
        elif k == "cone":
            d = g["h"] * np.maximum(1.0 - np.hypot(x, y) / g["R"], 0.0)
        elif k == "paraboloid":
            d = g["h"] * np.maximum(1.0 - (x / g["a"]) ** 2 - (y / g["b"]) ** 2, 0.0)
        elif k == "lobed":
            rho, th = self._polar(x, y)
            d = g["h"] * np.maximum(1.0 - (rho / self.rim_radius(th)) ** 2, 0.0)
        elif k == "stadium":
            dx = np.maximum(np.abs(x) - g["seg"] / 2.0, 0.0)
            d = g["h"] * np.maximum(1.0 - (dx * dx + y * y) / g["R"] ** 2, 0.0)
        else:
            raise NotImplementedError(k)
        return d

    def inside(self, x, y):
        return self.depth(x, y) > 0

    def surface(self, x, y):
        """Height of the visible surface: skin minus cavity depth, or the table off the block."""
        s = self.top(x) - self.depth(x, y)
        if self.half is None:
            return s
        return np.where(self.in_footprint(x, y), s, -self.part_height)

    def half_extent(self):
        g, k = self.g, self.kind
        if k in ("hemisphere", "cone"):
            return g["R"], g["R"]
        if k == "paraboloid":
            return g["a"], g["b"]
        if k == "lobed":
            r = self.rim_radius(np.linspace(0, 2 * math.pi, 3601)).max()
            return r, r
        if k == "stadium":
            return g["seg"] / 2.0 + g["R"], g["R"]
        raise NotImplementedError

    def rim_points(self, n=1440):
        """(n, 3) points on the opening's rim, in the skin frame."""
        th = np.linspace(0, 2 * math.pi, n, endpoint=False)
        g, k = self.g, self.kind
        if k in ("hemisphere", "cone", "lobed"):
            r = self.rim_radius(th)
            x, y = r * np.cos(th), r * np.sin(th)
        elif k == "paraboloid":
            x, y = g["a"] * np.cos(th), g["b"] * np.sin(th)
        else:
            s = g["seg"] / 2.0
            x = np.where(np.cos(th) >= 0, s, -s) + g["R"] * np.cos(th)
            y = g["R"] * np.sin(th)
        return np.stack([x, y, self.top(x)], axis=-1)


def cavity(pid, block_mm=0.0):
    return Cavity(pid, block_mm)


def twin_geometry_check(pid, spacing_mm=0.05):
    """Integrate a twin's analytic height field on a fine grid and compare with the truth file.

    Returns volume, plan opening area, skin opening area (P9: on the cylinder) and maximum
    depth, each with the truth_step.json value and the relative difference.
    """
    cav = cavity(pid)
    xe, ye = cav.half_extent()
    nx, ny = int(math.ceil(xe / spacing_mm)), int(math.ceil(ye / spacing_mm))
    xs = (np.arange(-nx, nx) + 0.5) * spacing_mm
    ys = (np.arange(-ny, ny) + 0.5) * spacing_mm
    vol = area = skin = 0.0
    dmax = 0.0
    for j0 in range(0, ys.size, 512):                         # in strips, to bound memory
        X, Y = np.meshgrid(xs, ys[j0:j0 + 512])
        d = cav.depth(X, Y)
        ins = d > 0
        vol += float(d.sum()) * spacing_mm ** 2
        area += float(ins.sum()) * spacing_mm ** 2
        stretch = np.sqrt(1.0 + cav.top_slope(X) ** 2)
        skin += float((ins * stretch).sum()) * spacing_mm ** 2
        dmax = max(dmax, float(d.max()))
    t = cav.truth
    out = {"pid": pid, "spacing_mm": spacing_mm,
           "volume_mm3": (vol, t["cavity_volume_mm3"]), "opening_area_mm2": (area, t["opening_area_mm2"]),
           "max_depth_mm": (dmax, t["max_depth_mm"])}
    if "skin_area_mm2" in t:
        out["skin_area_mm2"] = (skin, t["skin_area_mm2"])
    for k, v in list(out.items()):
        if isinstance(v, tuple):
            out[k] = {"ours": v[0], "truth": v[1], "rel_diff": (v[0] / v[1] - 1.0) if v[1] else None}
    return out


# ============================================================================ ray casting

def _twin_pose(scene):
    """Rotation (camera -> skin axes as rows) and the camera centre in the skin frame.

    Same construction as synthetic._surface: skin normal n = (0, sin t, -cos t) in camera
    coordinates, the skin origin at depth ``distance`` on the optical axis, the part's x
    axis rotated by ``rot`` in the skin plane.
    """
    n, ax1, ax2 = _synthetic_axes(scene.tilt_deg, scene.rot_deg)
    Rm = np.stack([ax1, ax2, n])                  # rows: skin x, y, z in camera coordinates
    p0 = np.array([0.0, 0.0, scene.distance_mm])
    O = -Rm @ p0                                  # camera centre in the skin frame
    return Rm, O


def _rays(w, h, fx, fy, cx, cy):
    u = (np.arange(w, dtype=np.float64)[None, :] - cx) / fx
    v = (np.arange(h, dtype=np.float64)[:, None] - cy) / fy
    return np.stack([u + 0 * v, v + 0 * u, np.ones((h, w))], axis=-1)


def _top_hit(cav, O, D):
    """Camera depth t where rays O + t D (skin frame) first meet the skin, and (x, y) there."""
    Dx, Dy, Dz = D[..., 0], D[..., 1], D[..., 2]
    if not cav.cyl:
        t = -O[2] / Dz
    else:
        Rc, zt = cav.cyl, -cav.part_height
        a = Dx * Dx + Dz * Dz
        b = 2.0 * (O[0] * Dx + (O[2] + Rc) * Dz)
        c = O[0] ** 2 + (O[2] + Rc) ** 2 - Rc * Rc
        disc = b * b - 4 * a * c
        with np.errstate(invalid="ignore", divide="ignore"):
            t_cyl = (-b - np.sqrt(np.maximum(disc, 0.0))) / (2 * a)
        z_cyl = O[2] + t_cyl * Dz
        t_tab = (zt - O[2]) / Dz
        t = np.where((disc >= 0) & (z_cyl >= zt), t_cyl, t_tab)
    return t, O[0] + t * Dx, O[1] + t * Dy


def _first_hit(cav, O, D, step_mm=0.2, bisect=40):
    """Camera depth of the first surface hit for rays O + t D (skin frame), by marching and bisection.

    Rays that meet the skin on the block outside the opening stop there. The others
    (into the opening, or past the block's edge) march down from the skin level in
    ``step_mm`` steps of height until they are below the surface (cavity floor, block
    side or table), and the crossing is then bisected to round-off. Returns t, the skin
    crossing (x, y) and whether that crossing is inside the opening.
    """
    shape = D.shape[:-1]
    D = D.reshape(-1, 3)
    t, xq, yq = _top_hit(cav, O, D)
    ins = cav.inside(xq, yq) & cav.in_footprint(xq, yq)
    idx = np.flatnonzero(ins | ~cav.in_footprint(xq, yq))
    if idx.size:
        Di = D[idx]
        dt = step_mm / np.abs(Di[:, 2])
        t0 = t[idx]

        def F(tt, Dd):
            x, y, z = O[0] + tt * Dd[:, 0], O[1] + tt * Dd[:, 1], O[2] + tt * Dd[:, 2]
            return z - cav.surface(x, y)

        lo = t0.copy()
        hi = np.full_like(t0, np.nan)
        todo = np.arange(idx.size)
        n_steps = int(math.ceil((cav.max_depth + cav.part_height + 2.0) / step_mm)) + 2
        for k in range(1, n_steps + 1):
            tk = t0[todo] + k * dt[todo]
            below = F(tk, Di[todo]) <= 0
            done = todo[below]
            hi[done] = tk[below]
            lo[done] = tk[below] - dt[done]
            todo = todo[~below]
            if todo.size == 0:
                break
        if todo.size:
            raise RuntimeError(f"{todo.size} rays never reached the cavity surface")
        for _ in range(bisect):
            mid = 0.5 * (lo + hi)
            below = F(mid, Di) <= 0
            hi = np.where(below, mid, hi)
            lo = np.where(below, lo, mid)
        t[idx] = hi
    return t.reshape(shape), xq.reshape(shape), yq.reshape(shape), ins.reshape(shape)


def visible_volume(scene, pixel_mm=0.05):
    """Volume between the skin and the first visible surface, seen from the scene's camera.

    A fine ray-cast frustum sum over a virtual camera with the scene's pose and pixels
    ``pixel_mm`` wide on the skin. Equals the cavity volume when the camera sees every
    wall; smaller when steep or overhanging walls hide part of the cavity. This is the
    best any single-view formula can do on that scene.
    """
    cav = cavity(scene.name, scene.block_mm)
    Rm, O = _twin_pose(scene)
    rim = cav.rim_points()                              # skin frame
    P = rim @ Rm + np.array([0.0, 0.0, scene.distance_mm])   # back to camera coordinates
    un, vn = P[:, 0] / P[:, 2], P[:, 1] / P[:, 2]
    f = scene.distance_mm / pixel_mm
    pad = 3.0 / f
    u0, u1, v0, v1 = un.min() - pad, un.max() + pad, vn.min() - pad, vn.max() + pad
    w, h = int(math.ceil((u1 - u0) * f)), int(math.ceil((v1 - v0) * f))
    total = 0.0
    for r0 in range(0, h, 256):
        rows = min(256, h - r0)
        rays = _rays(w, rows, f, f, -u0 * f, -v0 * f - r0)
        D = rays @ Rm.T
        t, xq, yq, ins = _first_hit(cav, O, D)
        t_top, _, _ = _top_hit(cav, O, D)
        z1, z0 = t[ins], t_top[ins]
        total += float(((z1 - z0) * (z1 * z1 + z1 * z0 + z0 * z0)).sum())
    return total / (3.0 * f * f)


def render_twin_depth(scene, w=TWIN_DEPTH_W, h=TWIN_DEPTH_H):
    """Noise-free depth (mm) of the twin on a w x h grid with the twin intrinsics rescaled."""
    sx, sy = w / TWIN_RGB_W, h / TWIN_RGB_H
    fx, fy = TWIN_FX * sx, TWIN_FY * sy
    cx, cy = (TWIN_CX + 0.5) * sx - 0.5, (TWIN_CY + 0.5) * sy - 0.5
    cav = cavity(scene.name, scene.block_mm)
    Rm, O = _twin_pose(scene)
    s = max(1, int(scene.depth_supersample))
    rays = _rays(w * s, h * s, fx * s, fy * s, (cx + 0.5) * s - 0.5, (cy + 0.5) * s - 0.5)
    t, xq, yq, ins = _first_hit(cav, O, rays @ Rm.T)
    if s > 1:
        t = t.reshape(h, s, w, s).mean(axis=(1, 3))
        xq = xq.reshape(h, s, w, s).mean(axis=(1, 3))
        yq = yq.reshape(h, s, w, s).mean(axis=(1, 3))
    return t, xq, yq


# ============================================================================ bundle writers

def _apply_frame_options(scene, z_mm, hole, rng, frame):
    """Noise, scale, dropouts and glare for one frame. Returns (depth float32 metres, conf uint8)."""
    d = (z_mm + rng.normal(0.0, scene.noise_mm, z_mm.shape)) if scene.noise_mm > 0 else z_mm.copy()
    d = d * scene.scale_k / 1000.0
    conf = np.full(z_mm.shape, 2, dtype=np.uint8)
    if scene.dropout > 0:
        conf[rng.random(z_mm.shape) < scene.dropout] = 0
    if hole is not None and hole.any():
        d[hole] = np.nan
        conf[hole] = 0
    return d.astype("<f4"), conf


def _write_common(out_dir, i, depth, conf, intr, meta):
    depth.astype("<f4").tofile(os.path.join(out_dir, f"frame_{i}_depth.bin"))
    conf.astype(np.uint8).tofile(os.path.join(out_dir, f"frame_{i}_confidence.bin"))
    with open(os.path.join(out_dir, f"frame_{i}_intrinsics.json"), "w") as f:
        json.dump(intr, f)
    with open(os.path.join(out_dir, f"frame_{i}_metadata.json"), "w") as f:
        json.dump(meta, f)


def _write_synthetic(scene, out_dir):
    L, W, D = scene.length_mm, scene.width_mm, scene.depth_mm
    synthetic.make_bundle(out_dir, L, W, D, scene.distance_mm, scene.tilt_deg, scene.rot_deg,
                          noise_mm=scene.noise_mm, seed=scene.seed)
    # Post-process depth and confidence: our dropout rate, the glare hole and the scale.
    sx, sy = synthetic.DEPTH_W / synthetic.RGB_W, synthetic.DEPTH_H / synthetic.RGB_H
    fx, fy = synthetic.FX * sx, synthetic.FY * sy
    cx, cy = (synthetic.CX + .5) * sx - .5, (synthetic.CY + .5) * sy - .5
    s1, s2 = _synthetic_plane_coords(scene, synthetic.DEPTH_W, synthetic.DEPTH_H, fx, fy, cx, cy)
    hole = None
    if scene.hole_mm > 0:
        ox, oy = scene.hole_offset_mm
        hole = (s1 - ox) ** 2 + (s2 - oy) ** 2 < scene.hole_mm ** 2
    rng = np.random.default_rng(10_000 + scene.seed)
    for i in range(1, 6):
        p = os.path.join(out_dir, f"frame_{i}_depth.bin")
        d = np.fromfile(p, dtype="<f4").reshape(synthetic.DEPTH_H, synthetic.DEPTH_W).astype(np.float64)
        d = d * scene.scale_k
        conf = np.full(d.shape, 2, dtype=np.uint8)
        if scene.dropout > 0:
            conf[rng.random(d.shape) < scene.dropout] = 0
        if hole is not None:
            d[hole] = np.nan
            conf[hole] = 0
        d.astype("<f4").tofile(p)
        conf.tofile(os.path.join(out_dir, f"frame_{i}_confidence.bin"))


def _write_twin(scene, out_dir, sharp_frame=4):
    cav = cavity(scene.name, scene.block_mm)
    rng = np.random.default_rng(scene.seed)
    z, xq, yq = render_twin_depth(scene)
    hole = None
    if scene.hole_mm > 0:
        ox, oy = scene.hole_offset_mm
        hole = (xq - ox) ** 2 + (yq - oy) ** 2 < scene.hole_mm ** 2
    # RGB: skin colour, the opening in the wound colour, the same texture and shading as
    # synthetic.py. A pixel shows the wound when its ray crosses the skin inside the opening;
    # rays that pass the block's edge show the table (the block's side faces, a sliver at
    # these tilts, are drawn in the table colour too).
    Rm, O = _twin_pose(scene)
    rays = _rays(TWIN_RGB_W, TWIN_RGB_H, TWIN_FX, TWIN_FY, TWIN_CX, TWIN_CY)
    D = rays @ Rm.T
    t_top, xr, yr = _top_hit(cav, O, D)
    on_block = cav.in_footprint(xr, yr)
    inside = cav.inside(xr, yr) & on_block
    t_table = (-cav.part_height - O[2]) / D[..., 2]
    zr = np.where(on_block, t_top + cav.depth(xr, yr), t_table)
    tex = rng.normal(0, 6, (TWIN_RGB_H, TWIN_RGB_W, 1))
    colour = np.where(inside[..., None], BED_RGB, np.where(on_block[..., None], SKIN_RGB, TABLE_RGB))
    img = colour + tex
    shade = np.clip(1 - (zr - scene.distance_mm) / 80, 0.75, 1.05)[..., None]
    base = Image.fromarray(np.clip(img * shade, 0, 255).astype(np.uint8))
    intr = {"fx": TWIN_FX, "fy": TWIN_FY, "cx": TWIN_CX, "cy": TWIN_CY, "width": TWIN_RGB_W, "height": TWIN_RGB_H}
    for i in range(1, 6):
        blur = 0 if i == sharp_frame else 2.5 + abs(i - sharp_frame)
        im = base.filter(ImageFilter.GaussianBlur(blur)) if blur else base
        im.save(os.path.join(out_dir, f"frame_{i}_rgb.jpg"), quality=90)
        depth, conf = _apply_frame_options(scene, z, hole, rng, i)
        meta = {"frameIndex": i, "timestamp": 1000.0 + 0.5 * i, "deviceOrientation": "portrait",
                "capturedAt": "2026-11-11T12:00:00Z", "synthetic": True, "twin": scene.name}
        _write_common(out_dir, i, depth, conf, intr, meta)


def write_bundle(scene, out_dir):
    """Write ``scene`` as a 25-file capture bundle plus ground_truth.json; returns the truth dict."""
    os.makedirs(out_dir, exist_ok=True)
    if scene.family == "synthetic":
        _write_synthetic(scene, out_dir)
        expected = {}
        if scene.depth_mm > 0:
            expected = synthetic.ground_truth(scene.length_mm, scene.width_mm, scene.depth_mm)
    elif scene.family == "twin":
        _write_twin(scene, out_dir)
        expected = {}
    else:
        raise ValueError(scene.family)
    truth = {"scene": dataclasses.asdict(scene), "volume_mm3": scene.truth_mm3(), "volume_source": scene.truth_source(),
             "expected": expected}
    with open(os.path.join(out_dir, "ground_truth.json"), "w") as f:
        json.dump(truth, f, indent=2)
    return truth


# ============================================================================ pipeline

def offline_aws():
    """Let woundlib import without boto3 (it imports boto3/botocore at module level).

    The local run never calls AWS: tests/local_run.py swaps S3 for a directory and the
    segmentation endpoint for a colour threshold, and the bench skips narration. When
    boto3 is installed this does nothing; otherwise it registers inert stand-ins that
    raise if anything calls them.
    """
    try:
        import boto3  # noqa: F401
        import botocore.config  # noqa: F401
        return False
    except ImportError:
        pass

    def _no_aws(*a, **k):
        raise RuntimeError("boto3 is not installed and volume_lab never calls AWS")

    boto3 = types.ModuleType("boto3")
    boto3.client = boto3.resource = _no_aws
    botocore = types.ModuleType("botocore")
    config = types.ModuleType("botocore.config")

    class Config:
        def __init__(self, *a, **k):
            pass

    config.Config = Config
    botocore.config = config
    sys.modules.setdefault("boto3", boto3)
    sys.modules.setdefault("botocore", botocore)
    sys.modules.setdefault("botocore.config", config)
    return True


def fake_sam(jpeg_bytes, point_xy, negative_points=()):
    """Segmentation stand-in for the bench: tests/local_run.py's colour threshold, plus the part's top.

    Returns local_run.fake_sam's two masks (the red wound colour and its 3-px dilation)
    and, when a printed block is in view (a bright region that does not reach the image
    border), the block's top face, as the segmentation model offers the whole object.
    That lets steps.segment find its "container" and take the wound-locator path it
    takes on real scans of the phantom plates. Accepts and ignores negative points (the
    locator's second pass passes them). Synthetic.py scenes have no block, so for them
    this returns exactly what local_run.fake_sam returns.
    """
    from woundlib import imaging
    img = np.asarray(imaging.load_rgb(jpeg_bytes)).astype(int)
    red = (img[..., 0] - img[..., 1] > 60) & (img[..., 0] < 200)
    out = [(red, 0.95), (imaging.dilate(red, 3), 0.80)]
    bright = (img.mean(axis=2) > 100) | red
    lab = imaging.label(imaging.open_close(bright, 2))
    if lab.max() > 0:
        counts = np.bincount(lab.ravel())
        counts[0] = 0
        top = imaging.fill_holes(lab == int(np.argmax(counts)))
        border = np.concatenate([top[0], top[-1], top[:, 0], top[:, -1]])
        if not border.any() and top.sum() > 2 * red.sum():
            out.append((top, 0.70))
    return out


def run_pipeline(bundle_dir, out_dir, scan_id="local-scan"):
    """Run preprocess -> segment -> compute -> generate_diagrams on a bundle (no narration).

    Uses tests/local_run.py: S3 is a directory (``out_dir``) and SAM a fake (``fake_sam``
    above, which extends local_run.fake_sam). Returns measurements.json; raises woundlib's
    PipelineError on a handled failure.
    """
    offline_aws()
    import local_run  # tests/local_run.py
    original = local_run.fake_sam
    local_run.fake_sam = fake_sam            # local_run.run installs local_run.fake_sam as SAM
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return local_run.run(bundle_dir, out_dir, sam="fake", narrate="skip", scan_id=scan_id)
    finally:
        local_run.fake_sam = original


def _source_hash(paths):
    h = hashlib.sha1()
    for p in paths:
        try:
            with open(p, "rb") as f:
                h.update(f.read())
        except OSError:
            h.update(p.encode())
    return h.hexdigest()[:12]


def pipeline_hash():
    """Hash of the woundlib sources and local_run.py, so cached runs refresh when they change."""
    files = sorted(glob.glob(os.path.join(SHARED_DIR, "woundlib", "*.py")))
    return _source_hash(files + [os.path.join(TESTS_DIR, "local_run.py")])


def build_and_run(scene, cache_dir, force=False):
    """Render ``scene`` and run the pipeline on it, reusing a cached run when nothing changed.

    Returns a dict: label, status (COMPLETE / FAILED / ERROR), error, out_dir, bundle_dir,
    truth_mm3, seconds. Safe to call from worker processes.
    """
    t0 = time.time()
    key = scene.key() + "-" + pipeline_hash()
    safe = scene.label.replace(" ", "_").replace("=", "").replace("/", "_")
    root = os.path.join(cache_dir, f"{safe}-{key}")
    bundle, out = os.path.join(root, "bundle"), os.path.join(root, "out")
    status_path = os.path.join(root, "status.json")
    if not force and os.path.exists(status_path):
        with open(status_path) as f:
            st = json.load(f)
        st["cached"] = True
        return st
    if os.path.exists(root):
        shutil.rmtree(root)
    os.makedirs(root)
    st = {"label": scene.label, "scene": dataclasses.asdict(scene), "bundle_dir": bundle, "out_dir": out,
          "truth_mm3": scene.truth_mm3(), "truth_source": scene.truth_source(), "error": None}
    try:
        write_bundle(scene, bundle)
        run_pipeline(bundle, out)
        st["status"] = "COMPLETE"
    except Exception as e:  # PipelineError is a handled pipeline failure; keep both for the scoreboard
        st["status"] = "FAILED" if type(e).__name__ == "PipelineError" else "ERROR"
        st["error"] = f"{type(e).__name__}: {e}"[:300]
    st["seconds"] = round(time.time() - t0, 2)
    with open(status_path, "w") as f:
        json.dump(st, f, indent=2)
    st["cached"] = False
    return st
