# Wound volume from iPhone LiDAR: a developer guide

This guide is for engineers who will design the formula that turns a LiDAR scan into a wound volume. It explains what the PoC already measures, the geometry a volume formula needs, where the errors come from and how large they are, and how to prove a formula on known volumes before it goes anywhere near the product.

The companion toolkit is `PoC-woundscan/Backend/volume_lab` (quick start: [its README](../Backend/volume_lab/README.md)). It loads a pipeline run as one object, ships reference formulas, renders test scenes with an exact known volume, runs the real pipeline on them and scores every formula.

**Where the numbers come from.** A tag such as [R1] or [S2] refers to a command listed in [§11](#11-results-and-file-map); all were run on 2026-12-02. Every other number cites the repository file it comes from, as `file:line`. Paths are relative to the repository root, except that `woundlib/` is `PoC-woundscan/Backend/lambdas/step_functions/shared/woundlib/`, `Docs/` is `PoC-woundscan/Docs/`, `tests/` (and a bare `fiducial_scale_check.py`) is `PoC-woundscan/Backend/tests/`, and a `.swift` path or file name is under `PoC-woundscan/iOS/AlbaceteMedDev/Sources/`.

## Contents

1. [Where things stand](#1-where-things-stand)
2. [The data you have](#2-the-data-you-have)
3. [What the pipeline already computes, and how to load it](#3-what-the-pipeline-already-computes-and-how-to-load-it)
4. [The geometry, step by step](#4-the-geometry-step-by-step)
5. [Choosing the lid](#5-choosing-the-lid)
6. [The error budget](#6-the-error-budget)
7. [Validating a formula](#7-validating-a-formula)
8. [Adding and testing your own formula](#8-adding-and-testing-your-own-formula)
9. [Wiring a formula into the product later](#9-wiring-a-formula-into-the-product-later)
10. [Pitfalls checklist](#10-pitfalls-checklist)
11. [Results and file map](#11-results-and-file-map)

---

## 1. Where things stand

**The PoC reports no volume.** `geometry.measure` produces five numbers: length, width, bed area, depth and peri-wound area (`woundlib/geometry.py:225-231`). `steps.compute` writes them to `measurements.json` (`woundlib/steps.py:290-296`) and the iOS app decodes exactly those five (`PoC-woundscan/iOS/AlbaceteMedDev/Sources/Networking/ScanAPIClient.swift:35-49`).

**The original engine has volume functions, but no LiDAR data reaches them.**

- `compute_volume` integrates a depth map $d(x,y) \ge 0$, given on a regular grid in centimetres, with composite Simpson's rule along both axes (`woundscan-engine/src/woundscan/geometry/volume.py:18-77`, Simpson at `:74-76`). The engine's own tests hold it within 2 % of analytic hemispheres and 1 % of cones and paraboloids (`woundscan-engine/tests/regulatory/test_synthetic_accuracy.py:33-61`). It is a sound integrator of whatever depth field it is given.
- `compute_volume_with_uncertainty` draws depth fields and clips every sample at zero before integrating (`woundscan-engine/src/woundscan/geometry/uncertainty.py:172-173`, called with `enforce_nonneg=True` at `:227`). Clipping replaces every negative sample with zero, which can only raise the integral, so the Monte Carlo mean drifts upwards, most of all for shallow wounds and near the rim, where the depth is close to zero.
- `run_measurement_pipeline` builds its grid from the clinician's traced boundary and fuses the probe depths with 200 "camera anchors" made by `_synthetic_camera_anchors`, whose depths are all zero (`woundscan-engine/src/woundscan/api/pipeline.py:170-191`, the zeros at `:189`, the call at `:237`). The fused depth is clipped at zero (`:265`) and integrated (`:282`). The result is a blend of probe readings and placeholder zeros, not a LiDAR measurement. HANDOFF.md works through the engine's own integration-test bowl: it reports 2.01 cm³ for a bowl whose analytic volume is 6.28 cm³, 68 % low (`HANDOFF.md:899`), and still grades the measurement A (`HANDOFF.md:4818`).

**The PoC has every step except the integral.** It registers LiDAR depth onto the image, segments the wound, builds a 20 mm peri-wound ring, fits a skin plane to the ring, and computes every pixel's recess below that plane and its footprint on it (`woundlib/geometry.py:160-200`). A volume is one more sum over the wound pixels ([§4.5](#45-volume-definitions)). `volume_lab` hands you those arrays in one object and scores the sum.

---

## 2. The data you have

### 2.1 The capture bundle

A scan is a burst of 5 frames (`PoC-woundscan/iOS/AlbaceteMedDev/Sources/Constants/AppConstants.swift:30`), each uploaded as five files (`AppConstants.swift:36-42`). Paths below are under `PoC-woundscan/iOS/AlbaceteMedDev/Sources/`.

| File | Content | Made at |
|------|---------|---------|
| `frame_i_rgb.jpg` | RGB image in the sensor's landscape orientation, JPEG quality 0.92 | `Capture/CaptureViewModel.swift:189` |
| `frame_i_depth.bin` | ARKit `sceneDepth.depthMap`: float32, little-endian, metres, row-major, a raw copy of the pixel buffer | `Capture/ARLiDARCaptureSession.swift:148`, `:183-192` |
| `frame_i_confidence.bin` | uint8 per depth sample, 0 to 2 (higher is more reliable) | `ARLiDARCaptureSession.swift:149`, `:195-205`; `Docs/TECHNICAL_DOCUMENTATION.md:563` |
| `frame_i_intrinsics.json` | `fx, fy, cx, cy` (pixels) and `width, height`, **of the RGB image** | `ARLiDARCaptureSession.swift:152-161` |
| `frame_i_metadata.json` | `frameIndex, timestamp, capturedAt, deviceOrientation` | `ARLiDARCaptureSession.swift:164-170` |

There is no camera pose in the bundle. The session also turns on `smoothedSceneDepth` (`ARLiDARCaptureSession.swift:71`), but only `sceneDepth` is uploaded (`:144-148`).

### 2.2 Grid sizes, units and range

- The depth grid is 256×192 for 4:3 video formats and 256×144 for 16:9 ones. `imaging.decode_depth` infers which from the byte count and the RGB aspect ratio (`woundlib/imaging.py:5-8`, `:25-52`). The app asks ARKit for a 1920-px-wide format (`ARLiDARCaptureSession.swift:220-225`); its comment names 1920×1440, which is 4:3, hence 256×192. `tests/synthetic.py` renders the 16:9 case: 3840×2160 RGB with 256×144 depth (`PoC-woundscan/Backend/tests/synthetic.py:27-28`).
- Depth is in metres in the files. The pipeline keeps 0.05 m to 3.0 m (`woundlib/steps.py:20`, `:82`). From back-projection on, every length is in millimetres (`woundlib/imaging.py:156`).
- Confidence: the pipeline keeps samples with confidence 1 or more when that leaves more than half of the valid samples (`woundlib/steps.py:82-85`).

### 2.3 Intrinsics and how they are rescaled

`intrinsics.json` describes the full-resolution RGB image, not the depth map. Both cover the same field of view (`woundlib/imaging.py:5-9`), so the intrinsics for any $w \times h$ grid are the RGB ones scaled with pixel-centre alignment (`imaging.scale_intrinsics`, `woundlib/imaging.py:139-148`):

$$
s_x = \frac{w}{W},\quad s_y = \frac{h}{H},\qquad
f_x' = f_x\,s_x,\quad f_y' = f_y\,s_y,\qquad
c_x' = \left(c_x + \tfrac{1}{2}\right)s_x - \tfrac{1}{2},\quad
c_y' = \left(c_y + \tfrac{1}{2}\right)s_y - \tfrac{1}{2}
$$

where $W \times H$ is the RGB size. The pipeline measures on an **analysis grid**: the RGB frame scaled to a 1024-px long side (`woundlib/imaging.py:20`, `:61-63`), so 1024×768 for 1920×1440 and 1024×576 for 3840×2160, with the depth resampled onto it.

### 2.4 Camera axes

The pipeline's camera frame is x right, y down, z forward, the OpenCV convention (`woundlib/imaging.py:151-159`, `woundlib/geometry.py:3-6`). ARKit's own camera space is x right, y up, z towards the viewer. No ARKit transform is uploaded today; if you add poses, flip y and z before you mix them with these points.

### 2.5 How large one LiDAR pixel is on the skin

On a surface facing the camera a depth pixel covers $z / f_{x,\text{depth}}$. `tests/synthetic.py` uses $f_x = 2722.7$ px at 3840 px wide (`tests/synthetic.py:29`): a 70.4° horizontal field of view and $f_{x,\text{depth}} = 181.51$ px on the 256-px grid [C1].

| Camera distance | One LiDAR pixel | One analysis pixel | LiDAR samples on a 30 mm round wound | on phantom P5 (24×16 mm) |
|----------------:|----------------:|-------------------:|-------------------------------------:|-------------------------:|
| 150 mm | 0.83 mm | 0.207 mm | 1035 | 442 |
| 200 mm | 1.10 mm | 0.275 mm | 582 | 248 |
| 250 mm | 1.38 mm | 0.344 mm | 373 | 159 |
| 300 mm | 1.65 mm | 0.413 mm | 259 | 110 |
| 400 mm | 2.20 mm | 0.551 mm | 146 | 62 |

For your own device, read $f_x$ and `width` from `intrinsics.json`: one LiDAR pixel is $z \cdot W / (256\, f_x)$ mm. The analysis grid is four times finer than the LiDAR grid in each direction, so neighbouring analysis pixels are not independent measurements.

### 2.6 What the pipeline keeps

PREPROCESS keeps one frame: the one with the highest $0.7 \times$ (relative sharpness) $+ 0.3 \times$ (valid-depth fraction in the image centre), among frames with at least 30 % valid centre depth (`woundlib/steps.py:68-76`). The other four only take part in that choice (`Docs/TECHNICAL_DOCUMENTATION.md:1124`). In the current app the frames are about 2.5 s apart (`Docs/TECHNICAL_DOCUMENTATION.md:1153`) and no pose is stored, so a multi-frame method must register the frames itself, for example by ICP on the depth. `volume_lab.load_frames` decodes all five frames exactly as PREPROCESS does.

On the kept frame, PREPROCESS applies in order (`woundlib/steps.py:82-93`):

1. the confidence filter above;
2. a 3×3 median that ignores invalid samples (`woundlib/imaging.py:83-92`);
3. diffusion in-painting of the remaining holes, 96 iterations (`woundlib/imaging.py:95-110`);
4. bilinear resampling onto the analysis grid (`woundlib/imaging.py:113-129`), with the validity mask resampled by nearest neighbour.

So `valid` in `preprocess.npz` means "had a LiDAR sample after the median"; every other pixel carries in-painted depth. Step 2 has a measurable cost on curved wound beds ([§6.3](#63-depth-noise)).

---

## 3. What the pipeline already computes, and how to load it

Each run leaves its intermediates in the state bucket under `work/<scanId>/` and its numbers in the assets bucket under `processed/<scanId>/` (`woundlib/s3io.py:6-13`). `volume_lab.load_scan` reads them into a `Scan`:

```python
from volume_lab import load_scan, formulas

scan = load_scan("OUT")                       # a tests/local_run.py or tests/replay_local.py output
                                              # (OUT holding several scans: load_scan("OUT", "<scanId>"))
print(scan.check_against_pipeline())          # our numbers vs measurements.json
print(formulas.frustum(scan), formulas.curved_lid(scan))
```

On the P4 run of [R1], `check_against_pipeline()` returns [C2]:

```text
{'depth_mm': (11.8, 11.8, True), 'bed_area_cm2': (18.91, 18.91, True),
 'peri_wound_area_cm2': (37.75, 37.75, True), 'max_recess_mm': (12.1, 12.1, True),
 'mean_recess_mm': (5.7, 5.7, True)}
```

Every bench run makes the same check: it held on 8 of 8 runs in [R1] and 40 of 40 in [R4]. The arrays are on the analysis grid (h rows, w columns):

| `Scan` attribute | Shape, type | Units | Meaning | Comes from |
|------------------|-------------|-------|---------|------------|
| `K`, `fx`, `fy`, `cx`, `cy`, `w`, `h` | dict, floats | px | intrinsics and size of the analysis grid | `preprocess.npz` (`woundlib/steps.py:104-106`) |
| `depth_m` | (h, w) float32 | m | registered depth, in-painted where invalid | `preprocess.npz` |
| `valid` | (h, w) bool | | depth came from LiDAR samples | `preprocess.npz` |
| `points_mm` | (h, w, 3) float32 | mm | camera-frame points (x right, y down, z forward) | `imaging.backproject` |
| `wound`, `ring` | (h, w) bool | | wound mask; 20 mm peri-wound ring | `segment.npz` (`woundlib/steps.py:208-210`) |
| `plane_n`, `plane_d` | (3,), float | 1, mm | skin plane n·x = d, n towards the camera | `geometry.npz` (`woundlib/steps.py:297`) |
| `e1`, `e2`, `centroid_mm` | (3,) each | 1, mm | in-plane axes (e1 along the length) and the wound centroid on the plane | `geometry.npz` |
| `height_mm` | (h, w) float64 | mm | signed distance to the plane, positive towards the camera | n·X − d, as `woundlib/geometry.py:172` |
| `recess_mm` | (h, w) float64 | mm | −height, positive inside the wound | |
| `area_on_plane_mm2` | (h, w) float64 | mm² | each pixel's footprint on the plane | `geometry.pixel_areas_on_plane` |
| `z_plane_mm` | (h, w) float64 | mm | camera depth where each pixel's ray meets the plane | `geometry.ray_plane_points` |
| `depth_mm`, `depth_p99_mm` | floats | mm | reported depth (99th percentile, rounded to 0.1 mm), and unrounded | `woundlib/geometry.py:177` |
| `bed_area_mm2` | float | mm² | sum of the wound pixels' footprints | `woundlib/geometry.py:199-200` |
| `length_mm`, `width_mm`, `reported`, `quality`, `measurements` | floats, dicts | | the pipeline's numbers and quality block | `measurements.json` |
| `best_frame`, `segmentation_method` | int, str | | frame measured; `sam_vit_b_located`, `sam_vit_b` or `depth_fallback` | `preprocess.json`, `segment.json` |
| `frames_dir` | str or None | | where `load_scan` found the raw frames, if anywhere (`frames()`, `load_frames`) | |

Methods return new scans: `with_plane(n, d)`, `with_lid_offset(delta_mm)`, `scaled(k)`, `cropped()` (a smaller scan around the wound and ring, same per-pixel values) and `replace(...)`; `ray_dirs(mask)` and `plane_coords(points)` give rays and in-plane coordinates; `frames()` loads the raw frames ([§8](#8-adding-and-testing-your-own-formula)).

`with_lid_offset(delta_mm)` puts the lid `delta_mm` above the fitted plane, towards the camera. It **sets** `lid_offset_mm`, it does not add to an offset the scan already carries: `scan.with_lid_offset(0.1).with_lid_offset(0.1).lid_offset_mm` is 0.1, and `with_lid_offset(0.0)` gives back the fitted plane. `plane_d` and every derived array (`height_mm`, `recess_mm`, `z_plane_mm`, `area_on_plane_mm2`) already include the offset, and `fit_lid` adds it to a curved lid (`PoC-woundscan/Backend/volume_lab/scan.py:252-265`).

**A real scan.** Copy one scan into a directory `DIR`: its intermediates from the state bucket, its measurements from the assets bucket and, for a multi-frame formula, its raw frames from the assets bucket into `DIR/frames/` (the bucket names are in `Docs/TECHNICAL_DOCUMENTATION.md:168-169`):

```bash
aws s3 sync s3://<state-bucket>/work/<scanId>/ DIR/
aws s3 cp s3://<assets-bucket>/processed/<scanId>/measurements.json DIR/
aws s3 sync s3://<assets-bucket>/scans/<scanId>/frames/ DIR/frames/
```

Then call `load_scan(DIR)`, or score it straight away with `python -m volume_lab.bench --scan DIR`. Both also accept a copy that keeps the bucket layout (`DIR/work/<scanId>/` with `DIR/processed/<scanId>/measurements.json`), the fiducial tool's download (`DIR/<scanId>/`, `tests/fiducial_scale_check.py:42-58`) and a `tests/local_run.py` or `tests/replay_local.py` output, and find the scan id themselves; when `DIR` holds several scans they ask for it (`load_scan(DIR, "<scanId>")`, `--scan-id <scanId>`). If `geometry.npz` is missing (the fiducial tool does not fetch it), `load_scan` refits the plane with `geometry.measure`, which is deterministic (fixed RANSAC seed, `woundlib/geometry.py:18`).

---

## 4. The geometry, step by step

### 4.1 Back-projection

For analysis pixel $(u, v)$ with depth $z$ in millimetres:

$$
\mathbf{r}(u,v) = \left(\frac{u - c_x}{f_x},\ \frac{v - c_y}{f_y},\ 1\right),\qquad
\mathbf{X}(u,v) = z\,\mathbf{r}(u,v)
$$

$\mathbf{r}$ is the pixel's viewing ray scaled so that its z component is 1, and $z$ is the distance along the optical axis, not along the ray (`woundlib/imaging.py:151-159`).

### 4.2 The skin reference: the lid

A wound's volume is the volume between a **lid**, the skin as it would be without the wound, and the wound bed. The pipeline's lid is the plane $\mathbf{n}\cdot\mathbf{x} = d$ with $\lVert\mathbf{n}\rVert = 1$ and $n_z < 0$, so the normal points at the camera. It is fitted to the valid points of the peri-wound ring by RANSAC (300 iterations, 1.5 mm inlier band) and then least squares (SVD) on the inliers (`woundlib/geometry.py:18-56`, `:160-170`). The ring is every pixel outside the wound within 20 mm (3D distance) of its boundary (`woundlib/geometry.py:98-126`, built at `woundlib/steps.py:208`). With fewer than 50 valid ring points a 40-px annulus is used instead (`woundlib/geometry.py:165-169`).

### 4.3 Signed height and recess

$$
h = \mathbf{n}\cdot\mathbf{X} - d,\qquad r = -h
$$

(`woundlib/geometry.py:172`): $h > 0$ above the skin, $r > 0$ inside the wound. A pixel's ray meets the plane at depth

$$
z_0 = \frac{d}{\mathbf{n}\cdot\mathbf{r}}
$$

(`geometry.ray_plane_points`, `woundlib/geometry.py:71-81`). Because $\mathbf{n}\cdot\mathbf{r} < 0$, the recess of a pixel measured at depth $z_1$ is the depth difference scaled by $\lvert\mathbf{n}\cdot\mathbf{r}\rvert$, which is $\lvert\mathbf{r}\rvert$ times the cosine of the ray's angle to the normal and can be a little above or below 1 (between 0.948 and 1.005 over the wounds of [R1] [C2]):

$$
r = (z_1 - z_0)\,\lvert\mathbf{n}\cdot\mathbf{r}\rvert
$$

This matches the pipeline's recess to within $4\times10^{-7}$ mm on the ellipse scene [C2]. Since $z_0\,\lvert\mathbf{n}\cdot\mathbf{r}\rvert = \lvert d\rvert$, the camera's distance from the plane, a pixel's relative recess is $\Delta/z_0 = r/\lvert d\rvert$ with $\Delta = z_1 - z_0$.

### 4.4 Footprint area on the plane

The pipeline differentiates the ray-plane intersection numerically (`geometry.pixel_areas_on_plane`, `woundlib/geometry.py:84-93`). The closed form is

$$
A = \frac{z_0^2}{f_x\,f_y\,\lvert\mathbf{n}\cdot\mathbf{r}\rvert}
$$

which matches the pipeline's areas within 0.02 % [C2]. The bed area is the sum of $A$ over the wound (`woundlib/geometry.py:199-200`).

### 4.5 Volume definitions

**Column sum** (`formulas.column_sum`). Treat each wound pixel as a prism standing on the plane:

$$
V_{\mathrm{col}} = \sum_{i \in \mathrm{wound}} r_i A_i = \frac{1}{f_x f_y} \sum_i z_{0,i}^2\,\left(z_{1,i} - z_{0,i}\right)
$$

The obliquity cancels: each pixel contributes its plane depth squared times its depth difference.

**Exact ray frustum** (`formulas.frustum`). A pixel sees a pyramid from the camera centre whose cross-section at depth $z$ is $z^2 / (f_x f_y)$. The volume between the plane and the measured surface inside that pyramid is

$$
V_{\mathrm{fr}} = \sum_{i \in \mathrm{wound}} \int_{z_{0,i}}^{z_{1,i}} \frac{z^2}{f_x f_y}\,dz
= \sum_i \frac{z_{1,i}^3 - z_{0,i}^3}{3\,f_x f_y}
$$

It is exact for one depth per pixel, and it needs nothing from the plane but $z_0$.

**How the two relate.** Per pixel, with $\Delta = z_1 - z_0$:

$$
\frac{V_{\mathrm{fr},i}}{V_{\mathrm{col},i}} = 1 + \frac{\Delta_i}{z_{0,i}} + \frac{\Delta_i^2}{3\,z_{0,i}^2}
$$

The column sum ignores that the rays spread out with depth. To first order $V_{\mathrm{fr}} = V_{\mathrm{col}}\,(1 + x)$, with $x$ the recess-weighted mean of $\Delta/z_0 = r/\lvert d\rvert$ ([§4.3](#43-signed-height-and-recess)), so the column sum is low by $x/(1+x)$; $x = \tfrac{2}{3}D/\lvert d\rvert$ for a paraboloid of depth $D$ and $\tfrac{3}{4}R/\lvert d\rvert$ for a hemisphere of radius $R$. That predicts 1.32 % for the round preset ($\lvert d\rvert$ = 200 mm), and 3.88 % for P4 and 5.37 % for P1 ($\lvert d\rvert = 200\cos 8° = 198.05$ mm) [C1]; noise-free, the bench finds the column sum below the frustum by 1.30, 3.82 and 5.26 percentage points on those scenes [R2]. The column sum is exact only for an orthographic camera.

**Curved lid** (`formulas.curved_lid`). Replace $z_0$ by $z_{\mathrm{lid}}$, the depth at which the ray meets a curved lid:

$$
V_{\mathrm{lid}} = \sum_i \frac{z_{1,i}^3 - z_{\mathrm{lid},i}^3}{3\,f_x f_y}
$$

`curved_lid` fits a quadratic height over the plane's own coordinates, $L(u,v) = c_0 + c_1 u + c_2 v + c_3 u^2 + c_4 uv + c_5 v^2$, to the ring by Tukey-biweight iteratively reweighted least squares, and solves $\mathbf{n}\cdot(z\,\mathbf{r}) - d = L(u(z), v(z))$ for $z$ by Newton's method ([§5](#5-choosing-the-lid)).

**Divergence theorem, for fused meshes.** If several views are fused into a closed, outward-oriented triangle mesh of the cavity (the bed, closed by the lid over the opening), its volume is

$$
V = \frac{1}{3}\oint_{\partial\Omega} \mathbf{x}\cdot\mathbf{n}\,dA = \frac{1}{6}\sum_{\mathrm{triangles}} \mathbf{a}\cdot(\mathbf{b}\times\mathbf{c})
$$

with $\mathbf{a}, \mathbf{b}, \mathbf{c}$ the vertices of each triangle in order. You need it when the bed is not a height field seen from one viewpoint: undermining and overhanging walls. The frustum sum is the special case of a mesh made of the pixels' pyramids seen from a single camera.

**When each is right.**

| Formula | Right when | Wrong when |
|---------|------------|------------|
| column sum | the camera is far away compared with the depth (orthographic) | close range or deep wounds: low by about Δ/z |
| frustum | one view sees the whole bed, and the skin around it is flat | curved skin (with a plane lid), walls that hide part of the bed, undermining |
| curved lid | the skin under the wound continues smoothly from the ring | folds and ridges, or a ring that does not surround the wound |
| mesh (divergence theorem) | several registered views and a closed mesh | one view only (it reduces to the frustum) |

**The engine's Simpson integrator.** `compute_volume` assumes an orthographic depth field on a regular grid in the wound's own plane (`woundscan-engine/src/woundscan/geometry/volume.py:24-47`). To feed it LiDAR you would first resample the recess onto such a grid, which adds an interpolation step and still leaves the rim (where the mask cuts grid cells) and every data error in [§6](#6-the-error-budget). The integration rule is not what limits accuracy: a frustum sum over 0.1 mm virtual pixels already agrees with the closed-form volume of the synthetic scenes to 0.0002 % [C4]. Spend your effort on the lid and the data.

---

## 5. Choosing the lid

### 5.1 Why the lid dominates

Raising the lid by $\delta$ along its normal changes the frustum volume by the bed area times $\delta$:

$$
\frac{\partial V_{\mathrm{fr}}}{\partial \delta} = A_{\mathrm{bed}}
$$

The bench confirms it: the slope of $V$ over lid offsets from −0.2 to +0.2 mm, divided by the bed area, is 1.000 for `frustum` on all eight default scenes, and for `curved_lid` 1.000 on seven and 0.989 on P9 [R3]. The column sum gives 0.906 to 0.988 because its footprints shrink as the lid rises. So a 0.1 mm lid error is large on shallow wounds [C3]:

| Scene | Bed area | Truth | 0.1 mm of lid error |
|-------|---------:|------:|--------------------:|
| P5 (paraboloid 24×16×4 mm) | 304 mm² | 603 mm³ | 5.0 % |
| round-30x30x4 | 710 mm² | 1433 mm³ | 5.0 % |
| long-60x20x3 | 950 mm² | 1425 mm³ | 6.7 % |
| P4 (paraboloid 60×40×12 mm) | 1891 mm² | 11310 mm³ | 1.7 % |
| P1 (hemisphere, R 15 mm) | 711 mm² | 7069 mm³ | 1.0 % |

The relative error is the lid error divided by the mean depth $V / A$ (1.5 mm for long-60x20x3, 9.9 mm for P1 [C3]). No integration rule recovers from a wrong lid.

### 5.2 Plane or curved lid

On flat skin they agree: noise-free, P4 gives −0.42 % with the plane and −0.25 % with the curved lid [R2]. On the curved-limb phantom P9, a paraboloid cut into a 60 mm-radius cylinder with its depth measured from the local skin (`docs/phantoms/make_phantoms_step.py:202-250`), the plane is badly wrong:

| P9 (signed error) | noise-free [R2] | 0.4 mm noise [R1] | 0.4 mm noise, 5 seeds [R4] |
|-------------------|----------------:|------------------:|---------------------------:|
| `frustum` (RANSAC plane) | +48.39 % | +39.27 % | +51.77 % (sd 13.82) |
| `curved_lid` (quadratic) | −2.28 % | −1.95 % | −2.67 % (sd 1.02) |

On curved skin the plane is not merely biased, it is unstable. Fitted by IRLS instead of RANSAC, the same ring gives −59.33 % [S1]. With no noise at all, the five seeds' different random dropouts move it by sd 10.97 % [R4]. A 3 % scale change moves its volume 10 % further than $k^3$ predicts ($V(0.97)/V(1)/0.97^3 = 0.897$ [R3]). The pipeline's own quality block shows the misfit: `plane_rmse_mm` is 8.09 on P9 against 0.14 to 0.19 on P1 and P5 [C3].

### 5.3 Degree, ring width and the band next to the rim

[S1] varies the lid on the P9 twin (signed % error vs truth):

| Lid | ring 20 mm | ring 20 mm, 2 mm rim gap | ring 10 mm | ring 10 mm, 2 mm rim gap |
|-----|-----------:|-------------------------:|-----------:|-------------------------:|
| noise-free, degree 1 | −59.33 | −63.05 | −40.78 | −44.36 |
| noise-free, degree 2 | −2.28 | −2.11 | −3.63 | −3.44 |
| noise-free, degree 3 | −0.20 | +0.34 | −1.08 | +0.22 |
| noise-free, degree 4 | −0.21 | +0.00 | −0.63 | −0.01 |
| 0.4 mm noise, degree 2 | −1.95 | −1.51 | −3.64 | −2.78 |
| 0.4 mm noise, degree 3 | +0.69 | +1.52 | −1.25 | +0.62 |
| 0.4 mm noise, degree 4 | −2.37 | −0.67 | −4.26 | +6.38 |

What this shows:

- A quadratic is the second-order description of any smooth surface, and it removes almost all of P9's error. Higher degrees fit the cylinder better on clean data but start to fit noise: degree 4 swings between −4.26 % and +6.38 % with 0.4 mm noise.
- A wider ring constrains the lid better: 20 mm beats 10 mm here. On a limb, the ring must still lie on the same smooth surface.
- Leaving out the band next to the wound edge (`rim_gap_mm`) protects the fit from wound wall that the mask left in the ring ([§10](#10-pitfalls-checklist)).
- The example formula of [§8](#8-adding-and-testing-your-own-formula), a degree-4 lid with a 2 mm rim gap, is the most accurate on the three synthetic presets (−0.04 % to −0.19 %) and the least accurate on the small P5 (−6.85 %) [R7]. Test every lid on small and large wounds.

### 5.4 Robust fitting, and the printed blocks

Fit the lid robustly. The printed phantoms are 80 mm blocks (`docs/phantoms/make_phantoms_step.py:23`). For P4 and P9 the 20 mm ring runs past the block's edge (opening half-lengths of 30 and 25 mm plus 20 mm, against 40 mm [C3]) and picks up the table below. The twins reproduce this, and the pipeline reports `ring_coverage` 0.82 on both [C3]. RANSAC (plane) and Tukey IRLS (curved lid) reject those points; a plain least-squares fit would not.

---

## 6. The error budget

### 6.1 Scale

If the LiDAR depth is off by a factor $k$, every back-projected coordinate scales by $k$ (`woundlib/imaging.py:156-158`), so every geometric volume scales by $k^3$:

$$
V(k) = k^3\,V,\qquad \frac{\delta V}{V} \approx 3\,\delta k
$$

A 1 % scale error is a 3 % volume error. End to end through the pipeline, $V(k)/V(1)/k^3$ for `frustum` is 0.9996 to 1.0005 at $k$ = 0.97 and 1.03 on the seven flat scenes [R3]. The pipeline applies no scale correction (`Docs/TECHNICAL_DOCUMENTATION.md:1122`); `PoC-woundscan/Backend/tests/fiducial_scale_check.py` measures the scale ratio on the W-series plates (its `lidarScaleRatio`, `fiducial_scale_check.py:257`). Measure your device's $k$ before you trust any volume, and pass its spread to `with_uncertainty(..., sigma_k=...)`.

### 6.2 Lid offset

$\delta V \approx A_{\mathrm{bed}}\,\delta$; for the frustum it holds to three decimals [R3] ([§5.1](#51-why-the-lid-dominates)).

### 6.3 Depth noise

Noise has a random part and, through the pipeline's pre-processing, a systematic part. [R4] repeats every scene with five seeds at four noise levels (signed error of `frustum`, mean and sd over the seeds, in %):

| Scene | noise 0 | 0.25 mm | 0.5 mm | 1.0 mm |
|-------|--------:|--------:|-------:|-------:|
| ellipse-42x29x6 | −0.61 (0.06) | −0.88 (0.15) | −0.79 (0.43) | −0.60 (1.11) |
| round-30x30x4 | −0.65 (0.12) | −0.70 (0.36) | −0.42 (0.75) | −0.08 (2.02) |
| long-60x20x3 | −0.76 (0.11) | −1.63 (0.50) | −2.12 (0.87) | −1.88 (1.87) |
| P1 | −0.89 (0.10) | −1.10 (0.11) | −1.23 (0.26) | −1.36 (0.50) |
| P3 | −0.51 (0.03) | −0.78 (0.28) | −0.65 (0.59) | −0.69 (1.36) |
| P4 | −0.38 (0.03) | −0.61 (0.20) | −0.68 (0.39) | −0.85 (0.76) |
| P5 | −1.38 (0.27) | −2.07 (0.89) | −2.03 (1.83) | −1.45 (3.29) |

- **Random.** The spread grows with the noise and shrinks with the number of LiDAR samples on the wound: at 1 mm it is 0.50 % on the 711 mm² P1 bed and 3.29 % on the 304 mm² P5 bed.
- **Systematic.** The mean drifts low on the gently curved floors (long-60x20x3, P5). [S2] rebuilds the registered depth from the raw frames, exactly as PREPROCESS does but with and without its 3×3 median (mean and sd over five seeds):

  | Scene | noise | pipeline (median) | no median | 5 frames averaged, no median |
  |-------|------:|------------------:|----------:|------------------------------:|
  | P5 | 0 | −1.44 | −0.54 | −0.53 |
  | P5 | 0.5 mm | −2.03 (1.83) | −0.48 (1.97) | +0.07 (1.50) |
  | long-60x20x3 | 0.5 mm | −2.12 (0.87) | −0.45 (0.92) | −0.91 (0.59) |
  | ellipse-42x29x6 | 0.5 mm | −0.79 (0.43) | +0.02 (0.61) | −0.16 (0.43) |

  Without the median the bias is gone within the scatter. The likely mechanism: on a bowl-shaped floor most of a sample's eight neighbours lie on the shallow side of its curvature, so the 3×3 median sits slightly above the centre sample all over the floor, even without noise (about 0.03 mm on average over the noise-free P5 floor, from about 0.01 mm in the shallow band next to the rim to about 0.04 mm deeper down [S2]: −1.44 % with the median, −0.54 % without); noise makes the shift larger. A volume formula should take depth before the median, or correct for it. Averaging frames reduces the scatter (the twins' five frames share one pose; real frames would need registering, [§2.6](#26-what-the-pipeline-keeps)).

### 6.4 Resolution and steep walls

Noise-free, `frustum` is within −0.42 % to −1.44 % of the truth on the seven flat scenes at their default distances [R2]. Closer is better: on the four flat twins (P1, P3, P4, P5), `frustum` errors are −0.21 % to −0.86 % at 150 mm and −0.73 % to −4.05 % at 300 mm (P5 is the −4.05 %) [R6]. Bilinear upsampling smears a steep wall over about one LiDAR pixel. P1, a hemisphere whose wall is vertical at the rim, gives −0.99 % noise-free [R2], and the camera itself sees almost all of it: the visible volume from the default 8° tilt is 7068.0 of 7068.6 mm³, but at 20° tilt 0.79 % of the cavity is hidden behind its own rim [C4].

### 6.5 Invalid pixels

[R4] also punches a contiguous invalid hole into the centre of every wound, in all five frames (the specular-glare case). `frustum` keeps the pipeline's in-painted depth there; `frustum_valid_only` drops those pixels. Mean signed error over five seeds, in %:

| Scene | no hole | hole r = 2.5 mm: in-painted / dropped | hole r = 5 mm: in-painted / dropped |
|-------|--------:|--------------------------------------:|------------------------------------:|
| ellipse-42x29x6 | −0.83 | −0.86 / −1.16 | −2.04 / −8.90 |
| round-30x30x4 | −0.50 | −0.65 / −1.68 | −2.03 / −11.92 |
| P1 | −1.18 | −1.26 / −2.08 | −2.11 / −10.32 |
| P4 | −0.66 | −0.69 / −1.10 | −1.02 / −5.16 |
| P5 | −2.11 | −3.28 / −5.58 | −13.64 / −31.50 |

Keep in-painted depth rather than dropping it. Diffusion in-painting still flattens the bottom of a hole, so a large hole at the deepest point loses volume (on P5 the 5 mm hole covers the deepest part of a 24×16 mm opening). Flag scans whose `wound_valid_fraction` (in the quality block) is low.

### 6.6 The segmentation outline

The volume is integrated over the mask, so a mask that is too small loses the rim and one that is too large adds ring. The PoC's depth fallback runs when the SAM endpoint is not configured, still fails on its last retry, or returns no plausible mask for its centre prompt (`woundlib/steps.py:166-195`). It keeps pixels recessed more than 1.2 mm below a plane fitted to an annulus around the prompt, which is the frame centre when no endpoint is configured (`woundlib/segmentation.py:419-445`, threshold at `:440`). On a paraboloid of depth $D$, a cut at recess $t$ keeps the area fraction $1 - t/D$ and loses the volume fraction $(t/D)^2$. [S3] runs the pipeline with SAM off on the ellipse preset:

| Depth $D$ | Bed area (true opening 953 mm²) | `frustum` error | $(t/D)^2$ |
|----------:|--------------------------------:|----------------:|----------:|
| 6.2 mm | 768 mm² | −5.5 % | 3.7 % |
| 4.0 mm | 665 mm² | −11.9 % | 9.0 % |
| 3.0 mm | 564 mm² | −20.5 % | 16.0 % |

The errors exceed $(t/D)^2$ because the 20 mm ring now starts inside the cavity: 6 % to 11 % of its pixels are cavity wall, which pulls the fitted plane 0.04 to 0.08 mm below the skin. Against the true skin plane the same masks lose 4.5 %, 9.8 % and 17.2 % [S3] (see "a ring that touches the wound rim" in [§10](#10-pitfalls-checklist)). Shallow wounds lose most. Report `segmentation_method` with every volume.

### 6.7 Percentiles versus the maximum

`depth_mm` is the 99th-percentile recess of the valid wound pixels, rounded to 0.1 mm (`woundlib/geometry.py:177`, `:229`). Noise-free it reads 14.8, 11.8 and 3.9 mm on P1, P4 and P5, whose true maximum depths are 15, 12 and 4 mm [C3]. The maximum would be right for a perfect surface but takes the worst noise sample. Formulas built on $L \times W \times D$ inherit that choice and add a shape assumption: noise-free, Kundin's $0.327\,LWD$ is 17.5 % to 19.6 % low on the paraboloids on flat skin and 38.2 % low on the hemisphere, and the half-ellipsoid $(\pi/6)\,LWD$ is 28.7 % to 32.1 % high on those paraboloids, 1.0 % low on the hemisphere and 76.4 % high on the cone [R2]. Integration needs neither a shape factor nor a depth percentile.

### 6.8 Undermining

One camera cannot see under the wound edge. P10 has a hidden pocket: with lid L1 seated its cavity is 16436.8 mm³, of which 9651.0 mm³ (58.7 %) is out of sight (`docs/phantoms/truth_step.json`, P10 `with_lid`; [C3]). The lifelike W4 hides 1038.9 mm³, 13.7 % of its 7586.8 mm³ total (`docs/phantoms/truth_lifelike.json`, W4 `undermining`; [C3]). Single-view formulas measure the visible part only. The W-series truth `volume_mm3` is that visible part; `total_volume_mm3` adds the pocket. `volume_lab` has no P10 twin for this reason. Undermining needs a probe or a multi-view mesh ([§4.5](#45-volume-definitions)).

### 6.9 Summary

| Source | Effect on volume | Size on the bench |
|--------|------------------|-------------------|
| LiDAR scale $k$ | × $k^3$ | 3 % per 1 % of scale; exact to 0.05 % end to end [R3] |
| Lid offset $\delta$ | $+A_{\mathrm{bed}}\,\delta$ | 1.0 % to 6.7 % per 0.1 mm [C3] |
| Plane lid on curved skin (P9) | any sign | +39 % to +52 %; curved lid −2 % to −3 % [R1, R2, R4] |
| Column sum instead of frustum | low by about Δ/z | 0.7 to 5.3 points on the flat scenes, 7.0 on P9 [R2] |
| Noise with the 3×3 median, curved floors | low | up to about 2 % at 0.5 mm [R4, S2] |
| Resolution (distance) | low | `frustum` −0.2 % to −0.9 % at 150 mm, to −4.1 % at 300 mm [R6] |
| Glare hole, r = 5 mm | low | −1 % to −4 % in-painted (P5 −13.6 %); −5 % to −12 % dropped (P5 −31.5 %) [R4] |
| Depth-fallback outline | low | −5.5 % to −20.5 % [S3] |
| Undermining | low | 13.7 % (W4) to 58.7 % (P10) hidden [C3] |

`with_uncertainty` draws raw LiDAR noise through the pipeline's own 3×3 median and upsampling, and refits the lid to Poisson(1)-weighted blocks of 6×6 LiDAR pixels, so its spread from noise and lid matches that of replicate scans: a test holds it within a factor 0.7 to 1.4 of the spread of 60 re-noised P4 scans (`PoC-woundscan/Backend/tests/test_volume_lab.py:267-285`). Its Monte Carlo interval covers only the random sources (scale, lid sampling, noise), not the systematic errors above. On the bench scenes the LiDAR scale is exact (k = 1), so the placeholder 1 % scale spread (about ±5.9 % at 95 %) is what makes the interval hold the truth on 15 of 16 scene-formula pairs in [R5]. With `--sigma-k 0`, the truth for these scenes, it holds on 9 of 16 [R8]: the formulas' biases (−0.4 % to −5.4 %, and +39 % for the plane lid on P9 [R1]) are larger than their random spread. Report the formula's bench bias with its interval, or widen the interval by it.

---

## 7. Validating a formula

### 7.1 On synthetic scenes and digital twins

`python -m volume_lab.bench` renders each scene as a real 25-file capture bundle, runs PREPROCESS, SEGMENT, COMPUTE and GENERATE_DIAGRAMS on it with `tests/local_run.py` (directory-backed S3, no narration, no AWS) and scores every formula. Two scene families:

- **synthetic**: the PoC's own presets, rendered by `tests/synthetic.make_bundle` (`tests/synthetic.py:72-112`, presets `:115-120`). That renderer moves the floor along the viewing rays (`tests/synthetic.py:66-68`), so the rendered solid is slightly larger than $\pi abD/2$:

  $$
  V = \pi a b\left(\frac{D}{2} + \frac{D^2}{3\lvert d\rvert} + \frac{D^3}{12\lvert d\rvert^2}\right),\qquad \lvert d\rvert = \text{distance}\cdot\cos(\text{tilt})
  $$

  For the ellipse preset that is 3012.27 mm³ against 2955.8 mm³ for $\pi abD/2$; a frustum ray-cast over 0.1 mm and 0.05 mm pixels agrees to 0.0001 % [C4].
- **twins** of the printed phantoms P1-P5 and P7-P9: the analytic cavities of `docs/phantoms/make_phantoms_step.py` (`:77-91`, `:129-188`, P9's sheared cavity `:202-250`) cut into the top of an 80 mm block standing on a table, and ray-cast exactly. Their truth is `cavity_volume_mm3` from `docs/phantoms/truth_step.json`, so the same number scores a scan of the printed part. Integrating the twins' height fields at 0.05 mm reproduces every truth volume to 0.0006 % and P9's skin area to 0.009 % [C4]. The twin camera has synthetic.py's 70.4° horizontal field of view on a 1920×1440 frame (fx = fy = 1361.35 px, synthetic.py's 2722.7 px scaled to 1920 px wide, `PoC-woundscan/Backend/volume_lab/scenes.py:77`; [C1]), at 200 mm and 8° tilt; this is a modelling choice, not an iPhone calibration. The phantom truth is read from `docs/phantoms`; a copy of `PoC-woundscan/` alone uses the copy of its geometry and truth fields bundled in `volume_lab/phantoms/`, which a test keeps equal to `docs/phantoms` (`$VOLUME_LAB_PHANTOMS` overrides both).

The bench's stand-in for the segmentation model (`scenes.fake_sam`) is local_run's red-colour threshold plus the block's top face, so SEGMENT finds the block as its "container" and takes the wound-locator path it takes on real phantom scans (`sam_vit_b_located` on every twin in [R1]).

Useful options: `--sweep scale|lid|noise|holes`, `--seeds N`, `--noise`, `--distance`, `--tilt`, `--scenes`, `--visible` (what one camera can see of each twin's cavity) and `--uncertainty`.

### 7.2 On the printed phantoms

1. Scan each printed part with the app, the way a clinician would (distance, tilt, lighting).
2. Copy the scan's `work/<scanId>/` and `processed/<scanId>/measurements.json` into one directory, and its frames for a multi-frame formula ([§3](#3-what-the-pipeline-already-computes-and-how-to-load-it)).
3. Score it: `python -m volume_lab.bench --scan DIR --truth-id P4` (P1-P10 read `cavity_volume_mm3`, W1-W8 `volume_mm3`) or `--truth-mm3 V`; add `--scan-id <scanId>` if `DIR` holds several scans. For P10, `cavity_volume_mm3` is the whole cavity, 58.7 % of which one view cannot see ([§6.8](#68-undermining)), and the bench prints that warning: score a single-view formula against the visible 6785.8 mm³ (`--truth-mm3 6785.8`). The output adds the pipeline's quality block, the loader check and a Monte Carlo interval, broken down into scale, lid and noise, for each formula named in `--mc-formulas` (default `frustum,curved_lid`; add yours, for example `--mc-formulas frustum,curved_lid,quartic_lid`).
4. Compare with the twin of the same part at a similar distance and tilt (`--scenes P4 --distance 250 --tilt 10`). A gap between the scan and its twin points at something the twin leaves out: LiDAR scale, surface finish, the 1 mm engravings on the top faces (`docs/phantoms/make_phantoms_step.py:25`), lighting, or segmentation.

### 7.3 Suggested acceptance checks

These are suggestions to adapt, not requirements:

- Noise-free, on the twins and presets: error within ±1.5 % on flat skin and ±3 % on P9 (`curved_lid` gives −0.25 % to −1.34 % and −2.28 % [R2]).
- At the default 0.4 mm noise over 5 seeds, at least as good as `curved_lid`: every scene's mean within ±3 % and no single run beyond ±6 % (`curved_lid`: means −0.50 % to −2.76 %, worst run −5.40 % [R4]).
- `--sweep scale`: $V(k)/V(1)/k^3$ within 1 % of 1 (the built-in geometric formulas give 0.9978 to 1.0087 on the flat scenes and P9's curved lid [R3]).
- `--sweep lid`: slope divided by bed area within 2 % of 1 on the seven flat scenes, which shows that the formula really integrates over the bed. The bench divides by the bed area on the fitted plane, so where a correct formula's lid sits millimetres away from that plane, as on P9, the slope differs from 1 by the ratio of the bed area on its own lid to that on the plane, and for that reason alone: [§8](#8-adding-and-testing-your-own-formula)'s `frustum_ring_median_lid` puts its plane 2.34 mm below the fitted one on P9, where the bed area is 1.024 times larger [C3], and reads 1.024 [R9]; `curved_lid` reads 0.989 [R3].
- On the printed phantoms: each part scanned at least 5 times; the mean error within the twin's error plus the measured scale error; the formula's 95 % interval, widened by its bench bias ([§6.9](#69-summary)), containing the truth on about 95 % of scans once `sigma_k` is measured.
- Every reported volume carries the segmentation method, `ring_coverage`, `plane_rmse_mm` (or the lid's RMSE) and `wound_valid_fraction`, so out-of-range scans can be refused.

---

## 8. Adding and testing your own formula

A formula is any function `f(scan) -> volume in mm³`. Its docstring's first line is shown by the bench. This example uses a degree-4 lid and ignores the 2 mm next to the wound edge:

```python
# my_formulas.py (anywhere; run the bench from its directory)
from volume_lab.formulas import curved_lid


def quartic_lid(scan):
    """curved_lid with a degree-4 lid and the 2 mm next to the wound edge left out of the fit."""
    return curved_lid(scan, degree=4, rim_gap_mm=2.0)
```

Run it next to the built-ins (from the directory holding `my_formulas.py`, with `PoC-woundscan/Backend` on `PYTHONPATH`, or pass `path/to/my_formulas.py:quartic_lid`):

```bash
python -m volume_lab.bench --formula my_formulas:quartic_lid --only frustum,curved_lid
```

[R7] printed:

```text
Signed error vs truth (%)
scene                         frustum curved_lid quartic_lid
ellipse-42x29x6                 -1.30      -1.18       -0.14
round-30x30x4                   -1.15      -0.76       -0.04
long-60x20x3                    -2.46      -2.67       -0.19
P1                              -1.19      -1.44       -1.24
P3                              -0.62      -0.67       -1.40
P4                              -0.45      -0.47       -0.17
P5                              -4.09      -5.40       -6.85
P9                             +39.27      -1.95       -0.67

Per formula (signed % error over scenes)
formula                  n     mean      sd    worst  mean |e|
frustum                  8    +3.50   14.50   +39.27      6.32
curved_lid               8    -1.82    1.62    -5.40      1.82
quartic_lid              8    -1.34    2.29    -6.85      1.34
```

Then run the sweeps on it and its uncertainty:

```bash
python -m volume_lab.bench --formula my_formulas:quartic_lid --only frustum,curved_lid --sweep scale --sweep lid --sweep noise --seeds 5
python -m volume_lab.bench --formula my_formulas:quartic_lid --only frustum,curved_lid --uncertainty --mc-formulas quartic_lid
```

Budget time for both: `rim_gap_mm` recomputes a 3D-distance band on every call, so one `quartic_lid` call takes 0.81 s on the P4 run against 0.020 s for `curved_lid` [R10]. On 4 cores the sweeps took 5.1 min (with [R3]'s and [R4]'s runs cached) and the uncertainty run 9.7 min, single-threaded, printing one line per scene as it goes; [R5], with the built-in lids, takes 73 s. Try it first on two scenes with fewer samples: adding `--mc-n 50 --scenes P4,P9` to the second command took 73 s [R10].

Building blocks you can reuse from `volume_lab.formulas`: `fit_lid(scan, degree, ring_mm, rim_gap_mm)` returns a `Lid` with `height(u, v)`, `grad(u, v)` and `ray_depth(rays)`; `lid_ring` builds a ring of any width; `lidar_noise_field` draws depth noise the way the pipeline's 3×3 median and upsampling shape it. A formula that fits its own lid should honour `scan.ring_weight` (bootstrap weights set by `with_uncertainty`) and `scan.lid_offset_mm` (the lid sweep), as `fit_lid` does.

To move a plane lid by an amount of your own, remember that `with_lid_offset` sets the offset rather than adding to it ([§3](#3-what-the-pipeline-already-computes-and-how-to-load-it)): measure on `scan.with_lid_offset(0.0)` and pass your shift plus `scan.lid_offset_mm`. Written as `frustum(scan.with_lid_offset(shift))`, the formula would throw away the offset the bench's lid sweep sets, and the sweep would show its volume moving the wrong way. This formula moves the plane to the median height of the valid ring pixels (add it to `my_formulas.py`):

```python
import numpy as np
from volume_lab.formulas import frustum


def frustum_ring_median_lid(scan):
    """Frustum under the plane moved to the median height of the valid ring pixels."""
    base = scan.with_lid_offset(0.0)                          # the fitted plane, no offset
    shift = float(np.median(base.height_mm[base.ring & base.valid]))
    return frustum(scan.with_lid_offset(shift + scan.lid_offset_mm))
```

Its `--sweep lid` slope divided by the bed area is 1.000 on the seven flat scenes [R9]. `with_uncertainty` resamples the lid only through the refitted plane and `scan.ring_weight`, so a formula that re-fits its own lid without reading `ring_weight`, as this one does, reports almost no lid uncertainty: the lid part of its spread is 0.6 mm³ on the ellipse preset and 0.9 mm³ on P4, against 6.8 and 12.9 mm³ for `frustum` [R10]. Weighting its median by `scan.ring_weight`, when that is set, brings it to 7.9 and 13.5 mm³ [R10].

A multi-frame formula starts from `scan.frames()`, the raw frames `load_scan` found next to the scan (for a real scan, copy them as in [§3](#3-what-the-pipeline-already-computes-and-how-to-load-it); with none, it raises a `FileNotFoundError` that says where it looked). Each `Frame` has the raw `depth_m`, `confidence`, the RGB `intrinsics` and `K_depth` rescaled to the depth grid, and `points_mm()`; `load_frames(bundle_dir)` reads a capture bundle directly. [S2]'s `registered_depth` (§11) is a worked example that rebuilds the analysis-grid depth from raw frames.

To test a formula, put a test file in `PoC-woundscan/Backend/tests/`. Its tests can use the session fixture `runs` of `tests/conftest.py`: noise-free pipeline runs of the three synthetic presets, P4 and P9 (and a few more, listed in its docstring), each as `(status, scan)` with the exact truth in `status["truth_mm3"]`; `tests/test_volume_lab.py` shows more patterns. Keep `my_formulas.py` in `PoC-woundscan/Backend` or in `tests/`. For example, `tests/test_my_formulas.py`:

```python
from my_formulas import quartic_lid


def test_quartic_lid_on_p9(runs):                       # runs: the fixture in tests/conftest.py
    st, scan = runs["P9"]                               # the noise-free P9 twin
    assert abs(quartic_lid(scan) / st["truth_mm3"] - 1) < 0.02
```

Run it from `PoC-woundscan/Backend`, alone or with the toolkit's own tests (the fixture builds its runs once per session; the first command took 12 s [T]):

```bash
python -m pytest -q tests/test_my_formulas.py
python -m pytest -q tests/test_my_formulas.py tests/test_volume_lab.py
```

The rest of `tests/` imports boto3; install it to run the whole folder (`PoC-woundscan/Backend/volume_lab/README.md`, Set up).

---

## 9. Wiring a formula into the product later

Pointers only; none of these files should change until a formula has passed [§7](#7-validating-a-formula).

- **Computation**: `geometry.measure` (`woundlib/geometry.py:160-255`) has every input a volume needs (points, valid mask, wound, ring, intrinsics, the fitted plane) next to the bed area (`:199-200`); its `measurements` dict (`:225-231`) is what gets reported.
- **Output**: `steps.compute` (`woundlib/steps.py:268-299`) writes that dict to `measurements.json` (`:290-296`) with a `units` entry per field (`:291-292`), and fails a scan whose length, width or areas are not positive (`:278-280`); decide how a zero or negative volume is reported.
- **API**: `api_handler/index.py` returns `measurements.json` unchanged under `measurements` (`PoC-woundscan/Backend/lambdas/api_handler/index.py:213-214`, `:250`), so a new field passes through.
- **iOS**: the `Measurements` model decodes five fields with explicit coding keys (`ScanAPIClient.swift:35-49`); a volume needs a property and a key (optional, so older scans still decode), a `MeasurementCard` factory (`Results/MeasurementCard.swift:53-101`) and a card in `ResultsView` (`Results/ResultsView.swift:95-101`).
- **Narration**: `narration.FIELDS` (`woundlib/narration.py:47-53`) lists every value the text must contain, and `check` rejects a text missing one (`:85-93`); `DEFINITIONS` (`:32-37`) and `template` (`:127`) describe each measurement.
- **Diagrams**: `diagrams.top_view_svg` and `cross_section_png` (`woundlib/diagrams.py:31`, `:105`) if the volume should appear there.
- **Docs and tests**: the `measurements.json` table and the COMPUTE step in `Docs/TECHNICAL_DOCUMENTATION.md` (`:577-592`, `:267-282`), limitations 20 and 21 (`:1124-1125`), and `tests/test_pipeline.py`, which asserts the reported numbers against synthetic truth (`PoC-woundscan/Backend/tests/test_pipeline.py:23-37`).

---

## 10. Pitfalls checklist

- [ ] **Placeholder anchors.** The engine's `_synthetic_camera_anchors` returns zero depths (`woundscan-engine/src/woundscan/api/pipeline.py:170-191`). Do not compare against, or reuse, its volume until real depth replaces them.
- [ ] **Clipped Monte Carlo.** Clipping samples at zero (`woundscan-engine/src/woundscan/geometry/uncertainty.py:172-173`) biases the mean upwards. Keep volumes signed; `with_uncertainty` never clips.
- [ ] **RGB versus depth intrinsics.** `intrinsics.json` is for the RGB image. Rescale to whatever grid you work on with `imaging.scale_intrinsics` (`woundlib/imaging.py:139-148`), including the half-pixel shift.
- [ ] **ARKit versus OpenCV axes.** The pipeline uses x right, y down, z forward; ARKit's camera space has y up and z towards the viewer.
- [ ] **Row padding in the raw buffers.** The app copies `CVPixelBufferGetDataSize` bytes from the buffer's base address without using bytes-per-row (`ARLiDARCaptureSession.swift:183-192`, `:195-205`), and `decode_depth` infers the grid from the byte count (`woundlib/imaging.py:31-43`). If a device ever pads rows, the grid is sheared or mis-sized. `load_frames(..., strict=True)` raises on a grid that is not 256×192 or 256×144.
- [ ] **NaNs and in-painted pixels.** Raw depth can be NaN, zero or out of range; registered depth is in-painted everywhere, so use `valid` to know what was measured and `np.nan*` functions on raw frames.
- [ ] **A ring that touches the wound rim.** The ring starts at the mask boundary (`woundlib/geometry.py:98-126`). If the mask is a little small, wound wall enters the ring and pulls the lid down. Use `rim_gap_mm`, and check the lid's RMSE.
- [ ] **99th percentile versus maximum.** `depth_mm` is a percentile, rounded to 0.1 mm (`woundlib/geometry.py:177`, `:229`). Do not use it to scale a volume.
- [ ] **Units.** Volumes here are mm³ (1 cm³ = 1 mL = 1000 mm³); the pipeline reports areas in cm² and lengths in mm, and declares them in `units` (`woundlib/steps.py:291-292`). The engine works in cm and cm³ (`woundscan-engine/src/woundscan/geometry/volume.py:35-47`).
- [ ] **Scale.** No scale correction is applied anywhere (`Docs/TECHNICAL_DOCUMENTATION.md:1122`); a scale error enters the volume cubed.
- [ ] **Undermining.** One view never sees it; say so when you report a single-view volume.

---

## 11. Results and file map

### 11.1 Commands

All run on 2026-12-02 from `PoC-woundscan/Backend` with Python 3.11.18, numpy 2.4.6 and Pillow 13.0.0 (boto3 not installed), 4 CPU cores. [R1] was repeated on Python 3.13.18, numpy 2.5.4 and Pillow 12.3.0 with a fresh cache (scenes re-rendered and the pipeline re-run): its error table was identical. [R7], [R9] and [R10] run from the directory holding [§8](#8-adding-and-testing-your-own-formula)'s `my_formulas.py` (both of its formulas), with `PoC-woundscan/Backend` on `PYTHONPATH`.

| Tag | Command | Time |
|-----|---------|------|
| R1 | `python -m volume_lab.bench` | 10.7 s (3.11) and 12.1 s (3.13), uncached |
| R2 | `python -m volume_lab.bench --noise 0 --visible` | |
| R3 | `python -m volume_lab.bench --sweep scale --sweep lid` | |
| R4 | `python -m volume_lab.bench --sweep noise --sweep holes --seeds 5` (280 pipeline runs) | 301 s uncached |
| R5 | `python -m volume_lab.bench --uncertainty` | 73 s |
| R6 | `python -m volume_lab.bench --scenes P1,P3,P4,P5,P9 --noise 0 --distance 150` and `--distance 300` | |
| R7 | `python -m volume_lab.bench --formula my_formulas:quartic_lid --only frustum,curved_lid` ([§8](#8-adding-and-testing-your-own-formula)) | |
| R8 | `python -m volume_lab.bench --uncertainty --sigma-k 0` ([§6.9](#69-summary)) | 72 s |
| R9 | `python -m volume_lab.bench --formula my_formulas:frustum_ring_median_lid --only frustum,curved_lid --sweep lid` ([§8](#8-adding-and-testing-your-own-formula)) | |
| R10 | [R7]'s command plus `--sweep scale --sweep lid --sweep noise --seeds 5`; plus `--uncertainty --mc-formulas quartic_lid`; plus the same with `--mc-n 50 --scenes P4,P9`. Also one call of `quartic_lid` and of `curved_lid` timed on [R1]'s P4 run, and the lid part of `with_uncertainty`'s spread (`breakdown=True`, n = 100, scale and noise off) for `frustum`, `frustum_ring_median_lid` and that formula with its median weighted by `scan.ring_weight`, on [R1]'s ellipse and P4 runs | sweeps 5.1 min (64 new pipeline runs); uncertainty 9.7 min; with `--mc-n 50`, 73 s; one `quartic_lid` call 0.81 s |
| S1 | lid study on P9: `curved_lid(scan, degree=..., ring_mm=..., rim_gap_mm=...)` for degrees 1-4, rings 20 and 10 mm, rim gap 0 and 2 mm, on the noise-free and default P9 runs | |
| S2 | median study: `registered_depth` below, applied to the P5, long-60x20x3 and ellipse-42x29x6 runs of [R2] and [R4] (seeds 1-5); and, on the noise-free P5 best frame, how far `imaging.median3` moves the LiDAR samples whose 3×3 window lies inside the opening, banded by recess/D (0.25-0.5, 0.5-0.75, 0.75-1) | |
| S3 | depth-fallback study: the ellipse preset at depths 6.2, 4.0 and 3.0 mm, noise-free, run with `local_run.run(bundle, out, sam="none", narrate="skip")`; the same masks measured against the true skin plane, the fitted plane's offset from it at the wound centroid, and the share of ring pixels recessed more than 0.2 mm below it | |
| C1 | pixel sizes from `tests/synthetic.py`'s and the twins' intrinsics, and the column-sum deficit estimates | |
| C2 | closed forms of [§4.3](#43-signed-height-and-recess)-[§4.4](#44-footprint-area-on-the-plane) against the pipeline's arrays on the [R1] ellipse run, $\lvert\mathbf{n}\cdot\mathbf{r}\rvert$ over every [R1] wound, and `check_against_pipeline()` on its P4 run | |
| C3 | lid impact per scene, ring and block sizes, hidden volumes from the truth files, and on [R1]'s P9 run the plane moved to the ring's median height and the bed area on it | |
| C4 | `scenes.synthetic_truth` vs `synthetic_truth_raycast` (0.1 and 0.05 mm), `scenes.twin_geometry_check` (0.05 mm), `scenes.visible_volume` of P1 at 0°, 8° and 20° tilt | |
| T | `python -m pytest -q -p no:cacheprovider tests/test_volume_lab.py`: 26 passed on both Pythons; [§8](#8-adding-and-testing-your-own-formula)'s `tests/test_my_formulas.py` alone, with `my_formulas.py` in `Backend/`, in a copy of `PoC-woundscan/` alone (so on the bundled phantom truth): 1 passed | 26.0 s (3.11) and 28.3 s (3.13); §8's test 12.0 s and 11.9 s |

S2's depth rebuild, the core of a multi-frame method:

```python
import numpy as np
from volume_lab import formulas, load_scan    # importing volume_lab also puts woundlib on sys.path
from woundlib import imaging


def registered_depth(scan, frames, median):
    """steps.preprocess's depth on the analysis grid, optionally without its 3x3 median; frames are averaged."""
    W, H = scan.full_size
    out = []
    for fr in frames:                                        # volume_lab.Frame objects, from scan.frames()
        d = fr.depth_m.astype(np.float32)
        valid = np.isfinite(d) & (d > 0.05) & (d < 3.0)
        if (valid & (fr.confidence >= 1)).mean() > 0.5 * valid.mean():
            valid &= fr.confidence >= 1
        if median:
            d = imaging.median3(d, valid)
            valid = np.isfinite(d)
        d, _ = imaging.fill_invalid(np.nan_to_num(d), valid, iterations=96)
        out.append(d)
    return imaging.resample_bilinear(np.mean(out, axis=0), W, H)

# volume of the pipeline's mask under the pipeline's plane, with the rebuilt depth:
# scan = load_scan("OUT")
# formulas.frustum(scan.replace(depth_m=registered_depth(scan, scan.frames(), median=False)))
```

### 11.2 Results

Signed error against the truth, in %, from [R1] (0.4 mm noise and 5 % dropouts, as `tests/synthetic.py`) and [R2] (noise-free). Truth is the closed-form volume for the synthetic presets and `cavity_volume_mm3` for the twins.

| Scene | Truth mm³ | column_sum R1 / R2 | frustum R1 / R2 | curved_lid R1 / R2 | kundin R1 | half_ellipsoid R1 |
|-------|----------:|-------------------:|----------------:|-------------------:|----------:|------------------:|
| ellipse-42x29x6 | 3012.3 | −3.11 / −2.48 | −1.30 / −0.66 | −1.18 / −0.56 | −18.01 | +31.29 |
| round-30x30x4 | 1432.7 | −2.45 / −2.10 | −1.15 / −0.79 | −0.76 / −0.79 | −17.56 | +32.01 |
| long-60x20x3 | 1425.0 | −3.19 / −1.43 | −2.46 / −0.69 | −2.67 / −0.53 | −17.53 | +32.06 |
| P1 hemisphere | 7068.6 | −6.42 / −6.25 | −1.19 / −0.99 | −1.44 / −0.89 | −38.17 | −1.00 |
| P3 cone | 4188.8 | −3.00 / −2.88 | −0.62 / −0.48 | −0.67 / −0.35 | +10.19 | +76.44 |
| P4 paraboloid | 11309.7 | −4.26 / −4.23 | −0.45 / −0.42 | −0.47 / −0.25 | −18.12 | +31.11 |
| P5 small paraboloid | 603.2 | −5.29 / −2.70 | −4.09 / −1.44 | −5.40 / −1.34 | −18.81 | +30.00 |
| P9 on a cylinder | 7068.6 | +33.18 / +41.42 | +39.27 / +48.39 | −1.95 / −2.28 | +1.73 | +62.90 |
| **mean (sd)** over the 8 | | +0.68 (13.20) / +2.42 (15.83) | +3.50 (14.50) / +5.37 (17.39) | **−1.82 (1.62) / −0.87 (0.66)** | −14.53 (14.62) | +36.85 (23.41) |

`frustum_valid_only` equals `frustum` in both runs (no invalid pixels inside these wounds without a glare hole). Over 40 runs (8 scenes × 5 seeds) at 0.4 mm noise, `curved_lid` averages −1.54 % (sd 1.20, worst −5.40 %) [R4].

### 11.3 File map

| Path | What it is |
|------|------------|
| `PoC-woundscan/Backend/volume_lab/scan.py` | `Scan`, `load_scan`, `load_frames`, `Frame` |
| `PoC-woundscan/Backend/volume_lab/formulas.py` | reference formulas, `REGISTRY`, `register`, `fit_lid`, `Lid`, `with_uncertainty` |
| `PoC-woundscan/Backend/volume_lab/scenes.py` | synthetic presets and phantom twins, exact truth, bundle writer, `fake_sam`, pipeline runner |
| `PoC-woundscan/Backend/volume_lab/bench.py` | `python -m volume_lab.bench` |
| `PoC-woundscan/Backend/volume_lab/README.md` | quick start |
| `PoC-woundscan/Backend/volume_lab/phantoms/` | the bundled copy of the phantom truth (geometry and truth fields of `docs/phantoms/truth_step.json` and `truth_lifelike.json`) |
| `PoC-woundscan/Backend/tests/test_volume_lab.py` | tests: truth, loader and scan layouts, formulas, sweeps, uncertainty calibration, plug-in |
| `PoC-woundscan/Backend/tests/conftest.py` | the shared `runs` fixture, for those tests and yours |
| `woundlib/imaging.py`, `woundlib/geometry.py`, `woundlib/steps.py` | the pipeline code this guide refers to |
| `PoC-woundscan/Backend/tests/synthetic.py`, `tests/local_run.py` | the PoC's scene renderer and offline runner, reused by `volume_lab` |
| `docs/phantoms/truth_step.json`, `truth_lifelike.json`, `make_phantoms_step.py` | phantom truth and cavity definitions |
| `woundscan-engine/src/woundscan/geometry/volume.py`, `uncertainty.py`, `api/pipeline.py` | the engine's integrators and the placeholder anchors |
