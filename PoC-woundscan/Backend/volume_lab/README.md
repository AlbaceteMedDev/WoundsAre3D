# volume_lab

A toolkit for designing and testing wound-volume formulas on the PoC's iPhone LiDAR
data. The pipeline does not compute a volume yet; this package lets you write one,
run it on scenes whose volume is known exactly, and score it, before anything is
wired into the product. The full background (data, geometry, error budget, validation)
is in [`../../Docs/LIDAR_VOLUME_GUIDE.md`](../../Docs/LIDAR_VOLUME_GUIDE.md).

## Set up

Python 3.11 or 3.13 with numpy 2.x and Pillow, from `PoC-woundscan/Backend`:

```bash
cd PoC-woundscan/Backend
python3 -m venv .venv && source .venv/bin/activate      # .venv/ is git-ignored
pip install numpy pillow pytest
```

`woundlib` imports boto3 at module level. You do not need it: when it is missing,
volume_lab registers an inert stand-in, and nothing here calls AWS.

## Run the bench

```bash
python -m volume_lab.bench                     # 8 scenes, 6 formulas, about 10 s on 4 cores
python -m volume_lab.bench --sweep scale --sweep lid
python -m volume_lab.bench --sweep noise --sweep holes --seeds 5
python -m volume_lab.bench --scenes P9,P4 --noise 0 --visible --uncertainty
python -m volume_lab.bench --help
```

Each run renders the scenes as real 25-file capture bundles, runs preprocess, segment,
compute and generate_diagrams on them (`tests/local_run.py`, fake segmenter, no narration),
applies every formula and prints a scoreboard: per scene the volume, the truth and the
signed % error; per formula the mean, sd and worst error. Scenes and runs are cached.

Outputs go outside the repository: `--out` (default `$VOLUME_LAB_OUT`, else
`<temp>/volume_lab/out`) receives `scoreboard.txt` and `results.json`, `--csv FILE`
adds a CSV, and `--cache` (default `$VOLUME_LAB_CACHE`, else `<temp>/volume_lab/cache`)
holds the rendered bundles and pipeline outputs.

## Add your own formula

A formula is any function `f(scan) -> volume in mm^3`. Put it in a file, for example
`my_formulas.py` next to where you run the bench:

```python
import numpy as np


def trimmed_frustum(scan):
    """Frustum volume, ignoring wound pixels raised above the plane."""
    m = scan.wound & (scan.recess_mm > 0)
    z0, z1 = scan.z_plane_mm[m], scan.points_mm[..., 2][m]
    return float(((z1**3 - z0**3) / (3 * scan.fx * scan.fy)).sum())
```

```bash
python -m volume_lab.bench --formula my_formulas:trimmed_frustum      # or path/to/file.py:function
```

The first line of the docstring is shown in the scoreboard. In Python you can also add
it to the built-ins with the `@volume_lab.register` decorator. Uncertainty for any
formula: `volume_lab.with_uncertainty(trimmed_frustum, scan)`.

## Score a real scan

Copy one scan's intermediates from the state bucket and its measurements from the
assets bucket into one directory (`aws s3 sync s3://<state-bucket>/work/<scanId>/ DIR/`
and `aws s3 cp s3://<assets-bucket>/processed/<scanId>/measurements.json DIR/`), then:

```bash
python -m volume_lab.bench --scan DIR --truth-id P4        # truth from docs/phantoms (P1-P10, W1-W8)
python -m volume_lab.bench --scan DIR --truth-mm3 11309.7  # or give it yourself
```

## Use it from Python

```python
from volume_lab import load_scan, load_frames, formulas
scan = load_scan("/path/to/out")                # a local_run.py output; replay_local.py: load_scan(out, scan_id)
print(scan.check_against_pipeline())            # our depth and areas == measurements.json
print(formulas.frustum(scan), formulas.curved_lid(scan))
frames = load_frames(scan.frames_dir)           # the five raw frames, when the bundle is present
```

## Run the tests

```bash
python -m pytest -q tests/test_volume_lab.py    # 21 tests, under 15 s
```

## Files

| File | Contents |
|------|----------|
| `scan.py` | `Scan`, `load_scan` (pipeline intermediates), `load_frames` (raw frames) |
| `formulas.py` | `column_sum`, `frustum`, `frustum_valid_only`, `curved_lid` (+ `fit_lid`, `Lid`), `kundin`, `half_ellipsoid`, `register`, `with_uncertainty` |
| `scenes.py` | synthetic.py presets and digital twins of phantoms P1-P5 and P7-P9, exact truth, bundle writer, pipeline runner |
| `bench.py` | the `python -m volume_lab.bench` command |
| `../tests/test_volume_lab.py` | tests for all of the above |
