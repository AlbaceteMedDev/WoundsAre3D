r"""Reference wound-volume formulas, a registry for your own, and Monte Carlo uncertainty.

Every formula is a plain function ``f(scan) -> volume in mm^3`` that takes a
``volume_lab.Scan``. Volumes are signed: material raised above the lid counts as
negative, and nothing is clipped at zero.

Built-in formulas (``REGISTRY``):

=====================  ===================================================================
``column_sum``         :math:`V=\sum_i r_i A_i`, recess times footprint on the plane
``frustum``            exact volume inside each pixel's viewing pyramid, plane to surface
``frustum_valid_only`` the same, ignoring wound pixels whose depth was in-painted
``curved_lid``         frustum against a robust quadratic lid fitted to the ring
``kundin``             :math:`0.327\,L\,W\,D` from the reported length, width and depth
``half_ellipsoid``     :math:`(\pi/6)\,L\,W\,D` from the same numbers
=====================  ===================================================================

Add your own without editing this file::

    # my_formulas.py
    def my_volume(scan):
        "One-line description shown by the bench."
        ...
        return volume_mm3

    python -m volume_lab.bench --formula my_formulas:my_volume

or, in Python, decorate it with ``@volume_lab.register``.
"""

from __future__ import annotations

import importlib
import importlib.util
import math
import os
import sys
import time

import numpy as np

from woundlib import geometry, imaging

REGISTRY = {}
PLANE_INLIER_MM = 1.5        # geometry.fit_plane's RANSAC inlier threshold


# ============================================================================ registry

def register(func=None, *, name=None):
    """Register a formula ``f(scan) -> mm^3``. Use as ``@register`` or ``@register(name="x")``."""
    def deco(f):
        REGISTRY[name or f.__name__] = f
        return f
    return deco(func) if func is not None else deco


def load_formula(spec):
    """Import a formula from ``"module:function"`` or ``"path/to/file.py:function"``.

    The module is imported with the current directory on sys.path, so a file next to
    where you run the bench works as ``my_formulas:my_volume``.
    """
    if ":" not in spec:
        raise ValueError(f"formula spec {spec!r} must look like module:function or file.py:function")
    mod_name, func_name = spec.rsplit(":", 1)
    if mod_name.endswith(".py") or os.sep in mod_name or "/" in mod_name:
        path = os.path.abspath(mod_name)
        name = "volume_lab_user_" + os.path.splitext(os.path.basename(path))[0]
        sp = importlib.util.spec_from_file_location(name, path)
        if sp is None or sp.loader is None:
            raise ImportError(f"cannot import {path}")
        mod = importlib.util.module_from_spec(sp)
        sys.modules[name] = mod
        sp.loader.exec_module(mod)
    else:
        if os.getcwd() not in sys.path:
            sys.path.insert(0, os.getcwd())
        mod = importlib.import_module(mod_name)
    func = getattr(mod, func_name, None)
    if not callable(func):
        raise AttributeError(f"{mod_name} has no callable {func_name!r}")
    return func


def get_formula(spec):
    """``(name, function)`` for a registered name, a callable, or a ``module:function`` spec."""
    if callable(spec):
        return getattr(spec, "__name__", "formula"), spec
    if spec in REGISTRY:
        return spec, REGISTRY[spec]
    if ":" in spec:
        f = load_formula(spec)
        return spec.rsplit(":", 1)[1], f
    raise KeyError(f"unknown formula {spec!r}; registered: {sorted(REGISTRY)}")


def describe(func):
    """First line of a formula's docstring."""
    doc = (getattr(func, "__doc__", None) or "").strip()
    return doc.splitlines()[0] if doc else ""


def _pixels(scan, pixels):
    if pixels == "all":
        return scan.wound
    if pixels == "valid":
        return scan.wound & scan.valid
    raise ValueError("pixels must be 'all' (every wound pixel, in-painted depth included) or 'valid'")


def _frustum_sum(z0, z1, fx, fy):
    """sum (z1^3 - z0^3) / (3 fx fy), factored to avoid cancellation."""
    z0 = np.asarray(z0, dtype=np.float64)
    z1 = np.asarray(z1, dtype=np.float64)
    return float(((z1 - z0) * (z1 * z1 + z1 * z0 + z0 * z0)).sum() / (3.0 * fx * fy))


# ============================================================================ plane formulas

@register
def column_sum(scan, pixels="all"):
    r"""Recess times plane footprint, summed over wound pixels: V = sum_i r_i A_i.

    .. math:: V = \sum_{i \in \text{wound}} r_i\,A_i

    ``r_i`` is the pixel's recess below the fitted plane (mm, signed, no clipping) and
    ``A_i`` the area of its footprint on the plane (mm^2, geometry.pixel_areas_on_plane).
    It treats each pixel as a prism standing on the plane. Because the viewing rays
    diverge, the true pyramid widens with depth, so this underestimates by about
    ``r / |d|`` per pixel, ``|d|`` being the camera's distance from the plane (2 % for a
    pixel recessed 4 mm at 200 mm; 1.3 % for the 4 mm-deep round preset, whose
    recess-weighted mean recess is 2/3 of its depth). Exact for an orthographic camera;
    the frustum formula removes the bias.

    ``pixels="all"`` uses every wound pixel, including depth the pipeline in-painted;
    ``pixels="valid"`` drops in-painted pixels (and their volume).
    """
    m = _pixels(scan, pixels)
    return float((scan.recess_mm[m] * scan.area_on_plane_mm2[m]).sum())


@register
def frustum(scan, pixels="all"):
    r"""Exact volume between the plane and the measured surface inside each pixel's pyramid.

    .. math:: V = \sum_{i \in \text{wound}} \frac{z_{1,i}^3 - z_{0,i}^3}{3 f_x f_y}

    ``z0`` is the camera depth where the pixel's ray meets the plane, ``z1`` the measured
    depth (mm); ``fx, fy`` are the analysis-grid focal lengths (pixels). A pixel's
    pyramid has cross-section ``z^2 / (fx fy)`` at depth ``z``, so the integral between
    ``z0`` and ``z1`` is exact for one depth per pixel. Assumes the camera sees the
    whole floor (no undermining, no occluded walls) and that depth is correct.
    """
    m = _pixels(scan, pixels)
    return _frustum_sum(scan.z_plane_mm[m], scan.points_mm[..., 2][m], scan.fx, scan.fy)


@register
def frustum_valid_only(scan):
    """Frustum over valid (measured) wound pixels only; in-painted pixels contribute nothing.

    Shows what is lost when invalid depth (glare, dropouts) is discarded instead of
    filled: the bench's --sweep holes compares it with ``frustum``.
    """
    return frustum(scan, pixels="valid")


# ============================================================================ curved lid

def _exponents(degree):
    return [(i, t - i) for t in range(degree + 1) for i in range(t, -1, -1)]


class Lid:
    r"""A smooth skin lid ``height = L(u, v) + offset`` above the scan's plane.

    ``u, v`` are in-plane coordinates (mm) along ``e1, e2`` from ``origin``; ``height`` is
    the signed distance from the plane ``n . x = d`` (mm, towards the camera). ``L`` is
    a polynomial of total degree ``degree`` in ``u / scale, v / scale``.
    """

    def __init__(self, coef, degree, origin, e1, e2, n, d, scale, offset_mm=0.0, rmse_mm=float("nan"),
                 n_points=0, inlier_fraction=1.0):
        self.coef = np.asarray(coef, dtype=np.float64)
        self.degree = int(degree)
        self.exps = _exponents(self.degree)
        self.origin, self.e1, self.e2, self.n = (np.asarray(a, dtype=np.float64) for a in (origin, e1, e2, n))
        self.d = float(d)
        self.scale = float(scale)
        self.offset_mm = float(offset_mm)
        self.rmse_mm = float(rmse_mm)
        self.n_points = int(n_points)
        self.inlier_fraction = float(inlier_fraction)

    def design(self, u, v):
        us, vs = np.asarray(u) / self.scale, np.asarray(v) / self.scale
        return np.stack([us ** i * vs ** j for i, j in self.exps], axis=-1)

    def height(self, u, v):
        """Lid height (mm) above the plane at in-plane coordinates (u, v)."""
        return self.design(u, v) @ self.coef + self.offset_mm

    def grad(self, u, v):
        """(dL/du, dL/dv), dimensionless slopes."""
        us, vs = np.asarray(u) / self.scale, np.asarray(v) / self.scale
        gu = np.zeros_like(us, dtype=np.float64)
        gv = np.zeros_like(us, dtype=np.float64)
        for c, (i, j) in zip(self.coef, self.exps):
            if i:
                gu = gu + c * i * us ** (i - 1) * vs ** j
            if j:
                gv = gv + c * j * us ** i * vs ** (j - 1)
        return gu / self.scale, gv / self.scale

    def ray_depth(self, rays, iters=30, tol_mm=1e-7):
        """Camera depth z (mm) where rays ``z * r`` (r with r_z = 1, shape (N, 3)) meet the lid.

        Newton's method from the plane intersection; converges in a few steps for the
        gentle slopes of skin.
        """
        r = np.asarray(rays, dtype=np.float64).reshape(-1, 3)
        if r.shape[0] == 0:
            return np.zeros(0)
        an, a1, a2 = r @ self.n, r @ self.e1, r @ self.e2
        c1, c2 = self.origin @ self.e1, self.origin @ self.e2
        z = self.d / an
        for _ in range(iters):
            u, v = z * a1 - c1, z * a2 - c2
            g = z * an - self.d - self.height(u, v)
            gu, gv = self.grad(u, v)
            dg = an - (gu * a1 + gv * a2)
            step = g / dg
            z = z - step
            if np.nanmax(np.abs(step)) < tol_mm:
                break
        return z


def lid_ring(scan, ring_mm=None, rim_gap_mm=0.0):
    """Ring mask used to fit a lid: the pipeline's 20 mm ring, or a recomputed one.

    ``ring_mm`` recomputes the ring with geometry.peri_wound_ring (3D distance from the
    wound boundary, as steps.segment does); ``rim_gap_mm`` leaves out the band closest to
    the wound edge, where a slightly small mask puts wound wall into the ring.
    """
    ring = scan.ring
    if ring_mm is not None:
        ring = geometry.peri_wound_ring(scan.points_mm, np.ones_like(scan.valid), scan.wound, ring_mm=ring_mm)
    if rim_gap_mm and rim_gap_mm > 0:
        inner = geometry.peri_wound_ring(scan.points_mm, np.ones_like(scan.valid), scan.wound, ring_mm=rim_gap_mm)
        ring = ring & ~inner
    return ring


def fit_lid(scan, degree=2, ring_mm=None, rim_gap_mm=0.0, robust=True, iters=12, c=4.685, min_scale_mm=0.01,
            tol_mm=1e-5, stride=2):
    """Fit a Lid to the ring's valid points by iteratively reweighted least squares.

    Tukey's biweight (constant ``c``) on residuals scaled by 1.4826 x MAD, so skin folds,
    hair or a stray patch of the wound edge do not drag the lid; iterations stop when no
    coefficient moves by more than ``tol_mm``. Uses every ``stride``-th ring pixel in each
    direction: the analysis grid is the LiDAR grid upsampled about 4x, so ``stride=2``
    keeps several samples per LiDAR pixel (it moved bench volumes by under 0.05 %) and fits
    four times faster. Honours ``scan.ring_weight`` (bootstrap multiplicities) when set.
    """
    ring = lid_ring(scan, ring_mm, rim_gap_mm) & scan.valid
    if stride > 1:                              # every stride-th pixel of the full grid (crop-independent)
        ys = (np.arange(scan.h) + scan.crop_origin[1]) % stride == 0
        xs = (np.arange(scan.w) + scan.crop_origin[0]) % stride == 0
        ring = ring & ys[:, None] & xs[None, :]
    P = scan.points_mm[ring].astype(np.float64)
    w0 = np.ones(P.shape[0]) if scan.ring_weight is None else scan.ring_weight[ring]
    keep = w0 > 0
    P, w0 = P[keep], w0[keep]
    nterms = len(_exponents(degree))
    if P.shape[0] < 3 * nterms:
        raise ValueError(f"only {P.shape[0]} ring points to fit a degree-{degree} lid")
    origin = scan.centroid_mm if scan.centroid_mm is not None else scan._plane_origin()
    u, v = (P - origin) @ scan.e1, (P - origin) @ scan.e2
    hgt = P @ scan.plane_n - scan.plane_d
    scale = float(np.sqrt(np.mean(u * u + v * v))) or 1.0
    lid = Lid(np.zeros(nterms), degree, origin, scan.e1, scan.e2, scan.plane_n, scan.plane_d, scale)
    A = lid.design(u, v)
    wt = w0.copy()
    coef = np.zeros(nterms)
    for it in range(iters if robust else 1):
        Aw = A * wt[:, None]
        try:                                   # weighted normal equations (coordinates are scaled to ~1)
            new = np.linalg.solve(A.T @ Aw, Aw.T @ hgt)
        except np.linalg.LinAlgError:
            sw = np.sqrt(wt)
            new = np.linalg.lstsq(A * sw[:, None], hgt * sw, rcond=None)[0]
        done = it > 0 and float(np.max(np.abs(new - coef))) < tol_mm
        coef = new
        if not robust:
            break
        r = hgt - A @ coef
        s = max(1.4826 * float(np.median(np.abs(r[wt > 0]))), min_scale_mm)
        t = r / (c * s)
        wt = w0 * np.where(np.abs(t) < 1, (1 - t * t) ** 2, 0.0)
        if done:
            break
    r = hgt - A @ coef
    inl = wt > 0
    rmse = float(np.sqrt(np.average(r[inl] ** 2, weights=w0[inl]))) if inl.any() else float("nan")
    return Lid(coef, degree, origin, scan.e1, scan.e2, scan.plane_n, scan.plane_d, scale,
               offset_mm=scan.lid_offset_mm, rmse_mm=rmse, n_points=int(P.shape[0]),
               inlier_fraction=float(inl.mean()) if P.shape[0] else 0.0)


@register
def curved_lid(scan, degree=2, pixels="all", ring_mm=None, rim_gap_mm=0.0, stride=2):
    r"""Frustum volume under a smooth lid fitted robustly to the ring, not a plane.

    The lid is a degree-2 polynomial height over the plane's own coordinates,
    :math:`L(u,v)=c_0+c_1u+c_2v+c_3u^2+c_4uv+c_5v^2`, fitted to the ring's valid points
    with Tukey-biweight IRLS. Each wound pixel's ray is intersected with the lid
    (Newton's method) at depth ``z_lid``; then

    .. math:: V = \sum_i \frac{z_{1,i}^3 - z_{\mathrm{lid},i}^3}{3 f_x f_y}.

    On flat skin it equals ``frustum``; on a limb or a heel it follows the curvature the
    plane cuts through. It assumes the skin under the wound continues smoothly from the
    ring (a quadratic cannot follow a ridge or a fold).
    """
    lid = fit_lid(scan, degree=degree, ring_mm=ring_mm, rim_gap_mm=rim_gap_mm, stride=stride)
    m = _pixels(scan, pixels)
    z_lid = lid.ray_depth(scan.ray_dirs(m))
    bad = ~np.isfinite(z_lid)
    if bad.any():                                   # never expected; fall back to the plane
        z_lid[bad] = scan.z_plane_mm[m][bad]
    return _frustum_sum(z_lid, scan.points_mm[..., 2][m], scan.fx, scan.fy)


# ============================================================================ clinical baselines

@register
def kundin(scan):
    """Kundin gauge formula V = 0.327 x L x W x D from the pipeline's length, width and depth.

    ``L``, ``W`` are the reported length and width (mm) and ``D`` the reported depth
    (99th-percentile recess, rounded to 0.1 mm as the pipeline does). It assumes a
    regular bowl; what LiDAR integration buys is measured against it.
    """
    return 0.327 * scan.length_mm * scan.width_mm * scan.depth_mm


@register
def half_ellipsoid(scan):
    """Half-ellipsoid V = (pi/6) x L x W x D from the pipeline's length, width and depth.

    The volume of half an ellipsoid with axes L, W and 2D (pi/6 = 0.5236). Same inputs
    as ``kundin``; larger by a factor 1.60.
    """
    return math.pi / 6.0 * scan.length_mm * scan.width_mm * scan.depth_mm


# ============================================================================ uncertainty

def _block_ids(scan, sel, block_lidar_px=1):
    """Id of the block of ``block_lidar_px`` x ``block_lidar_px`` LiDAR pixels each selected pixel lies in."""
    ys, xs = np.nonzero(sel)
    b = max(1.0, scan.lidar_block_px) * block_lidar_px
    gx = ((xs + scan.crop_origin[0]) // b).astype(np.int64)
    gy = ((ys + scan.crop_origin[1]) // b).astype(np.int64)
    _, inv = np.unique(gy * 100000 + gx, return_inverse=True)
    return inv.reshape(-1)


def _bilinear_rows_cols(n_out_full, n_in, start, stop):
    """Indices and weights of imaging.resample_bilinear restricted to output range [start, stop)."""
    s = (np.arange(start, stop) + 0.5) * n_in / n_out_full - 0.5
    s = np.clip(s, 0, n_in - 1)
    i0 = np.floor(s).astype(int)
    i1 = np.minimum(i0 + 1, n_in - 1)
    return i0, i1, s - i0


def lidar_noise_field(scan, sigma_mm, rng, median=True):
    """Depth noise (mm) on the analysis grid, as steps.preprocess turns raw LiDAR noise into it.

    White noise is drawn on the LiDAR grid (one value per LiDAR sample, standard deviation
    ``sigma_mm``), passed through the pipeline's 3x3 median (imaging.median3) and bilinearly
    resampled the way steps.preprocess resamples depth. The median correlates neighbouring
    LiDAR pixels over a 3x3 window; at the same ``sigma_mm``, ``median=False`` gives about
    10 % less volume spread (P4: 19.1 against 21.3 mm^3 at 0.4 mm). with_uncertainty always
    draws ``median=True`` noise, and its ``noise_mm='auto'`` divides the ring residual by this
    chain's own variance factor (_noise_variance_factor).
    """
    W, H = scan.full_size
    b = max(1.0, scan.lidar_block_px)
    wd, hd = max(2, int(round(W / b))), max(2, int(round(H / b)))
    g = rng.standard_normal((hd, wd)) * sigma_mm
    if median:
        g = imaging.median3(g.astype(np.float32), np.ones((hd, wd), dtype=bool)).astype(np.float64)
    x0, y0 = scan.crop_origin
    xi0, xi1, fx = _bilinear_rows_cols(W, wd, x0, x0 + scan.w)
    yi0, yi1, fy = _bilinear_rows_cols(H, hd, y0, y0 + scan.h)
    fx, fy = fx[None, :], fy[:, None]
    top = g[yi0][:, xi0] * (1 - fx) + g[yi0][:, xi1] * fx
    bot = g[yi1][:, xi0] * (1 - fx) + g[yi1][:, xi1] * fx
    return top * (1 - fy) + bot * fy


def _noise_variance_factor(scan, rng, reps=4):
    """Variance on the analysis grid of unit raw LiDAR noise after the 3x3 median and upsampling."""
    return float(np.mean([lidar_noise_field(scan, 1.0, rng).var() for _ in range(reps)]))


def _weighted_plane(P, w):
    c = (P * w[:, None]).sum(0) / w.sum()
    Q = (P - c) * np.sqrt(w)[:, None]
    _, _, vt = np.linalg.svd(Q, full_matrices=False)
    n = vt[-1]
    d = float(n @ c)
    if n[2] > 0:
        n, d = -n, -d
    return n, d


def with_uncertainty(formula, scan, n=200, sigma_k=0.01, lid=True, noise_mm="auto", seed=0,
                     breakdown=False, crop_pad_px=40, block_lidar_px=6):
    """Monte Carlo propagation of the main error sources into a formula's volume.

    Each of ``n`` samples perturbs the scan and re-evaluates ``formula``:

    * **LiDAR scale** ``k ~ N(1, sigma_k)``: every depth and the plane are multiplied by
      ``k`` (volume ~ k^3). ``sigma_k=0.01`` is a placeholder: measure your device's
      scale error on the phantom plates (tests/fiducial_scale_check.py) and pass it here.
    * **Lid**: the plane is refitted (least squares on the RANSAC inlier band, as
      geometry.fit_plane refines) to a block bootstrap of the ring's valid points: every
      block of ``block_lidar_px`` x ``block_lidar_px`` LiDAR pixels gets a Poisson(1)
      weight, because the 3x3 median and the bilinear upsampling correlate the depth over
      several LiDAR pixels (one-pixel blocks halve the spread). The weights cover every
      valid pixel, and ``scan.ring_weight`` carries them, so lid-fitting formulas
      (curved_lid, or yours via ``fit_lid``) refit to the same resample whatever ring
      they use.
    * **Depth noise** on the wound only: raw LiDAR noise through the pipeline's own 3x3
      median and bilinear upsampling (``lidar_noise_field``). ``noise_mm="auto"`` sets the
      raw per-sample standard deviation from the ring's residual about a robust quadratic
      lid, divided by the standard deviation that this chain leaves of unit noise. Pass a
      number (mm, raw per sample) to override, or 0 to switch off.

    The scan is first cropped to the wound and the pipeline's 20 mm ring plus ``crop_pad_px``
    analysis pixels (40 px is about 11 mm at 200 mm), so ``crop_pad_px`` must cover any
    wider ring a formula fits. A formula that fits its own lid without reading
    ``scan.ring_weight`` sees no lid resampling beyond the refitted plane.

    The interval covers these random sources only, not a formula's systematic error (a
    plane lid on curved skin, the pipeline's 3x3 median on a curved floor, a small mask):
    report the formula's bench bias with it (LIDAR_VOLUME_GUIDE.md, section 6.9).

    Nothing is clipped at zero (the engine's geometry/uncertainty.py clips samples, which
    biases the mean upwards). Returns a dict with the nominal value, mean, sd, median and
    the 2.5-97.5 % interval in mm^3; with ``breakdown=True`` also the sd from each source
    alone (scale from the k samples, lid and noise from extra Monte Carlo runs).
    """
    t0 = time.time()
    name, f = get_formula(formula)
    base = scan.cropped(crop_pad_px)
    nominal = float(f(base))
    rng = np.random.default_rng(seed)

    ring = base.ring & base.valid
    if base.ring_weight is not None:
        ring &= base.ring_weight > 0
    P = base.points_mm[ring].astype(np.float64)
    hgt = P @ base.plane_n - base.plane_d_fit           # height above the fitted plane (no lid offset)
    inl = np.abs(hgt) < PLANE_INLIER_MM
    if inl.sum() < 10:
        inl = np.ones_like(inl)
    support = base.valid                                 # bootstrap weights on every valid pixel, so a
    blocks_all = _block_ids(base, support, block_lidar_px)   # formula's own (wider) ring is resampled too
    n_blocks = int(blocks_all.max()) + 1 if blocks_all.size else 0
    blocks = np.full(base.depth_m.shape, -1, dtype=np.int64)
    blocks[support] = blocks_all
    blocks = blocks[ring]

    if noise_mm == "auto":
        try:
            lid_fit = fit_lid(base, degree=2)            # its height() includes the lid offset, like hgt
            u, v = base.plane_coords(P)
            res = hgt - lid_fit.height(u, v)
            sig_res = 1.4826 * float(np.median(np.abs(res - np.median(res))))
        except ValueError:
            sig_res = 1.4826 * float(np.median(np.abs(hgt[inl] - np.median(hgt[inl]))))
        sigma_noise = sig_res / math.sqrt(max(1e-6, _noise_variance_factor(base, np.random.default_rng(seed + 1))))
    else:
        sigma_noise = float(noise_mm or 0.0)
    wound = base.wound

    def sample(use_k, use_lid, use_noise):
        k = 1.0 + sigma_k * rng.standard_normal() if use_k else 1.0
        nn, dd, rw = base.plane_n, base.plane_d_fit, base.ring_weight
        if use_lid and n_blocks > 1:
            counts = rng.poisson(1.0, n_blocks).astype(np.float64)
            wpx = counts[blocks]
            sel = inl & (wpx > 0)
            if sel.sum() >= 3:
                nn, dd = _weighted_plane(P[sel], wpx[sel])     # a refit plane; the lid offset is added back below
            rw = np.zeros(base.depth_m.shape)
            rw[support] = counts[blocks_all]
        depth = base.depth_m
        if use_noise and sigma_noise > 0:
            eps = lidar_noise_field(base, sigma_noise, rng)
            depth = np.where(wound, depth + eps / 1000.0, depth).astype(np.float32)
        e1, e2 = geometry.plane_basis(nn, base.e1)
        s = base.replace(depth_m=(depth * np.float32(k)).astype(np.float32), plane_n=nn, plane_d=dd * k,
                         e1=e1, e2=e2, ring_weight=rw, lid_offset_mm=base.lid_offset_mm * k,
                         centroid_mm=None if base.centroid_mm is None else base.centroid_mm * k,
                         length_mm=base.length_mm * k, width_mm=base.width_mm * k)
        return float(f(s)), k

    out = np.empty(n)
    ks = np.empty(n)
    for i in range(n):
        out[i], ks[i] = sample(True, lid, True)
    res = {
        "formula": name, "nominal_mm3": nominal, "mean_mm3": float(out.mean()), "sd_mm3": float(out.std(ddof=1)),
        "median_mm3": float(np.median(out)),
        "ci95_mm3": [float(np.percentile(out, 2.5)), float(np.percentile(out, 97.5))], "n": int(n),
        "settings": {"sigma_k": sigma_k, "lid_bootstrap": bool(lid), "noise_mm_lidar_px": round(sigma_noise, 4),
                     "ring_points": int(P.shape[0]), "bootstrap_blocks": n_blocks, "block_lidar_px": block_lidar_px,
                     "seed": seed},
    }
    if breakdown:
        bd = {"scale": float(nominal * np.std(ks ** 3, ddof=1))}
        if lid:
            bd["lid"] = float(np.std([sample(False, True, False)[0] for _ in range(n)], ddof=1))
        if sigma_noise > 0:
            bd["noise"] = float(np.std([sample(False, False, True)[0] for _ in range(n)], ddof=1))
        res["breakdown_sd_mm3"] = bd
    res["seconds"] = round(time.time() - t0, 2)
    return res
