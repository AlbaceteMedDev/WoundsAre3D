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
import warnings

import numpy as np

from . import imaging

AR_TO_CV = np.diag([1.0, -1.0, -1.0, 1.0])

OFFSETS_MM = np.arange(-15.0, 25.0 + 1e-6, 0.5)   # LiDAR reads cavities too shallow: search deeper
NCC_RADIUS = 3                                     # 7x7 window
AGG_RADIUS = 2                                     # 5x5 cost smoothing
MAX_VIEWS = 8
MIN_BASELINE_MM = 8.0
MAX_BASELINE_MM = 150.0
MIN_VIEWS = 2
MIN_TEXTURE_STD = 2.0                              # grey levels (0-255)
MAX_COST = 0.6                                     # 1 - NCC
MAX_PEAK_RATIO = 0.92                              # best / best-outside-the-peak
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


def select_views(T_ref, poses, max_views=MAX_VIEWS):
    """Pick source frames with a useful baseline, spread over the sweep.

    poses: {frame: 4x4}. Returns a list of (frame, baseline_mm), widest spread first.
    """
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
    p = np.pad(a, r + 1, mode="edge").astype(np.float64)
    c = p.cumsum(0).cumsum(1)
    k = 2 * r + 1
    s = c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]
    h, w = a.shape
    return (s[:h, :w] / (k * k)).astype(np.float32)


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

def plane_sweep(ref, sources, K, prior_mm, box, offsets=OFFSETS_MM):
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
    for k, off in enumerate(offsets):
        z = prior + np.float32(off)
        X, Y, Z = rx * z, ry * z, z
        for j, src in enumerate(sources):
            S_img, T = src[0], src[1]
            Ks = src[2] if len(src) > 2 else K       # per-frame intrinsics (focus breathing)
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

    # Uniqueness: best cost vs the best cost more than 2 steps away from the minimum.
    far = np.abs(np.arange(len(offsets))[:, None, None] - best[None]) > 2
    c_far = np.where(far, cost, np.inf).min(axis=0)
    ratio = c0 / np.maximum(c_far, 1e-6)
    edge = (best == 0) | (best == len(offsets) - 1)
    confident = (sR >= MIN_TEXTURE_STD) & (c0 <= MAX_COST) & (ratio <= MAX_PEAK_RATIO) & ~edge
    info = {"views": n_views, "keptViews": keep, "hypotheses": int(len(offsets)),
            "confidentFraction": round(float(confident.mean()), 3)}
    return depth, confident, info


def _median5(a, m):
    """5x5 median of a over pixels in m (others left as is)."""
    h, w = a.shape
    p = np.pad(np.where(m, a, np.nan), 2, mode="constant", constant_values=np.nan)
    stack = np.stack([p[dy:dy + h, dx:dx + w] for dy in range(5) for dx in range(5)])
    with warnings.catch_warnings():                 # all-NaN windows are expected (no confident pixel)
        warnings.simplefilter("ignore", RuntimeWarning)
        med = np.nanmedian(stack, axis=0)
    return np.where(m & np.isfinite(med), med, a)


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

    d_mm, conf, sweep = plane_sweep(ref_gray, sources, K, prior_mm, (y0, y1, x0, x1))
    info.update(sweep)
    sub_region = region_mask[y0:y1, x0:x1]
    sub_wound = wound_mask[y0:y1, x0:x1]
    conf &= sub_region
    wound_conf = float(conf[sub_wound].mean()) if sub_wound.any() else 0.0
    info["woundConfidentFraction"] = round(wound_conf, 3)
    info["ringConfidentFraction"] = round(float(conf[sub_region & ~sub_wound].mean()), 3) \
        if (sub_region & ~sub_wound).any() else 0.0
    if wound_conf < MIN_WOUND_CONFIDENT:
        info["reason"] = (f"stereo confident on only {wound_conf:.0%} of the wound "
                          f"(need {MIN_WOUND_CONFIDENT:.0%}); kept LiDAR depth")
        return depth_m, valid, info

    # Correction field: stereo minus LiDAR where confident, diffused elsewhere, lightly
    # median-filtered to remove isolated mismatches.
    prior_sub = prior_mm[y0:y1, x0:x1]
    corr = np.where(conf, d_mm - prior_sub, 0.0).astype(np.float32)
    corr = _median5(corr, conf)
    filled, _ = imaging.fill_invalid(corr, conf, iterations=64)
    filled = np.where(np.isfinite(filled), filled, 0.0)
    # Fade the correction to zero at the crop border so the refined patch joins the
    # LiDAR map without a step.
    fade = np.ones_like(filled)
    yy, xx = np.indices(filled.shape)
    dist = np.minimum.reduce([yy, xx, filled.shape[0] - 1 - yy, filled.shape[1] - 1 - xx]).astype(np.float32)
    fade = np.clip(dist / max(margin_px, 1), 0, 1)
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
