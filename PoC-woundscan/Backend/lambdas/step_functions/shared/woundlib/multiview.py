"""Multi-view depth refinement for a capture sweep (LiDAR-guided plane-sweep stereo).

Why: ARKit LiDAR depth is interpolated from a sparse dot pattern and smooths narrow
or shallow cavities (phantoms read 20-87 % too shallow). When the phone moves
across the wound, the RGB frames see it from several positions; the parallax
between them measures the true surface at RGB resolution. ARKit gives every
frame's camera pose (metric, from visual-inertial tracking), so the stereo depth
is metric with no extra scale step.

Method (reference = the frame the rest of the pipeline uses):
  1. For each pixel of a region around the wound, test depths  z = z_lidar + offset
     (offset from OFFSETS_MM) along the pixel's ray.
  2. Project each hypothesis into every selected source frame and score the match
     with normalised cross-correlation (NCC) over a small window. NCC ignores
     exposure/brightness differences between frames.
  3. Per hypothesis keep the mean cost of the best half of the views (robust to
     occlusion and specular glints), smooth it over a small neighbourhood, and take
     the best hypothesis with sub-step parabolic refinement.
  4. Keep only confident pixels (textured, clear unique minimum, not at the search
     limit). The correction (stereo - LiDAR) is diffused into the remaining pixels,
     so the result falls back to LiDAR smoothly where stereo has no information.

Conventions: ARKit cameraTransform is world-from-camera, column-major, camera axes
x right / y up / z backwards. The pipeline uses OpenCV camera axes (x right, y down,
z forward) in millimetres.
"""

import math
import os
import warnings

import numpy as np

from . import imaging

AR_TO_CV = np.diag([1.0, -1.0, -1.0, 1.0])

OFFSET_MIN_MM, OFFSET_MAX_MM = -8.0, 25.0         # LiDAR reads cavities too shallow: search deeper
OFFSET_STEP_MM = 1.0                               # 1 mm ~ 0.5 px at 25 cm; parabolic sub-step refinement
OFFSETS_MM = np.arange(OFFSET_MIN_MM, OFFSET_MAX_MM + 1e-6, OFFSET_STEP_MM)
NCC_RADIUS = 3                                     # 7x7 window
AGG_RADIUS = 2                                     # 5x5 cost smoothing
MAX_VIEWS = 8
MIN_BASELINE_MM = 8.0
MAX_BASELINE_MM = 150.0
MIN_VIEWS = 2
MIN_TEXTURE_STD = 2.0                              # grey levels (0-255)
MAX_COST = 0.6                                     # 1 - NCC
MAX_PEAK_RATIO = 0.92                              # best / best-outside-the-peak
UNIQUE_EXCLUSION_PX = 2.0                          # "outside the peak" = image moves > this
COARSE_OFFSETS_MM = np.arange(-40.0, 40.0 + 1e-6, 2.0)  # global-offset pass (half resolution)
CALIB_FINE_OFFSETS_MM = np.arange(-6.0, 6.0 + 1e-6, 1.0)  # second calibration pass
SPIKE_RADIUS = 5                                   # 11x11 neighbourhood
SPIKE_MAX_MM = 2.0                                 # max deviation from the local median
WOUND_ZONE_PX = 3                                  # stereo detail allowed this far outside the mask
MIN_SURROUND_PIXELS = 150                          # for the offset-plane fit
CORRECTION_MODE = "diffuse"                        # "plane" | "diffuse"
CALIBRATE_VIEWS = True                             # per-view translation scale from LiDAR surround
MIN_CALIB_PIXELS = 100
MAX_SCALE_ERROR = 1.25                             # reject views needing > 25 % rescaling
MIN_WOUND_CONFIDENT = 0.35                         # else keep LiDAR only


# ----------------------------------------------------------------------------- poses

def pose_cv(transform16):
    """ARKit cameraTransform (16 floats, column-major) -> 4x4 world-from-camera in OpenCV
    camera axes, translation in millimetres."""
    T = np.asarray(transform16, dtype=np.float64).reshape(4, 4).T
    T = T @ AR_TO_CV
    T = T.copy()
    T[:3, 3] *= 1000.0
    return T


def relative(T_ref, T_src):
    """4x4 mapping reference-camera points to source-camera points."""
    return np.linalg.inv(T_src) @ T_ref


def select_views(T_ref, poses, max_views=None):
    """Pick source frames with a useful baseline, spread over the sweep.

    poses: {frame: 4x4}. Returns a list of (frame, baseline_mm), widest spread first.
    """
    max_views = max_views or MAX_VIEWS
    c_ref = T_ref[:3, 3]
    cands = []
    for i, T in poses.items():
        b = float(np.linalg.norm(T[:3, 3] - c_ref))
        if MIN_BASELINE_MM <= b <= MAX_BASELINE_MM:
            cands.append((i, b, T[:3, 3] - c_ref))
    if not cands:
        return []
    # Greedy farthest-point selection on camera offsets: covers both directions of the
    # sweep and several baselines instead of only the extremes.
    chosen = [max(cands, key=lambda c: c[1])]
    while len(chosen) < min(max_views, len(cands)):
        rest = [c for c in cands if c[0] not in {k[0] for k in chosen}]
        nxt = max(rest, key=lambda c: min(np.linalg.norm(c[2] - k[2]) for k in chosen + [(None, 0, np.zeros(3))]))
        chosen.append(nxt)
    return [(i, b) for i, b, _ in chosen]


# ----------------------------------------------------------------------------- image ops

def box_mean(a, r):
    """Mean over a (2r+1)^2 window with edge replication."""
    if r <= 0:
        return a
    # Separable running sums (float64 accumulators keep the small-window variance exact).
    k = 2 * r + 1
    p = np.pad(a, ((r + 1, r), (0, 0)), mode="edge").astype(np.float64)
    c = p.cumsum(0)
    v = c[k:] - c[:-k]
    p = np.pad(v, ((0, 0), (r + 1, r)), mode="edge")
    c = p.cumsum(1)
    s = c[:, k:] - c[:, :-k]
    return (s / (k * k)).astype(np.float32)


def bilinear(img, x, y):
    """Sample img (H, W) at float coords; returns (values, inside-mask)."""
    H, W = img.shape
    ok = (x >= 0) & (y >= 0) & (x <= W - 1.001) & (y <= H - 1.001)
    xc = np.clip(x, 0, W - 1.001)
    yc = np.clip(y, 0, H - 1.001)
    x0 = xc.astype(np.int32)
    y0 = yc.astype(np.int32)
    fx = (xc - x0).astype(np.float32)
    fy = (yc - y0).astype(np.float32)
    a = img[y0, x0]
    b = img[y0, x0 + 1]
    c = img[y0 + 1, x0]
    d = img[y0 + 1, x0 + 1]
    v = (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy
    return v, ok


def gray(img_pil, size):
    g = img_pil.convert("L")
    if g.size != size:
        g = g.resize(size, resample=2)
    return np.asarray(g, dtype=np.float32)


# ----------------------------------------------------------------------------- stereo

_POOL = None


def _pool():
    """Thread pool for per-view cost computation (numpy releases the GIL)."""
    global _POOL
    if _POOL is None:
        from concurrent.futures import ThreadPoolExecutor
        n = int(os.environ.get("MULTIVIEW_THREADS", "0")) or min(3, os.cpu_count() or 2)
        _POOL = ThreadPoolExecutor(max_workers=n)
    return _POOL


def plane_sweep(ref, sources, K, prior_mm, box, offsets=OFFSETS_MM, debug=False):
    """LiDAR-guided plane sweep over the crop `box` = (y0, y1, x0, x1).

    ref: (H, W) grey reference image; sources: list of (grey image, 4x4 ref->src);
    K: intrinsics dict for all images (same size); prior_mm: (H, W) LiDAR depth (mm).
    Returns (depth_mm, confident, info) for the crop.
    """
    y0, y1, x0, x1 = box
    h, w = y1 - y0, x1 - x0
    us = np.arange(x0, x1, dtype=np.float32)[None, :]
    vs = np.arange(y0, y1, dtype=np.float32)[:, None]
    rx = np.broadcast_to((us - K["cx"]) / K["fx"], (h, w))
    ry = np.broadcast_to((vs - K["cy"]) / K["fy"], (h, w))
    prior = prior_mm[y0:y1, x0:x1].astype(np.float32)

    R = ref[y0:y1, x0:x1]
    r = NCC_RADIUS
    mR = box_mean(R, r)
    vR = np.maximum(box_mean(R * R, r) - mR * mR, 0)
    sR = np.sqrt(vR)

    n_views = len(sources)
    keep = max(1, int(math.ceil(n_views / 2)))
    cost = np.empty((len(offsets), h, w), dtype=np.float32)
    per_view = np.empty((n_views, h, w), dtype=np.float32)
    def view_cost(j, X, Y, Z):
        src = sources[j]
        S_img, T = src[0], src[1]
        Ks = src[2] if len(src) > 2 else K           # per-frame intrinsics (focus breathing)
        Rm, t = T[:3, :3].astype(np.float32), T[:3, 3].astype(np.float32)
        Xs = Rm[0, 0] * X + Rm[0, 1] * Y + Rm[0, 2] * Z + t[0]
        Ys = Rm[1, 0] * X + Rm[1, 1] * Y + Rm[1, 2] * Z + t[1]
        Zs = Rm[2, 0] * X + Rm[2, 1] * Y + Rm[2, 2] * Z + t[2]
        Zs = np.where(Zs > 1.0, Zs, 1.0)
        u = Ks["fx"] * Xs / Zs + Ks["cx"]
        v = Ks["fy"] * Ys / Zs + Ks["cy"]
        S, ok = bilinear(S_img, u, v)
        mS = box_mean(S, r)
        vS = np.maximum(box_mean(S * S, r) - mS * mS, 0)
        cov = box_mean(R * S, r) - mR * mS
        ncc = cov / (sR * np.sqrt(vS) + 1e-3)
        c = 1.0 - np.clip(ncc, -1, 1)
        c[~ok] = 2.0
        per_view[j] = c

    pool = _pool() if n_views > 1 else None
    for k, off in enumerate(offsets):
        z = prior + np.float32(off)
        X, Y, Z = rx * z, ry * z, z
        if pool is not None:
            list(pool.map(lambda j: view_cost(j, X, Y, Z), range(n_views)))
        else:
            view_cost(0, X, Y, Z)
        if n_views > keep:
            part = np.partition(per_view, keep - 1, axis=0)[:keep]
            agg = part.mean(axis=0)
        else:
            agg = per_view.mean(axis=0)
        cost[k] = box_mean(agg, AGG_RADIUS)

    best = np.argmin(cost, axis=0)
    ii, jj = np.indices(best.shape)
    c0 = cost[best, ii, jj]
    lo = np.clip(best - 1, 0, len(offsets) - 1)
    hi = np.clip(best + 1, 0, len(offsets) - 1)
    cm, cp = cost[lo, ii, jj], cost[hi, ii, jj]
    denom = cm - 2 * c0 + cp
    frac = np.where(denom > 1e-6, 0.5 * (cm - cp) / np.maximum(denom, 1e-6), 0.0)
    frac = np.clip(frac, -0.5, 0.5)
    step = float(offsets[1] - offsets[0]) if len(offsets) > 1 else 0.0
    off_best = offsets[best] + frac * step
    depth = prior + off_best.astype(np.float32)

    # Uniqueness: best cost vs the best cost of hypotheses that move the image by more
    # than UNIQUE_EXCLUSION_PX at the median baseline. Counting in pixels, not steps:
    # at 25 cm a 0.5 mm step shifts the image by well under a pixel, so neighbouring
    # steps always score almost as well and a step-based test rejects good matches.
    step = float(offsets[1] - offsets[0]) if len(offsets) > 1 else 1.0
    b_med = float(np.median([np.linalg.norm(src[1][:3, 3]) for src in sources]))
    z0 = float(np.nanmedian(prior))
    px_per_mm = K["fx"] * b_med / max(z0 * z0, 1.0)
    excl = max(2, int(math.ceil(UNIQUE_EXCLUSION_PX / max(px_per_mm * step, 1e-6))))
    far = np.abs(np.arange(len(offsets))[:, None, None] - best[None]) > excl
    c_far = np.where(far, cost, np.inf).min(axis=0)
    ratio = c0 / np.maximum(c_far, 1e-6)
    edge = (best == 0) | (best == len(offsets) - 1)
    confident = (sR >= MIN_TEXTURE_STD) & (c0 <= MAX_COST) & (ratio <= MAX_PEAK_RATIO) & ~edge
    info = {"views": n_views, "keptViews": keep, "hypotheses": int(len(offsets)), "uniqueExclusionSteps": excl,
            "confidentFraction": round(float(confident.mean()), 3)}
    if debug:
        info["_debug"] = {"texture": sR, "cost": c0, "ratio": ratio, "edge": edge, "offset": off_best, "costVolume": cost}
    return depth, confident, info


def _local_median(a, m, r):
    """(2r+1)^2 median of a over pixels in m; NaN where the window has none."""
    h, w = a.shape
    p = np.pad(np.where(m, a, np.nan).astype(np.float32), r, mode="constant", constant_values=np.nan)
    stack = np.stack([p[dy:dy + h, dx:dx + w] for dy in range(2 * r + 1) for dx in range(2 * r + 1)])
    with warnings.catch_warnings():                 # all-NaN windows are expected (no confident pixel)
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmedian(stack, axis=0)


def _median5(a, m):
    """5x5 median of a over pixels in m (others left as is)."""
    med = _local_median(a, m, 2)
    return np.where(m & np.isfinite(med), med, a)


def _robust_plane(x, y, z, iters=4):
    """Least-squares plane z = a x + b y + c with MAD-based outlier trimming."""
    if z.size < MIN_SURROUND_PIXELS:
        return None, int(z.size)
    keep = np.ones(z.size, bool)
    c = None
    for _ in range(iters):
        A = np.c_[x[keep], y[keep], np.ones(keep.sum())]
        c, *_ = np.linalg.lstsq(A, z[keep], rcond=None)
        r = z - (c[0] * x + c[1] * y + c[2])
        mad = np.median(np.abs(r[keep])) + 1e-3
        keep = np.abs(r) <= max(3.0 * 1.4826 * mad, 0.5)
        if keep.sum() < MIN_SURROUND_PIXELS:
            break
    r = z - (c[0] * x + c[1] * y + c[2])
    _robust_plane.last_mad = float(1.4826 * np.median(np.abs(r[keep])))
    return c.astype(np.float32), int(keep.sum())


def _half(img):
    h, w = img.shape[0] // 2 * 2, img.shape[1] // 2 * 2
    a = img[:h, :w]
    return (0.25 * (a[0::2, 0::2] + a[1::2, 0::2] + a[0::2, 1::2] + a[1::2, 1::2])).astype(np.float32)


def _half_K(K):
    return {**K, "fx": K["fx"] / 2, "fy": K["fy"] / 2, "cx": K["cx"] / 2 - 0.25, "cy": K["cy"] / 2 - 0.25}


def calibrate_views(ref, sources, K, prior_mm, box, calib_mask):
    """Rescale each source frame's translation so its stereo agrees with LiDAR on the
    flat surround.

    ARKit's visual-inertial tracking can misjudge distance travelled by several per
    cent (more right after the session starts) and differently along the sweep; a
    translation scale error s gives stereo depths z/s. LiDAR measures the flat surround
    well, so per view: coarse single-view sweep at half resolution, s = median of
    z_lidar / z_stereo over confident surround pixels. Views that cannot be calibrated
    are dropped. Returns (calibrated sources, per-view scale list)."""
    y0, y1, x0, x1 = box
    hb = (y0 // 2, y1 // 2, x0 // 2, x1 // 2)
    hK = _half_K(K)
    href = _half(ref)
    pr = _half(np.asarray(prior_mm, np.float32))
    prc = pr[hb[0]:hb[1], hb[2]:hb[3]]
    cm = calib_mask[: pr.shape[0] * 2: 2, : pr.shape[1] * 2: 2][hb[0]:hb[1], hb[2]:hb[3]]
    def one(s):
        Ks = s[2] if len(s) > 2 else K
        T = np.array(s[1], dtype=np.float64)
        scale = 1.0
        ok = False
        hsrc = _half(s[0]); hKs = _half_K(Ks)
        for it in range(2):                     # second pass checks / refines the first
            Tc = T.copy(); Tc[:3, 3] *= scale
            offs = COARSE_OFFSETS_MM if it == 0 else CALIB_FINE_OFFSETS_MM
            d, conf, _ = plane_sweep(href, [(hsrc, Tc, hKs)], hK, pr, hb, offsets=offs)
            sel = conf & cm
            if sel.sum() < MIN_CALIB_PIXELS:
                break
            r = float(np.median(prc[sel] / d[sel]))
            scale *= r
            ok = True
            if abs(r - 1) < 0.005:
                break
        if not ok or not (1 / MAX_SCALE_ERROR <= scale <= MAX_SCALE_ERROR):
            return None, None
        Tc = T.copy(); Tc[:3, 3] *= scale
        return (s[0], Tc, Ks), round(scale, 4)

    res = list(_pool().map(one, sources)) if len(sources) > 1 else [one(s) for s in sources]
    out = [r[0] for r in res if r[0] is not None]
    return out, [r[1] for r in res]


def estimate_offset(ref, sources, K, prior_mm, box, region_mask):
    """Coarse half-resolution sweep over a wide range: the median stereo-minus-LiDAR
    offset in the region. ARKit's tracking scale and the LiDAR range can disagree by a
    few per cent (~10 mm at 25 cm), which would push the fine search against its limit."""
    y0, y1, x0, x1 = box
    hb = (y0 // 2, y1 // 2, x0 // 2, x1 // 2)
    hs = [(_half(s[0]), s[1], _half_K(s[2] if len(s) > 2 else K)) for s in sources]
    pr = _half(np.asarray(prior_mm, np.float32))
    d, conf, _ = plane_sweep(_half(ref), hs, _half_K(K), pr, hb, offsets=COARSE_OFFSETS_MM)
    reg = region_mask[: pr.shape[0] * 2: 2, : pr.shape[1] * 2: 2][hb[0]:hb[1], hb[2]:hb[3]]
    off = (d - pr[hb[0]:hb[1], hb[2]:hb[3]])[conf & reg]
    if off.size < 100:
        return 0.0, int(off.size)
    return float(np.median(off)), int(off.size)


def refine(depth_m, valid, K, ref_gray, sources, region_mask, wound_mask, margin_px=12):
    """Refine the reference depth map (metres) with multi-view stereo inside region_mask.

    sources: list of (grey image, 4x4 ref->src) at the same size as ref_gray / depth_m.
    Returns (depth_m, valid, info). When stereo is not reliable the input is returned
    unchanged with info["used"] = False and a reason.
    """
    info = {"used": False}
    if len(sources) < MIN_VIEWS:
        info["reason"] = f"only {len(sources)} frames with a usable baseline (need {MIN_VIEWS})"
        return depth_m, valid, info
    H, W = depth_m.shape
    ys, xs = np.nonzero(region_mask)
    if ys.size == 0:
        info["reason"] = "empty region"
        return depth_m, valid, info
    y0, y1 = max(0, ys.min() - margin_px), min(H, ys.max() + 1 + margin_px)
    x0, x1 = max(0, xs.min() - margin_px), min(W, xs.max() + 1 + margin_px)
    prior_mm = np.where(valid, depth_m, np.nan) * 1000.0
    prior_mm = np.where(np.isfinite(prior_mm), prior_mm, np.nanmedian(prior_mm[region_mask]))

    box = (y0, y1, x0, x1)
    if CALIBRATE_VIEWS:
        calib = region_mask & ~imaging.dilate(wound_mask, 6)
        if calib.sum() < 4 * MIN_CALIB_PIXELS:
            calib = region_mask
        sources, scales = calibrate_views(ref_gray, sources, K, prior_mm, box, calib)
        info["viewScales"] = scales
        if len(sources) < MIN_VIEWS:
            info["reason"] = f"only {len(sources)} frames could be calibrated against LiDAR (need {MIN_VIEWS})"
            return depth_m, valid, info
    if CALIBRATE_VIEWS:
        bias = 0.0                         # calibrated views already agree with LiDAR on the surround
    else:
        bias, _ = estimate_offset(ref_gray, sources, K, prior_mm, box, region_mask)
        step = float(OFFSETS_MM[1] - OFFSETS_MM[0])
        bias = round(bias / step) * step                          # keep the hypothesis grid
    offsets = np.arange(OFFSET_MIN_MM, OFFSET_MAX_MM + 1e-6, OFFSET_STEP_MM)
    d_mm, conf, sweep = plane_sweep(ref_gray, sources, K, prior_mm, box, offsets=offsets + bias)
    info.update(sweep)
    info["globalOffsetMm"] = bias
    sub_region = region_mask[y0:y1, x0:x1]
    sub_wound = wound_mask[y0:y1, x0:x1]
    conf &= sub_region
    # Spike rejection: a confident pixel must agree with its neighbourhood.
    raw_corr = d_mm - prior_mm[y0:y1, x0:x1]
    med = _local_median(raw_corr, conf, SPIKE_RADIUS)
    conf &= np.isfinite(med) & (np.abs(raw_corr - med) <= SPIKE_MAX_MM)
    wound_conf = float(conf[sub_wound].mean()) if sub_wound.any() else 0.0
    info["woundConfidentFraction"] = round(wound_conf, 3)
    info["ringConfidentFraction"] = round(float(conf[sub_region & ~sub_wound].mean()), 3) \
        if (sub_region & ~sub_wound).any() else 0.0
    if wound_conf < MIN_WOUND_CONFIDENT:
        info["reason"] = (f"stereo confident on only {wound_conf:.0%} of the wound "
                          f"(need {MIN_WOUND_CONFIDENT:.0%}); kept LiDAR depth")
        return depth_m, valid, info

    # Correction = smooth offset plane + wound-only detail.
    # The surround is flat skin / plate: LiDAR measures it well, while stereo there is
    # sparse (little texture). So the surround keeps LiDAR plus one smooth plane that
    # maps LiDAR into the stereo frame (ARKit-vs-LiDAR scale, a few mm), fitted to the
    # confident surround pixels. Only inside the wound does stereo add detail.
    prior_sub = prior_mm[y0:y1, x0:x1]
    corr = (d_mm - prior_sub).astype(np.float32)
    corr = _median5(corr, conf)
    hh, ww = corr.shape
    yy, xx = np.indices((hh, ww)).astype(np.float32)
    wound_zone = imaging.dilate(sub_wound, WOUND_ZONE_PX)
    surround = conf & sub_region & ~wound_zone
    plane_c, n_used = _robust_plane(xx[surround], yy[surround], corr[surround])
    if plane_c is None:                    # too few confident surround pixels: constant offset
        plane_c = np.array([0.0, 0.0, bias], np.float32)
        info["offsetSource"] = "global"
    else:
        info["offsetSource"] = "surround"
    info["surroundPixels"] = int(n_used)
    info["surroundMadMm"] = round(getattr(_robust_plane, "last_mad", -1.0), 2) if info["offsetSource"] == "surround" else None
    surround_all = sub_region & ~wound_zone
    info["surroundConfidentFraction"] = round(float(surround[surround_all].mean()), 3) if surround_all.any() else 0.0
    if CORRECTION_MODE == "plane":
        offset_plane = (plane_c[0] * xx + plane_c[1] * yy + plane_c[2]).astype(np.float32)
        resid = corr - offset_plane
        known = (conf & wound_zone) | ~wound_zone                 # outside the wound: detail = 0
        resid = np.where(wound_zone, resid, 0.0).astype(np.float32)
        filled, _ = imaging.fill_invalid(np.where(known, resid, np.nan).astype(np.float32), known, iterations=64)
        filled = np.where(np.isfinite(filled), filled, 0.0)
        new_sub = prior_sub + offset_plane + filled
    else:                                                         # "diffuse": correction diffused everywhere
        filled, _ = imaging.fill_invalid(np.where(conf, corr, 0.0).astype(np.float32), conf, iterations=64)
        filled = np.where(np.isfinite(filled), filled, 0.0)
        fade = np.clip(np.minimum.reduce([yy, xx, hh - 1 - yy, ww - 1 - xx]) / max(margin_px, 1), 0, 1)
        new_sub = prior_sub + filled * fade

    out = depth_m.copy()
    out[y0:y1, x0:x1] = new_sub / 1000.0
    out_valid = valid.copy()
    out_valid[y0:y1, x0:x1] |= sub_region
    c_w = corr[conf & sub_wound]
    info.update({
        "used": True,
        "box": [int(x0), int(y0), int(x1), int(y1)],
        "woundCorrectionMedianMm": round(float(np.median(c_w)), 2) if c_w.size else 0.0,
        "woundCorrectionP95Mm": round(float(np.percentile(c_w, 95)), 2) if c_w.size else 0.0,
    })
    return out, out_valid, info
