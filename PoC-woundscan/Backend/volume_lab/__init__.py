"""volume_lab: a toolkit for designing and testing wound-volume formulas on LiDAR scans.

Nothing in the PoC pipeline computes a volume yet. This package gives developers
what they need to design one and prove it:

* ``scan``     - load a pipeline run's intermediates as one ``Scan`` object, and the
                 five raw frames of a capture bundle (``load_frames``);
* ``formulas`` - reference volume formulas, a registry, and Monte Carlo uncertainty;
* ``scenes``   - synthetic capture bundles with an exact known volume, including
                 digital twins of the printed phantoms P1-P5 and P7-P9 (their truth is
                 read from docs/phantoms, or from the copy in ``phantoms/``);
* ``bench``    - ``python -m volume_lab.bench``: runs the real pipeline on the scenes
                 and scores every formula against the truth.

Start Python in ``PoC-woundscan/Backend`` (python -m, python -c, a notebook, or a script
saved there), or put that folder on PYTHONPATH; a script saved anywhere else needs
PYTHONPATH even when run from Backend. Importing this package also puts ``woundlib`` on
sys.path. See README.md and
``PoC-woundscan/Docs/LIDAR_VOLUME_GUIDE.md``.
"""

import os
import sys

__version__ = "1.0.0"

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(PACKAGE_DIR)
SHARED_DIR = os.path.join(BACKEND_DIR, "lambdas", "step_functions", "shared")   # woundlib
TESTS_DIR = os.path.join(BACKEND_DIR, "tests")                                    # synthetic.py, local_run.py

if SHARED_DIR not in sys.path:
    sys.path.insert(0, SHARED_DIR)

from .scan import Frame, Scan, load_frames, load_scan  # noqa: E402
from .formulas import REGISTRY, get_formula, register, with_uncertainty  # noqa: E402

__all__ = ["Frame", "Scan", "load_frames", "load_scan", "REGISTRY", "get_formula", "register",
           "with_uncertainty", "BACKEND_DIR", "SHARED_DIR", "TESTS_DIR"]
