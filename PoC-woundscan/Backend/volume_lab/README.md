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

`woundlib` imports boto3 at module level. volume_lab does not need it: when it is
missing, volume_lab registers an inert stand-in, and nothing here calls AWS. The PoC's
own scripts do import it: to run `tests/local_run.py`, `tests/replay_local.py` or the
whole `tests/` folder, also `pip install boto3` (no AWS access is needed). Without it,
run the pipeline on a capture bundle of your own with
`python -c "from volume_lab import scenes; scenes.run_pipeline('BUNDLE', 'OUT')"`.

**Phantom truth.** The phantom twins and `--truth-id` need the printed phantoms' geometry
and true volumes. volume_lab reads them from `$VOLUME_LAB_PHANTOMS` if you set it, else
from `docs/phantoms/truth_step.json` and `truth_lifelike.json` at the repository root,
else from the copy bundled in `volume_lab/phantoms/`, so a copy of `PoC-woundscan/` alone
works too. The bundled copy holds only the fields volume_lab uses. A test checks that it
still matches `docs/phantoms`; refresh it after the truth files change with
`python -c "from volume_lab import scenes; scenes.write_bundled_truth()"`.

## Run the bench

```bash
python -m volume_lab.bench                     # 8 scenes, 6 formulas, about 11 s on 4 cores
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
adds a CSV, and `--cache` (default `$VOLUME_LAB_CACHE`, else `<temp>/volume_lab/cache`,
where `<temp>` is Python's `tempfile.gettempdir()`, usually `/tmp`) holds the rendered
bundles and pipeline outputs: about 7.5 MB per scene run, so
`--sweep noise --sweep holes --seeds 5` alone writes about 2 GB. Delete the cache
whenever you like, or point `--cache` at a disk with room.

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
formula: `volume_lab.with_uncertainty(trimmed_frustum, scan)`. To test it, put a test
file in `tests/`: the `runs` fixture of `tests/conftest.py` hands it noise-free pipeline
runs with exact truth (the guide's section 8 has a worked example).

## Score a real scan

Copy one scan's intermediates from the state bucket and its measurements from the
assets bucket into one directory, plus its raw frames if a formula uses them (the
bucket names are in [`../../Docs/TECHNICAL_DOCUMENTATION.md`](../../Docs/TECHNICAL_DOCUMENTATION.md),
Data Storage):

```bash
aws s3 sync s3://<state-bucket>/work/<scanId>/ DIR/
aws s3 cp s3://<assets-bucket>/processed/<scanId>/measurements.json DIR/
aws s3 sync s3://<assets-bucket>/scans/<scanId>/frames/ DIR/frames/    # only for multi-frame formulas
```

then:

```bash
python -m volume_lab.bench --scan DIR --truth-id P4        # truth from the phantoms (P1-P10, W1-W8)
python -m volume_lab.bench --scan DIR --truth-mm3 11309.7  # or give it yourself
```

`--scan` also accepts `DIR/work/<scanId>/` with `DIR/processed/<scanId>/measurements.json`
(a copy of the bucket layout), `DIR/<scanId>/` (`tests/fiducial_scale_check.py`'s download)
and a `tests/local_run.py` or `tests/replay_local.py` output, and finds the scan id itself;
pass `--scan-id` when DIR holds several scans. P10's truth includes a pocket under the rim
that one camera view cannot see, and the bench says so.

## Use it from Python

Start Python in `PoC-woundscan/Backend` (`python -m`, `python -c`, a notebook, or a script
saved in that folder), or put that folder on `PYTHONPATH`. A script saved anywhere else
needs `PYTHONPATH` even when you run it from `Backend`, because Python looks for imports
next to the script, not in the current directory. Importing `volume_lab` also makes
`woundlib` importable.

```python
from volume_lab import load_scan, formulas
scan = load_scan("/path/to/out")                # a local_run.py or replay_local.py output, or DIR above
print(scan.check_against_pipeline())            # our depth and areas == measurements.json
print(formulas.frustum(scan), formulas.curved_lid(scan))
frames = scan.frames()                          # the five raw frames, when they are there
```

`load_scan` finds the scan id as `--scan` does; pass it (`load_scan(out, scan_id)`) when
the directory holds several scans.

## Run the tests

```bash
python -m pytest -q tests/test_volume_lab.py    # 26 tests, about 26 s
```

The pipeline runs they share are the session fixture `runs` in `tests/conftest.py`.

## Files

| File | Contents |
|------|----------|
| `scan.py` | `Scan`, `load_scan` (pipeline intermediates), `load_frames` (raw frames) |
| `formulas.py` | `column_sum`, `frustum`, `frustum_valid_only`, `curved_lid` (+ `fit_lid`, `Lid`), `kundin`, `half_ellipsoid`, `register`, `with_uncertainty` |
| `scenes.py` | synthetic.py presets and digital twins of phantoms P1-P5 and P7-P9, exact truth, bundle writer, pipeline runner |
| `bench.py` | the `python -m volume_lab.bench` command |
| `phantoms/` | the bundled copy of the phantom truth (geometry and truth fields of `docs/phantoms/truth_step.json` and `truth_lifelike.json`) |
| `../tests/test_volume_lab.py` | tests for all of the above |
| `../tests/conftest.py` | the shared `runs` fixture |
