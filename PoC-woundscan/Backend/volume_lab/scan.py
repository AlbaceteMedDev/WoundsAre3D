"""Load a pipeline run as one ``Scan`` object, and the raw frames of a capture bundle.

Conventions (the pipeline's own, see woundlib/imaging.py and woundlib/geometry.py):

* lengths are millimetres unless a name ends in ``_m`` (metres);
* camera frame: x right, y down, z forward (OpenCV axes, NOT ARKit's x right,
  y up, z backward);
* every per-pixel array lives on the **analysis grid**: the RGB frame scaled to a
  1024-px long side, with the LiDAR depth resampled onto it (steps.preprocess);
* the reference plane is ``n . x = d`` with ``|n| = 1`` and ``n`` pointing towards
  the camera, so ``height = n . x - d`` is positive above the skin and
  ``recess = -height`` is positive inside the wound.

Typical use::

    from volume_lab import load_scan
    scan = load_scan("/tmp/run/out")              # a tests/local_run.py output directory
    scan.recess_mm[scan.wound].max()              # deepest recess (mm)
    scan.check_against_pipeline()                 # our numbers vs measurements.json
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import cached_property

import numpy as np
from PIL import Image

from woundlib import geometry, imaging

DEPTH_PERCENTILE = 99.0                       # geometry.measure's default
KNOWN_DEPTH_GRIDS = ((256, 192), (256, 144))  # ARKit sceneDepth for 4:3 and 16:9 video formats
_UNSET = object()


class Scan:
    """One measured scan: registered depth, masks, the skin plane and the pipeline's numbers.

    Base data (as stored by the pipeline):

    ``depth_m``      (h, w) float32, metres. Registered depth on the analysis grid. Invalid
                     LiDAR samples were in-painted by diffusion (steps.preprocess), so every
                     pixel has a value; use ``valid`` to know which are measured.
    ``valid``        (h, w) bool. True where the depth comes from LiDAR samples (after the
                     confidence filter and 3x3 median), False where it was in-painted.
    ``K``            dict fx, fy, cx, cy (pixels) and width, height of the analysis grid.
    ``wound``        (h, w) bool. Segmented wound (bed) mask.
    ``ring``         (h, w) bool. 20 mm peri-wound ring (3D distance from the wound boundary).
    ``plane_n``      (3,) unit normal of the fitted skin plane, pointing towards the camera.
    ``plane_d_fit``  plane offset (mm) as fitted by geometry.fit_plane: n . x = d.

    Derived arrays (computed on first use, all float64 unless stated):

    ``points_mm``          (h, w, 3) float32 camera-frame points, mm.
    ``height_mm``          (h, w) signed distance to the plane, mm, positive towards the camera.
    ``recess_mm``          (h, w) = -height_mm, positive inside the wound.
    ``z_plane_mm``         (h, w) depth (camera z, mm) where each pixel's ray meets the plane.
    ``area_on_plane_mm2``  (h, w) footprint of each pixel on the plane, mm^2.

    A Scan is treated as immutable: ``with_plane``, ``with_lid_offset``, ``scaled``,
    ``cropped`` and ``replace`` return new objects.
    """

    def __init__(self, depth_m, valid, K, wound, ring, plane_n, plane_d, *, e1=None, e2=None,
                 centroid_mm=None, lid_offset_mm=0.0, ring_weight=None, length_mm=None, width_mm=None,
                 measurements=None, preprocess=None, segment=None, scan_id=None, source_dir=None,
                 frames_dir=None, crop_origin=(0, 0), full_size=None, lidar_block_px=None):
        self.depth_m = np.asarray(depth_m)
        self.valid = np.asarray(valid, dtype=bool)
        self.K = {"fx": float(K["fx"]), "fy": float(K["fy"]), "cx": float(K["cx"]), "cy": float(K["cy"]),
                  "width": int(self.depth_m.shape[1]), "height": int(self.depth_m.shape[0])}
        self.wound = np.asarray(wound, dtype=bool)
        self.ring = np.asarray(ring, dtype=bool)
        self.plane_n = np.asarray(plane_n, dtype=np.float64).reshape(3)
        self.plane_d_fit = float(plane_d)
        if e1 is None or e2 is None:
            e1, e2 = geometry.plane_basis(self.plane_n)
        self.e1 = np.asarray(e1, dtype=np.float64).reshape(3)
        self.e2 = np.asarray(e2, dtype=np.float64).reshape(3)
        self.centroid_mm = None if centroid_mm is None else np.asarray(centroid_mm, dtype=np.float64).reshape(3)
        self.lid_offset_mm = float(lid_offset_mm)
        self.ring_weight = None if ring_weight is None else np.asarray(ring_weight, dtype=np.float64)
        self.measurements = measurements or {}
        self.preprocess = preprocess or {}
        self.segment = segment or {}
        self.length_mm = float(length_mm if length_mm is not None else self.measurements.get("length_mm", np.nan))
        self.width_mm = float(width_mm if width_mm is not None else self.measurements.get("width_mm", np.nan))
        self.scan_id = scan_id
        self.source_dir = source_dir
        self.frames_dir = frames_dir
        self.crop_origin = tuple(int(v) for v in crop_origin)
        self.full_size = tuple(full_size) if full_size is not None else (self.w, self.h)
        if lidar_block_px is None:
            a, d = self.preprocess.get("analysisSize"), self.preprocess.get("depthSize")
            lidar_block_px = (a[0] / d[0]) if a and d else 4.0
        self.lidar_block_px = float(lidar_block_px)
        if self.wound.shape != self.depth_m.shape or self.ring.shape != self.depth_m.shape:
            raise ValueError(f"mask shapes {self.wound.shape}/{self.ring.shape} differ from depth {self.depth_m.shape}")

    # ------------------------------------------------------------------ basics
    @property
    def h(self):
        return int(self.depth_m.shape[0])

    @property
    def w(self):
        return int(self.depth_m.shape[1])

    @property
    def fx(self):
        return self.K["fx"]

    @property
    def fy(self):
        return self.K["fy"]

    @property
    def cx(self):
        return self.K["cx"]

    @property
    def cy(self):
        return self.K["cy"]

    @property
    def plane_d(self):
        """Plane offset in use (mm): the fitted one plus ``lid_offset_mm``."""
        return self.plane_d_fit + self.lid_offset_mm

    @property
    def best_frame(self):
        """Index (1-5) of the frame the pipeline measured."""
        return self.preprocess.get("bestFrame")

    @property
    def segmentation_method(self):
        """sam_vit_b_located, sam_vit_b or depth_fallback (see Docs/TECHNICAL_DOCUMENTATION.md)."""
        return self.segment.get("method") or self.measurements.get("meta", {}).get("segmentation")

    @property
    def quality(self):
        """The pipeline's quality block (plane RMSE, ring coverage, camera distance, ...)."""
        return self.measurements.get("meta", {}).get("quality", {})

    @property
    def reported(self):
        """The five numbers the pipeline reports (measurements.json)."""
        keys = ("length_mm", "width_mm", "bed_area_cm2", "depth_mm", "peri_wound_area_cm2")
        return {k: self.measurements.get(k) for k in keys}

    # ------------------------------------------------------------------ derived arrays
    @cached_property
    def points_mm(self):
        """(h, w, 3) float32 camera-frame points in mm (imaging.backproject)."""
        return imaging.backproject(self.depth_m, self.K)

    @cached_property
    def height_mm(self):
        """(h, w) signed distance to the plane in mm; positive = towards the camera."""
        return self.points_mm @ self.plane_n - self.plane_d

    @cached_property
    def recess_mm(self):
        """(h, w) distance below the plane in mm (= -height_mm); positive inside a wound."""
        return -self.height_mm

    @cached_property
    def z_plane_mm(self):
        """(h, w) camera depth (mm) at which each pixel's viewing ray meets the plane."""
        return geometry.ray_plane_points(self.K, self.w, self.h, self.plane_n, self.plane_d)[..., 2]

    @cached_property
    def area_on_plane_mm2(self):
        """(h, w) area (mm^2) of each pixel's footprint projected onto the plane."""
        return geometry.pixel_areas_on_plane(self.K, self.w, self.h, self.plane_n, self.plane_d)

    @cached_property
    def wound_valid(self):
        return self.wound & self.valid

    @cached_property
    def depth_p99_mm(self):
        """Unrounded 99th-percentile recess of valid wound pixels (geometry.measure's depth)."""
        rec = self.recess_mm[self.wound_valid]
        if rec.size == 0:
            return float("nan")
        return float(max(0.0, np.percentile(rec, DEPTH_PERCENTILE)))

    @property
    def depth_mm(self):
        """Depth exactly as the pipeline reports it: the 99th percentile, rounded to 0.1 mm."""
        return round(self.depth_p99_mm, 1)

    @cached_property
    def bed_area_mm2(self):
        """Sum of the wound pixels' footprints on the plane (mm^2)."""
        return float(self.area_on_plane_mm2[self.wound].sum())

    def ray_dirs(self, mask=None):
        """Viewing-ray directions scaled to z = 1: ((x - cx)/fx, (y - cy)/fy, 1).

        Returns (h, w, 3), or (N, 3) for the pixels in ``mask``.
        """
        if mask is None:
            yy, xx = np.mgrid[0:self.h, 0:self.w]
        else:
            yy, xx = np.nonzero(mask)
        r = np.stack([(xx - self.cx) / self.fx, (yy - self.cy) / self.fy, np.ones(xx.shape)], axis=-1)
        return r.astype(np.float64)

    def plane_coords(self, P):
        """In-plane coordinates (u, v) in mm of 3D points P (..., 3), relative to the wound centroid."""
        c = self.centroid_mm if self.centroid_mm is not None else self._plane_origin()
        P = np.asarray(P, dtype=np.float64) - c
        return P @ self.e1, P @ self.e2

    def _plane_origin(self):
        P = geometry.ray_plane_points(self.K, self.w, self.h, self.plane_n, self.plane_d)
        return P[self.wound].mean(axis=0) if self.wound.any() else P[self.h // 2, self.w // 2]

    # ------------------------------------------------------------------ copies
    def replace(self, **changes):
        """A new Scan with some base fields replaced (derived arrays are recomputed)."""
        args = dict(depth_m=self.depth_m, valid=self.valid, K=self.K, wound=self.wound, ring=self.ring,
                    plane_n=self.plane_n, plane_d=self.plane_d_fit, e1=self.e1, e2=self.e2,
                    centroid_mm=self.centroid_mm, lid_offset_mm=self.lid_offset_mm, ring_weight=self.ring_weight,
                    length_mm=self.length_mm, width_mm=self.width_mm, measurements=self.measurements,
                    preprocess=self.preprocess, segment=self.segment, scan_id=self.scan_id,
                    source_dir=self.source_dir, frames_dir=self.frames_dir, crop_origin=self.crop_origin,
                    full_size=self.full_size, lidar_block_px=self.lidar_block_px)
        unknown = set(changes) - set(args)
        if unknown:
            raise TypeError(f"unknown Scan fields: {sorted(unknown)}")
        args.update(changes)
        depth_m, valid, K, wound, ring = (args.pop(k) for k in ("depth_m", "valid", "K", "wound", "ring"))
        plane_n, plane_d = args.pop("plane_n"), args.pop("plane_d")
        return Scan(depth_m, valid, K, wound, ring, plane_n, plane_d, **args)

    def with_plane(self, n, d):
        """Same scan measured against another plane n . x = d (n is normalised and turned to the camera)."""
        n = np.asarray(n, dtype=np.float64)
        s = np.linalg.norm(n)
        n, d = n / s, float(d) / s
        if n[2] > 0:
            n, d = -n, -d
        e1, e2 = geometry.plane_basis(n, self.e1)
        return self.replace(plane_n=n, plane_d=d, e1=e1, e2=e2)

    def with_lid_offset(self, delta_mm):
        """The same scan with the lid ``delta_mm`` above the fitted plane, towards the camera (negative lowers it).

        This *sets* ``lid_offset_mm``; it does not add to an offset the scan already has
        (``s.with_lid_offset(0.1).with_lid_offset(0.1).lid_offset_mm`` is 0.1), and
        ``with_lid_offset(0.0)`` gives back the fitted plane. ``plane_d`` and every derived
        array (``height_mm``, ``recess_mm``, ``z_plane_mm``, ``area_on_plane_mm2``) already
        include the offset; lid-fitting formulas (curved_lid, ``fit_lid``) add it to their
        own lid. A raised lid adds roughly ``bed_area x delta`` to the volume. To move the
        lid by an amount of your own on a scan that may carry an offset (the bench's lid
        sweep sets one), measure on ``with_lid_offset(0.0)`` and pass
        ``shift + scan.lid_offset_mm``.
        """
        return self.replace(lid_offset_mm=float(delta_mm))

    def scaled(self, k):
        """The scan a LiDAR with depth scale error ``k`` would give: every point times k.

        The plane scales with the points (d -> k d) and so do length and width; any
        geometric volume scales by k^3.
        """
        return self.replace(depth_m=(self.depth_m * np.float32(k)).astype(np.float32), plane_d=self.plane_d_fit * k,
                            lid_offset_mm=self.lid_offset_mm * k,
                            centroid_mm=None if self.centroid_mm is None else self.centroid_mm * k,
                            length_mm=self.length_mm * k, width_mm=self.width_mm * k)

    def cropped(self, pad_px=40):
        """A smaller Scan around the wound and ring (plus ``pad_px``), with K shifted to match.

        Every per-pixel quantity is unchanged, so formulas give the same result, faster.
        """
        roi = self.wound | self.ring
        if not roi.any():
            return self
        ys, xs = np.nonzero(roi)
        y0, y1 = max(0, ys.min() - pad_px), min(self.h, ys.max() + pad_px + 1)
        x0, x1 = max(0, xs.min() - pad_px), min(self.w, xs.max() + pad_px + 1)
        sl = (slice(y0, y1), slice(x0, x1))
        K = dict(self.K, cx=self.cx - x0, cy=self.cy - y0)
        return self.replace(depth_m=self.depth_m[sl], valid=self.valid[sl], K=K, wound=self.wound[sl],
                            ring=self.ring[sl], ring_weight=None if self.ring_weight is None else self.ring_weight[sl],
                            crop_origin=(self.crop_origin[0] + x0, self.crop_origin[1] + y0))

    # ------------------------------------------------------------------ checks and extras
    def check_against_pipeline(self):
        """Recompute the pipeline's depth, areas and recess statistics from this Scan.

        Returns {name: (ours, reported, equal)}. On an unmodified scan every entry must be
        equal: that proves the loader and the derived arrays match geometry.measure.
        """
        q = self.quality
        rec = self.recess_mm[self.wound_valid]
        ours = {
            "depth_mm": self.depth_mm,
            "bed_area_cm2": round(self.bed_area_mm2 / 100.0, 2),
            "peri_wound_area_cm2": round(float(self.area_on_plane_mm2[self.ring].sum()) / 100.0, 2),
            "max_recess_mm": round(float(max(0.0, rec.max())), 1) if rec.size else None,
            "mean_recess_mm": round(float(max(0.0, rec.mean())), 1) if rec.size else None,
        }
        theirs = {"depth_mm": self.measurements.get("depth_mm"), "bed_area_cm2": self.measurements.get("bed_area_cm2"),
                  "peri_wound_area_cm2": self.measurements.get("peri_wound_area_cm2"),
                  "max_recess_mm": q.get("max_recess_mm"), "mean_recess_mm": q.get("mean_recess_mm")}
        return {k: (ours[k], theirs[k], theirs[k] is not None and ours[k] == theirs[k]) for k in ours}

    def frames(self, strict=False):
        """The five raw frames of this scan (load_frames), when load_scan found them."""
        if not self.frames_dir:
            raise FileNotFoundError(
                f"scan {self.scan_id!r} has no raw frames: load_scan found no frame_1_depth.bin in DIR/, DIR/frames/, "
                "DIR/assets/scans/<scanId>/frames/, DIR/scans/<scanId>/frames/, DIR/<scanId>/frames/ or the work "
                "directory's frames/. For a real scan, copy the assets bucket's scans/<scanId>/frames/ to "
                "DIR/frames/ (bucket names: PoC-woundscan/Docs/TECHNICAL_DOCUMENTATION.md, Data Storage), or pass "
                "a bundle directory to load_frames()")
        return load_frames(self.frames_dir, strict=strict)

    def describe(self):
        """A short dict for printing."""
        return {"scan_id": self.scan_id, "grid": [self.w, self.h], "best_frame": self.best_frame,
                "segmentation": self.segmentation_method, "wound_px": int(self.wound.sum()),
                "ring_px": int(self.ring.sum()), "wound_valid_fraction": round(float(self.wound_valid.sum())
                                                                               / max(1, int(self.wound.sum())), 3),
                "plane_n": [round(float(v), 5) for v in self.plane_n], "plane_d_mm": round(self.plane_d, 3),
                "lid_offset_mm": self.lid_offset_mm, "reported": self.reported}

    def __repr__(self):
        return (f"Scan(id={self.scan_id!r}, grid={self.w}x{self.h}, wound_px={int(self.wound.sum())}, "
                f"depth_mm={self.depth_mm}, bed_area_mm2={self.bed_area_mm2:.1f})")


# ============================================================================ loading

def _first_existing(paths):
    for p in paths:
        if p and os.path.exists(p):
            return p
    return None


def _read_json(path):
    if not path or not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def find_work_dir(out_dir, scan_id="local-scan"):
    """Directory holding preprocess.npz for ``scan_id``.

    Accepts a tests/local_run.py or tests/replay_local.py output (OUT/state/work/<id>/),
    a copy of the state bucket (OUT/work/<id>/), OUT/<id>/ (tests/fiducial_scale_check.py's
    download), or a flat directory (OUT/preprocess.npz).
    """
    cands = [os.path.join(out_dir, "state", "work", scan_id), os.path.join(out_dir, "work", scan_id),
             os.path.join(out_dir, scan_id), out_dir]
    for c in cands:
        if os.path.exists(os.path.join(c, "preprocess.npz")):
            return c
    raise FileNotFoundError(f"no preprocess.npz for scan {scan_id!r} under {out_dir} (looked in {cands})")


def guess_scan_id(out_dir):
    """The scan id of the one scan under OUT/state/work/, OUT/work/ or OUT/, or None for a flat copy.

    Looks for <id>/preprocess.npz in those three places, in that order, and returns the id
    when exactly one is found there. Raises ValueError when a place holds several scans
    (pass the id yourself), and returns None when none is found (a flat copy, which needs
    no id: find_work_dir uses OUT itself).
    """
    for base in (os.path.join(out_dir, "state", "work"), os.path.join(out_dir, "work"), out_dir):
        if not os.path.isdir(base):
            continue
        ids = sorted(s for s in os.listdir(base) if os.path.isfile(os.path.join(base, s, "preprocess.npz")))
        if len(ids) == 1:
            return ids[0]
        if len(ids) > 1:
            raise ValueError(f"{base} holds {len(ids)} scans ({', '.join(ids[:5])}{', ...' if len(ids) > 5 else ''}); "
                             "pass the scan id (load_scan(DIR, scan_id), or --scan-id for the bench)")
    return None


def load_scan(out_dir, scan_id=None):
    """Load a pipeline run's intermediates and reported numbers as a Scan.

    Needs preprocess.npz and segment.npz. geometry.npz is used when present; otherwise
    the plane is refitted with geometry.measure (deterministic: same RANSAC seed, so the
    same plane). measurements.json, preprocess.json and segment.json are optional.

    ``scan_id`` defaults to the one scan ``guess_scan_id`` finds (a local_run.py or
    replay_local.py output, a copy of the state bucket's work/<scanId>/, or OUT/<scanId>/),
    and to "local-scan" for a flat directory. For a real scan, copy ``work/<scanId>/`` from
    the state bucket and ``processed/<scanId>/measurements.json`` from the assets bucket
    into one directory, and the raw frames (``scans/<scanId>/frames/`` in the assets bucket)
    into its ``frames/`` subdirectory if a formula needs them.
    """
    if scan_id is None:
        scan_id = guess_scan_id(out_dir) or "local-scan"
    work = find_work_dir(out_dir, scan_id)
    with np.load(os.path.join(work, "preprocess.npz"), allow_pickle=False) as z:
        depth_m = z["depth_m"]
        valid = z["valid"].astype(bool)
        fx, fy, cx, cy = [float(v) for v in z["K"]]          # exactly as steps._load_registered
    h, w = depth_m.shape
    K = {"fx": fx, "fy": fy, "cx": cx, "cy": cy, "width": w, "height": h}
    seg_path = os.path.join(work, "segment.npz")
    if not os.path.exists(seg_path):
        raise FileNotFoundError(f"{seg_path} is missing: the scan failed before SEGMENT finished")
    with np.load(seg_path, allow_pickle=False) as z:
        hh, ww = [int(v) for v in z["shape"]]
        wound = np.unpackbits(z["wound"])[: hh * ww].reshape(hh, ww).astype(bool)
        ring = np.unpackbits(z["ring"])[: hh * ww].reshape(hh, ww).astype(bool)

    meas_path = _first_existing([os.path.join(out_dir, "assets", "processed", scan_id, "measurements.json"),
                                 os.path.join(out_dir, "processed", scan_id, "measurements.json"),
                                 os.path.join(work, "measurements.json"), os.path.join(out_dir, "measurements.json")])
    measurements = _read_json(meas_path)
    geo_path = os.path.join(work, "geometry.npz")
    if os.path.exists(geo_path):
        with np.load(geo_path, allow_pickle=False) as g:
            n, d = g["plane_n"].astype(np.float64), float(g["plane_d"])
            e1, e2, c = g["e1"].astype(np.float64), g["e2"].astype(np.float64), g["centroid"].astype(np.float64)
    else:
        points = imaging.backproject(depth_m, K)
        m, geom, quality = geometry.measure(points, valid, wound, ring, K)
        n, d = geom["plane_n"], float(geom["plane_d"])
        e1, e2, c = geom["e1"], geom["e2"], geom["centroid"]
        if not measurements:
            measurements = dict(m, meta={"quality": quality, "note": "recomputed by volume_lab.load_scan"})

    frames_dir = _first_existing([os.path.join(out_dir, "assets", "scans", scan_id, "frames"),
                                  os.path.join(out_dir, "scans", scan_id, "frames"),
                                  os.path.join(out_dir, scan_id, "frames"), os.path.join(work, "frames"),
                                  os.path.join(out_dir, "frames")])
    if frames_dir is None and os.path.exists(os.path.join(out_dir, "frame_1_depth.bin")):
        frames_dir = out_dir
    return Scan(depth_m, valid, K, wound, ring, n, d, e1=e1, e2=e2, centroid_mm=c, measurements=measurements,
                preprocess=_read_json(os.path.join(work, "preprocess.json")),
                segment=_read_json(os.path.join(work, "segment.json")), scan_id=scan_id, source_dir=work,
                frames_dir=frames_dir)


# ============================================================================ raw frames

@dataclass
class Frame:
    """One raw capture frame, decoded exactly as steps.preprocess decodes it.

    ``depth_m``      (h, w) float32 metres on the LiDAR grid (256x192 or 256x144), raw:
                     NaN, zero or out-of-range values are left as they are.
    ``confidence``   (h, w) uint8 ARKit confidence 0 (low), 1 (medium), 2 (high).
    ``intrinsics``   dict as uploaded: fx, fy, cx, cy (pixels), width, height - for the
                     full-resolution RGB image, not the depth grid.
    ``K_depth``      the same intrinsics rescaled to the depth grid (imaging.scale_intrinsics).
    ``rgb_size``     (W, H) of the RGB JPEG; ``metadata`` the frame's metadata.json.
    """

    index: int
    depth_m: np.ndarray
    confidence: np.ndarray
    intrinsics: dict
    K_depth: dict
    rgb_size: tuple
    metadata: dict
    rgb_path: str

    @property
    def depth_size(self):
        return (int(self.depth_m.shape[1]), int(self.depth_m.shape[0]))

    def valid(self, min_confidence=1, depth_range_m=(0.05, 3.0)):
        """Pixels with a finite in-range depth and at least ``min_confidence``."""
        d = self.depth_m
        return np.isfinite(d) & (d > depth_range_m[0]) & (d < depth_range_m[1]) & (self.confidence >= min_confidence)

    def points_mm(self):
        """(h, w, 3) camera-frame points (mm) on the depth grid, using K_depth."""
        return imaging.backproject(np.nan_to_num(self.depth_m), self.K_depth)

    def rgb(self):
        """The RGB frame as a PIL image (sensor/landscape orientation, as captured)."""
        img = Image.open(self.rgb_path)
        img.load()
        return img.convert("RGB")


def find_frames_dir(bundle_dir, scan_id=None):
    """Directory holding frame_1_depth.bin: a capture bundle, RAW/<scanId>/frames, or a run's OUT."""
    if not bundle_dir:
        raise FileNotFoundError("no frames directory given (a Scan's frames_dir is None when load_scan found no "
                                "raw frames; see Scan.frames)")
    cands = [bundle_dir, os.path.join(bundle_dir, "frames")]
    if scan_id:
        cands += [os.path.join(bundle_dir, scan_id, "frames"),
                  os.path.join(bundle_dir, "assets", "scans", scan_id, "frames")]
    else:
        scans = os.path.join(bundle_dir, "assets", "scans")
        if os.path.isdir(scans):
            cands += [os.path.join(scans, s, "frames") for s in sorted(os.listdir(scans))]
    for c in cands:
        if os.path.exists(os.path.join(c, "frame_1_depth.bin")):
            return c
    raise FileNotFoundError(f"no frame_1_depth.bin under {bundle_dir}")


def load_frames(bundle_dir, scan_id=None, strict=False):
    """Decode every frame of a capture bundle (frame_{1..5}_*), as steps.preprocess does.

    Uses woundlib.imaging.decode_depth, which infers the depth grid from the byte count
    and the RGB aspect ratio. With ``strict=True`` a grid that is not 256x192 or 256x144
    raises: that is how row padding in the iOS pixel-buffer copy would show up.
    Missing frames are skipped; returns a list of Frame sorted by index.
    """
    d = find_frames_dir(bundle_dir, scan_id)
    frames = []
    for i in range(1, 10):
        base = os.path.join(d, f"frame_{i}_")
        if not os.path.exists(base + "depth.bin"):
            continue
        intr = _read_json(base + "intrinsics.json")
        meta = _read_json(base + "metadata.json")
        rgb_path = base + "rgb.jpg"
        if os.path.exists(rgb_path):
            with Image.open(rgb_path) as im:
                W, H = im.size
        else:
            W, H = int(intr["width"]), int(intr["height"])
        with open(base + "depth.bin", "rb") as f:
            depth_bytes = f.read()
        conf_bytes = b""
        if os.path.exists(base + "confidence.bin"):
            with open(base + "confidence.bin", "rb") as f:
                conf_bytes = f.read()
        depth, conf = imaging.decode_depth(depth_bytes, conf_bytes, W, H)
        hd, wd = depth.shape
        if strict and (wd, hd) not in KNOWN_DEPTH_GRIDS:
            raise ValueError(f"frame {i}: depth grid {wd}x{hd} from {len(depth_bytes)} bytes is not a known ARKit "
                             "grid; check for row padding in the depth buffer copy")
        Kd = imaging.scale_intrinsics(intr, intr.get("width", W), intr.get("height", H), wd, hd) if intr else None
        frames.append(Frame(index=i, depth_m=depth, confidence=conf, intrinsics=intr, K_depth=Kd, rgb_size=(W, H),
                            metadata=meta, rgb_path=rgb_path))
    if not frames:
        raise FileNotFoundError(f"no frames in {d}")
    return frames
