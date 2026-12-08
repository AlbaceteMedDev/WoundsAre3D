"""The five pipeline steps. Each reads its inputs from S3 and writes its outputs to S3.

Handlers return a small JSON summary that Step Functions stores under
`$.steps.<name>`; no image/depth data travels through the state machine.
"""

import io
import json
import logging
import os
import time

import numpy as np
from PIL import Image

from . import diagrams, geometry, imaging, multiview, narration, segmentation
from .s3io import (PipelineError, get_bytes, get_json, get_npz, parse_event, processed_key,
                   put_bytes, put_json, put_npz, put_text, work_key)

log = logging.getLogger(__name__)
FRAME_COUNT = 5            # burst capture (default when the session does not say)
MAX_FRAME_COUNT = 40       # sweep capture
MAX_DEPTH_TO_WIDTH = 0.8   # stereo depths beyond this fraction of the wound width are rejected
DEPTH_MIN_M, DEPTH_MAX_M = 0.05, 3.0
MAX_WOUND_LENGTH_MM = 150.0


def _frame_key(prefix, i, kind):
    return f"{prefix}frame_{i}_{kind}"


def frame_count(event):
    """Frames in this capture: session.frameCount (sweep captures send more than 5)."""
    try:
        n = int((event.get("session") or {}).get("frameCount") or FRAME_COUNT)
    except (TypeError, ValueError):
        n = FRAME_COUNT
    return max(1, min(MAX_FRAME_COUNT, n))


# ============================================================================ PREPROCESS

def preprocess(event):
    """Score the frames for sharpness, pick the best one and register its depth
    map onto the RGB analysis grid. Every frame's ARKit camera pose is kept for the
    multi-view depth refinement in compute."""
    scan_id, bucket, prefix, state = parse_event(event)
    t0 = time.time()
    n_frames = frame_count(event)

    def fetch(i):
        """All files of one frame (S3 reads run in parallel: sweeps have up to 40 frames)."""
        f = {"frame": i}
        try:
            f["rgb"] = get_bytes(bucket, _frame_key(prefix, i, "rgb.jpg"))
        except PipelineError:
            f["missing"] = True
            return f
        for name, getter, key in (("intrinsics", get_json, "intrinsics.json"), ("depth", get_bytes, "depth.bin"),
                                  ("confidence", get_bytes, "confidence.bin"), ("metadata", get_json, "metadata.json")):
            try:
                f[name] = getter(bucket, _frame_key(prefix, i, key))
            except Exception as e:
                f[name + "_error"] = str(e)[:120]
        return f

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        files = {f["frame"]: f for f in ex.map(fetch, range(1, n_frames + 1))}

    scores, sizes = [], {}
    for i in range(1, n_frames + 1):
        f = files[i]
        if f.get("missing"):
            scores.append({"frame": i, "missing": True})
            continue
        try:
            # Sharpness is scored at 960 px: JPEG draft mode decodes straight to half
            # size, ~4x faster than a full decode. Only the chosen frame is fully decoded.
            im = Image.open(io.BytesIO(f["rgb"]))
            sizes[i] = im.size
            im.draft("RGB", (im.size[0] // 2, im.size[1] // 2))
            sharp = imaging.sharpness(im.convert("RGB"))
        except Exception as e:
            scores.append({"frame": i, "error": f"unreadable rgb: {e}"[:120]})
            continue
        scores.append({"frame": i, "sharpness": round(sharp, 2)})
    usable = [s for s in scores if "sharpness" in s]
    if not usable:
        raise PipelineError("No readable RGB frames in the capture bundle")

    # Depth quality per usable frame (fraction of valid samples in the centre).
    best, best_key = None, None
    for s in usable:
        i = s["frame"]
        f = files[i]
        try:
            if "intrinsics" not in f or "depth" not in f or "confidence" not in f:
                raise PipelineError(f.get("intrinsics_error") or f.get("depth_error") or f.get("confidence_error")
                                    or "missing depth files")
            K = f["intrinsics"]
            W, H = sizes[i]
            d, c = imaging.decode_depth(f["depth"], f["confidence"], W, H)
        except Exception as e:
            s["depth_error"] = str(e)[:120]
            continue
        h, w = d.shape
        centre = d[h // 4: 3 * h // 4, w // 4: 3 * w // 4]
        ok = np.isfinite(centre) & (centre > DEPTH_MIN_M) & (centre < DEPTH_MAX_M)
        s["depth_valid_centre"] = round(float(ok.mean()), 3)
        s["_data"] = (K, d, c)
    candidates = [s for s in usable if "_data" in s and s["depth_valid_centre"] >= 0.3]
    if not candidates:
        raise PipelineError("No frame has usable LiDAR depth in the centre of the image")
    max_sharp = max(s["sharpness"] for s in candidates) or 1.0
    for s in candidates:
        s["score"] = round(0.7 * s["sharpness"] / max_sharp + 0.3 * s["depth_valid_centre"], 4)
        key = s["score"]
        if best_key is None or key > best_key:
            best, best_key = s, key
    i = best["frame"]
    K, depth, conf = best["_data"]
    img = imaging.load_rgb(files[i]["rgb"])
    W, H = img.size

    valid = np.isfinite(depth) & (depth > DEPTH_MIN_M) & (depth < DEPTH_MAX_M)
    confident = valid & (conf >= 1)
    if confident.mean() > 0.5 * valid.mean():
        valid = confident                       # drop low-confidence samples when enough remain
    depth_f = imaging.median3(depth, valid)
    valid_f = np.isfinite(depth_f)
    depth_f, filled = imaging.fill_invalid(np.nan_to_num(depth_f), valid_f, iterations=96)

    Wa, Ha = imaging.analysis_size(W, H)
    reg_depth = imaging.resample_bilinear(depth_f, Wa, Ha)
    reg_valid = imaging.resample_nearest(valid_f, Wa, Ha)
    Ka = imaging.scale_intrinsics(K, K.get("width", W), K.get("height", H), Wa, Ha)

    small = img.resize((Wa, Ha), resample=3)
    buf = io.BytesIO()
    small.save(buf, format="JPEG", quality=92)
    put_bytes(state, work_key(scan_id, "best_rgb.jpg"), buf.getvalue(), "image/jpeg")
    meta = {}
    poses = {}
    for s in usable:
        md = files[s["frame"]].get("metadata")
        if not isinstance(md, dict):
            continue
        if s["frame"] == i:
            meta = md
        t = md.get("cameraTransform")
        if isinstance(t, list) and len(t) == 16:
            poses[str(s["frame"])] = [float(v) for v in t]
    put_npz(state, work_key(scan_id, "preprocess.npz"),
            depth_m=reg_depth, valid=reg_valid,
            K=np.array([Ka["fx"], Ka["fy"], Ka["cx"], Ka["cy"]], dtype=np.float64))
    summary = {
        "bestFrame": i,
        "rgbSize": [W, H], "depthSize": [int(depth.shape[1]), int(depth.shape[0])],
        "analysisSize": [Wa, Ha],
        "depthValidFraction": round(float(valid.mean()), 3),
        "medianDepthM": round(float(np.median(depth[valid])), 3) if valid.any() else None,
        "orientation": meta.get("deviceOrientation"),
        "frameCount": n_frames,
        "captureMode": meta.get("captureMode") or ("sweep" if n_frames > FRAME_COUNT else "burst"),
        "intrinsicsRgb": {k: K[k] for k in ("fx", "fy", "cx", "cy") if k in K},
        "cameraTransforms": poses,
        "frames": [{k: v for k, v in s.items() if not k.startswith("_")} for s in scores],
        "seconds": round(time.time() - t0, 2),
    }
    put_json(state, work_key(scan_id, "preprocess.json"), summary)
    return {"bestFrame": i, "depthValidFraction": summary["depthValidFraction"]}


def _load_registered(state, scan_id):
    z = get_npz(state, work_key(scan_id, "preprocess.npz"))
    fx, fy, cx, cy = [float(v) for v in z["K"]]
    h, w = z["depth_m"].shape
    K = {"fx": fx, "fy": fy, "cx": cx, "cy": cy, "width": w, "height": h}
    points = imaging.backproject(z["depth_m"], K)
    return z["depth_m"], z["valid"].astype(bool), K, points


# ============================================================================ SEGMENT

def segment(event):
    """SAM ViT-B (centre-point prompt) -> wound mask; 20 mm peri-wound ring mask."""
    scan_id, bucket, prefix, state = parse_event(event)
    retry = int(event.get("retryCount", 0) or 0)
    t0 = time.time()
    jpeg = get_bytes(state, work_key(scan_id, "best_rgb.jpg"))
    img = imaging.load_rgb(jpeg)
    depth_m, valid, K, points = _load_registered(state, scan_id)
    h, w = valid.shape
    prompt = (w / 2.0, h / 2.0)

    method, score, sam_error, wound, container = None, None, None, None, None
    loc, unconfirmed = {}, False
    if segmentation.endpoint_name():
        try:
            cands = segmentation.sam_predict(jpeg, prompt)
            container, blob, loc = _locate(cands, img, depth_m, valid)
            if blob is not None:
                # Second pass: prompt SAM on the located region, negatives on the plate/skin.
                prompt = loc["prompt"]
                cands2 = segmentation.sam_predict(jpeg, prompt, loc["negatives"])
                lum = np.asarray(img.resize((w, h), resample=2) if img.size != (w, h) else img,
                                 dtype=np.float32).mean(axis=2)
                chosen = segmentation.choose_by_blob(cands + cands2, blob, container, lum)
                if chosen is not None:
                    wound = segmentation.clean_mask(chosen[0], prompt)
                    score, method = chosen[1], "sam_vit_b_located"
                    loc["iou"] = round(chosen[2], 3)
                else:
                    # The locator region alone proved unreliable (glare, texture); refuse
                    # rather than report numbers for a region SAM does not confirm.
                    unconfirmed = True
                    sam_error = "No SAM mask matched the located wound region"
            else:
                if container is not None:
                    # The plate/skin region was found but no wound on it: prompt its centre,
                    # not the image centre, which may be off the plate (e.g. on a scale bar).
                    cy_, cx_ = np.mean(np.nonzero(container), axis=1)
                    prompt = (float(cx_), float(cy_))
                    cands = segmentation.sam_predict(jpeg, prompt)
                chosen = segmentation.choose_sam_mask(cands, prompt, (h, w))
                if chosen is not None:
                    wound = segmentation.clean_mask(chosen[0], prompt)
                    score, method = chosen[1], "sam_vit_b"
                else:
                    sam_error = "SAM returned no plausible mask for the centre prompt"
        except Exception as e:
            sam_error = f"{type(e).__name__}: {e}"[:300]
            log.warning("SAM call failed (retry %s): %s", retry, sam_error)
            # Let Step Functions retry transient endpoint errors (cold start, throttling);
            # only fall back to depth segmentation on the last attempt.
            if retry < 2:
                raise
    else:
        sam_error = "SAGEMAKER_ENDPOINT_NAME not configured"

    retake = "Centre the wound in the frame and rescan."
    if unconfirmed:
        raise PipelineError(f"Could not confirm the wound outline: segmentation and the wound locator disagree. {retake}")
    if wound is None or not wound.any():
        wound = segmentation.depth_fallback(points, valid, prompt)
        method = "depth_fallback"
        if wound is None:
            raise PipelineError(f"Segmentation failed: no wound region found at the image centre ({sam_error})")

    frac = float(wound.sum()) / (h * w)
    if not (segmentation.MIN_AREA_FRACTION <= frac <= segmentation.MAX_AREA_FRACTION):
        raise PipelineError(f"Segmentation produced an implausible wound size ({frac:.2%} of the frame). {retake}")
    if segmentation._touches_border(wound, tol=0.005):
        raise PipelineError(f"The segmented region touches the image edge, so it is not an isolated wound. {retake}")
    if container is not None and wound.sum() > segmentation.WOUND_MAX_CONTAINER_FRACTION * container.sum():
        raise PipelineError(f"Could not separate the wound from the surface around it. {retake}")
    solidity, _ = segmentation.shape_stats(wound)
    if solidity < segmentation.MIN_WOUND_SOLIDITY:
        raise PipelineError(f"The segmented region is too irregular to be a wound outline (solidity {solidity:.2f}). {retake}")

    ring = geometry.peri_wound_ring(points, np.ones_like(valid), wound)
    put_npz(state, work_key(scan_id, "segment.npz"), wound=np.packbits(wound), ring=np.packbits(ring),
            shape=np.array([h, w]))
    put_bytes(state, work_key(scan_id, "mask.png"), imaging.mask_to_png(wound), "image/png")
    put_bytes(state, work_key(scan_id, "ring.png"), imaging.mask_to_png(ring), "image/png")
    put_bytes(state, work_key(scan_id, "overlay.jpg"), segmentation.overlay_jpeg(img, wound, ring), "image/jpeg")
    info = {"method": method, "samScore": score, "samError": sam_error, "prompt": list(prompt),
            "woundFraction": round(frac, 5), "ringPixels": int(ring.sum()), "retryCount": retry,
            "locator": {k: v for k, v in loc.items() if k != "prompt"},
            "seconds": round(time.time() - t0, 2)}
    put_json(state, work_key(scan_id, "segment.json"), info)
    return {"method": method, "samScore": score, "woundFraction": info["woundFraction"]}


def _locate(cands, img, depth_m, valid):
    """Run the wound locator on SAM's first-pass masks.

    Returns (container, blob, info) at analysis resolution; container/blob are None
    when not found. info carries the second-pass prompt and negatives (analysis px).
    """
    h, w = valid.shape
    f = segmentation.LOCATOR_SCALE
    hs, ws = h // f, w // f

    def down(m):
        return imaging.resample_nearest(m.astype(np.uint8), ws, hs) > 0

    def up(m):
        return imaging.resample_nearest(m.astype(np.uint8), w, h) > 0

    small = [(down(m), s) for m, s in cands]
    container_s = segmentation.find_container(small)
    if container_s is None:
        return None, None, {"container": None}
    info = {"containerFraction": round(float(container_s.mean()), 4)}
    rgb_s = np.asarray(img.resize((ws, hs), resample=2))
    depth_s = imaging.resample_nearest(depth_m.astype(np.float32), ws, hs) * 1000.0
    valid_s = down(valid)
    blob_s = segmentation.locate_wound(rgb_s, depth_s, valid_s, container_s)
    container = up(container_s)
    if blob_s is None:
        info["blob"] = None
        return container, None, info
    px, py = segmentation.interior_point(blob_s)
    info["blobFraction"] = round(float(blob_s.sum() / container_s.sum()), 4)
    info["prompt"] = ((px + 0.5) * f, (py + 0.5) * f)
    info["negatives"] = [((x + 0.5) * f, (y + 0.5) * f) for x, y in segmentation.negative_points(container_s, blob_s)]
    return container, up(blob_s), info


def _load_masks(state, scan_id):
    z = get_npz(state, work_key(scan_id, "segment.npz"))
    h, w = [int(v) for v in z["shape"]]
    wound = np.unpackbits(z["wound"])[: h * w].reshape(h, w).astype(bool)
    ring = np.unpackbits(z["ring"])[: h * w].reshape(h, w).astype(bool)
    return wound, ring


# ============================================================================ COMPUTE

def _multiview_refine(bucket, prefix, state, scan_id, depth_m, valid, K, wound, ring):
    """Refine the reference depth with the other frames of a sweep capture (see multiview.py)."""
    pre = get_json(state, work_key(scan_id, "preprocess.json"))
    poses = {int(k): multiview.pose_cv(v) for k, v in (pre.get("cameraTransforms") or {}).items()}
    ref_i = int(pre["bestFrame"])
    if ref_i not in poses or len(poses) < 1 + multiview.MIN_VIEWS:
        return depth_m, valid, {"used": False, "reason": f"{len(poses)} frames with camera poses "
                                                         f"(need {1 + multiview.MIN_VIEWS})"}
    T_ref = poses.pop(ref_i)
    chosen = multiview.select_views(T_ref, poses)
    if len(chosen) < multiview.MIN_VIEWS:
        span = max((float(np.linalg.norm(T[:3, 3] - T_ref[:3, 3])) for T in poses.values()), default=0.0)
        return depth_m, valid, {"used": False, "reason": f"camera moved only {span:.0f} mm during the capture "
                                                         f"(stereo needs >= {multiview.MIN_BASELINE_MM:.0f} mm)"}
    h, w = depth_m.shape
    W, H = pre["rgbSize"]

    def load(i):
        img = imaging.load_rgb(get_bytes(bucket, _frame_key(prefix, i, "rgb.jpg")))
        try:
            Ki = get_json(bucket, _frame_key(prefix, i, "intrinsics.json"))
            Ki = imaging.scale_intrinsics(Ki, Ki.get("width", W), Ki.get("height", H), w, h)
        except Exception:
            Ki = K
        return multiview.gray(img, (w, h)), Ki

    ref_gray, _ = load(ref_i)
    sources = []
    for i, _ in chosen:
        g, Ki = load(i)
        sources.append((g, multiview.relative(T_ref, poses[i]), Ki))
    region = imaging.dilate(wound | ring, 4)
    t = time.time()
    out_d, out_v, info = multiview.refine(depth_m, valid, K, ref_gray, sources, region, wound)
    info["frames"] = [int(i) for i, _ in chosen]
    info["baselinesMm"] = [round(b, 1) for _, b in chosen]
    info["seconds"] = round(time.time() - t, 2)
    return out_d, out_v, info


def compute(event):
    """3D projection, reference-plane fit, L/W/area/depth/peri-wound area."""
    scan_id, bucket, prefix, state = parse_event(event)
    t0 = time.time()
    depth_m, valid, K, points = _load_registered(state, scan_id)
    wound, ring = _load_masks(state, scan_id)
    mv_info = {"used": False, "reason": "disabled"}
    if os.environ.get("MULTIVIEW_DEPTH", "1") != "0":
        try:
            depth2, valid2, mv_info = _multiview_refine(bucket, prefix, state, scan_id, depth_m, valid, K, wound, ring)
            if mv_info.get("used"):
                depth_m, valid = depth2, valid2
                points = imaging.backproject(depth_m, K)
        except Exception as e:      # never fail a scan because the refinement failed
            log.warning("multiview refinement failed: %s", e, exc_info=True)
            mv_info = {"used": False, "reason": f"error: {type(e).__name__}: {e}"[:300]}
    try:
        m, geom, quality = geometry.measure(points, valid, wound, ring, K)
    except ValueError as e:
        raise PipelineError(f"Measurement failed: {e}")
    if mv_info.get("used") and m["width_mm"] > 0 and m["depth_mm"] > MAX_DEPTH_TO_WIDTH * m["width_mm"]:
        # Safety check: stereo mismatches show up as cavities deeper than the wound is
        # wide, which the phantoms (max ~0.65) and real wounds do not have.
        log.warning("multiview depth %.1f mm > %.1f x width %.1f mm: falling back to LiDAR",
                    m["depth_mm"], MAX_DEPTH_TO_WIDTH, m["width_mm"])
        mv_info = {**mv_info, "used": False, "rejectedDepthMm": m["depth_mm"],
                   "reason": f"stereo depth {m['depth_mm']} mm is implausible for a {m['width_mm']} mm wide wound; "
                             "kept LiDAR depth"}
        depth_m, valid, K, points = _load_registered(state, scan_id)
        m, geom, quality = geometry.measure(points, valid, wound, ring, K)
    for k in ("length_mm", "width_mm", "bed_area_cm2", "peri_wound_area_cm2"):
        if not m[k] > 0:
            raise PipelineError(f"Measurement {k} is zero; the wound region is too small or invalid")
    if m["length_mm"] > MAX_WOUND_LENGTH_MM:
        raise PipelineError(f"Measured length {m['length_mm']} mm is implausible for a single wound "
                            f"(limit {MAX_WOUND_LENGTH_MM} mm); the segmentation picked the background. "
                            "Centre the wound in the frame and rescan.")
    seg = {}
    try:
        seg = get_json(state, work_key(scan_id, "segment.json"))
    except Exception:
        pass
    doc = dict(m)
    doc["units"] = {"length_mm": "mm", "width_mm": "mm", "bed_area_cm2": "cm2", "depth_mm": "mm",
                    "peri_wound_area_cm2": "cm2", "volume_ml": "ml"}
    quality["depthSource"] = "multiview" if mv_info.get("used") else "lidar"
    quality["multiview"] = mv_info
    conf, reasons = geometry.volume_confidence(m, quality)
    source = ("LiDAR refined by multi-view stereo" if mv_info.get("used") else "LiDAR only")
    doc["volume_estimate"] = {"isEstimate": True, "confidence": conf, "reasons": reasons,
                              "method": f"column sum below the peri-wound reference plane ({source})"}
    doc["meta"] = {"scanId": scan_id, "segmentation": seg.get("method"), "samScore": seg.get("samScore"),
                   "periWoundRingMm": geometry.PERI_WOUND_RING_MM, "quality": quality,
                   "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    put_json(bucket, processed_key(scan_id, "measurements.json"), doc)
    put_npz(state, work_key(scan_id, "geometry.npz"), **{k: np.asarray(v) for k, v in geom.items()})
    log.info("measurements %s quality %s (%.1fs)", m, quality, time.time() - t0)
    return {"measurements": m}


# ============================================================================ GENERATE_DIAGRAMS

def generate_diagrams(event):
    scan_id, bucket, prefix, state = parse_event(event)
    geom = get_npz(state, work_key(scan_id, "geometry.npz"))
    m = get_json(bucket, processed_key(scan_id, "measurements.json"))
    svg = diagrams.top_view_svg(geom, m)
    png = diagrams.cross_section_png(geom, m)
    put_bytes(bucket, processed_key(scan_id, "diagram_top.svg"), svg.encode("utf-8"), "image/svg+xml")
    put_bytes(bucket, processed_key(scan_id, "diagram_cross.png"), png, "image/png")
    return {"diagramTop": processed_key(scan_id, "diagram_top.svg"),
            "diagramCross": processed_key(scan_id, "diagram_cross.png")}


# ============================================================================ NARRATE

def narrate(event):
    scan_id, bucket, prefix, state = parse_event(event)
    m = get_json(bucket, processed_key(scan_id, "measurements.json"))
    text, info = narration.narrate(m)
    put_text(bucket, processed_key(scan_id, "narration.txt"), text)
    put_json(state, work_key(scan_id, "narrate.json"), info)
    return {"source": info["source"], "model": info["model"], "words": len(text.split())}


def run_handler(fn, event):
    """Common wrapper: log, and turn PipelineError into a clean Step Functions error."""
    logging.getLogger().setLevel(logging.INFO)
    log.info("event %s", json.dumps({k: event.get(k) for k in ("scanId", "bucket", "prefix", "retryCount")}))
    return fn(event)
