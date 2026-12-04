"""Score wound-volume formulas against exact truth: ``python -m volume_lab.bench``.

Run from PoC-woundscan/Backend. The bench renders test scenes (cached), runs the real
pipeline on each (tests/local_run.py: fake segmenter, no narration, no AWS), applies every
formula and prints a scoreboard. Examples::

    python -m volume_lab.bench                                # default scenes, one seed
    python -m volume_lab.bench --formula my_formulas:my_volume
    python -m volume_lab.bench --sweep scale --sweep lid      # sensitivity studies
    python -m volume_lab.bench --scenes P9,P4 --noise 0 --visible
    python -m volume_lab.bench --scan ~/scans/<scanId> --truth-id P4   # a real scan

Outputs (scoreboard.txt, results.json and, with --csv, a CSV) go to --out, or
$VOLUME_LAB_OUT, or <temp dir>/volume_lab/out. Rendered scenes and pipeline runs are
cached in --cache, $VOLUME_LAB_CACHE or <temp dir>/volume_lab/cache (several MB per run;
delete it whenever you like).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import datetime
import json
import math
import os
import platform
import sys
import tempfile
import time

import numpy as np

from . import BACKEND_DIR, __version__
from . import formulas as F
from . import scenes as S
from .scan import guess_scan_id, load_scan

SWEEPS = {
    "scale": ("scale_k", [0.97, 1.00, 1.03]),
    "noise": ("noise_mm", [0.0, 0.25, 0.5, 1.0]),
    "holes": ("hole_mm", [0.0, 2.5, 5.0]),
    "lid": ("lid_offset_mm", [-0.2, -0.1, 0.0, 0.1, 0.2]),      # applied after the fit, no re-run
}


def default_dir(kind):
    env = os.environ.get("VOLUME_LAB_CACHE" if kind == "cache" else "VOLUME_LAB_OUT")
    return env or os.path.join(tempfile.gettempdir(), "volume_lab", kind)


def _repo_root():
    """The git checkout that holds this package (the nearest parent with a .git entry), or None."""
    d = BACKEND_DIR
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _inside_repo(path):
    repo = _repo_root()
    if repo is None:                                           # a copy outside git: nothing to protect
        return False
    path = os.path.abspath(path)
    return path == repo or path.startswith(repo + os.sep)


# ============================================================================ formulas

def collect_formulas(extra, only=None):
    """[(name, function)] for the built-ins (or ``only``) plus every --formula spec."""
    names = only or list(F.REGISTRY)
    unknown = [n for n in names if n not in F.REGISTRY]
    if unknown:
        raise SystemExit(f"unknown formula(s) {unknown}; built-in: {', '.join(F.REGISTRY)}")
    out = [(n, F.REGISTRY[n]) for n in names]
    for spec in extra or []:
        name, f = F.get_formula(spec)
        if name in dict(out):
            name = spec
        out.append((name, f))
    return out


def evaluate(scan, formulas):
    vals = {}
    for name, f in formulas:
        try:
            vals[name] = float(f(scan))
        except Exception as e:  # a broken formula must not stop the bench
            vals[name] = None
            vals.setdefault("_errors", {})[name] = f"{type(e).__name__}: {e}"[:200]
    return vals


def err_pct(v, truth):
    if v is None or truth is None or not truth:
        return None
    return 100.0 * (v / truth - 1.0)


# ============================================================================ running scenes

def run_scenes(scene_list, cache_dir, jobs, force=False, log=print):
    """build_and_run every scene (in parallel), keeping order. Returns status dicts."""
    todo = list(dict.fromkeys(scene_list))
    results = {}
    t0 = time.time()
    if jobs > 1 and len(todo) > 1:
        with concurrent.futures.ProcessPoolExecutor(max_workers=jobs) as ex:
            futs = {ex.submit(S.build_and_run, sc, cache_dir, force): sc for sc in todo}
            for fut in concurrent.futures.as_completed(futs):
                sc = futs[fut]
                results[sc] = fut.result()
                _log_run(results[sc], log)
    else:
        for sc in todo:
            results[sc] = S.build_and_run(sc, cache_dir, force)
            _log_run(results[sc], log)
    log(f"  {len(todo)} runs in {time.time() - t0:.1f} s")
    return [results[sc] for sc in scene_list]


def _log_run(st, log):
    tag = "cached" if st.get("cached") else f"{st.get('seconds', 0):5.1f} s"
    msg = f"  {st['label']:<34s} {st['status']:<8s} {tag}"
    if st.get("error"):
        msg += f"  {st['error'][:90]}"
    log(msg)


def score_runs(runs, formulas, lid_offsets=None):
    """Load each completed run and apply every formula. Returns row dicts."""
    rows = []
    for st in runs:
        sc = st["scene"]
        base = {"label": st["label"], "scene": sc["name"], "family": sc["family"], "seed": sc["seed"],
                "distance_mm": sc["distance_mm"], "tilt_deg": sc["tilt_deg"], "rot_deg": sc["rot_deg"],
                "noise_mm": sc["noise_mm"], "dropout": sc["dropout"], "hole_mm": sc["hole_mm"],
                "scale_k": sc["scale_k"], "truth_mm3": st["truth_mm3"],
                "status": st["status"], "error": st.get("error"), "out_dir": st["out_dir"]}
        if st["status"] != "COMPLETE":
            rows.append(dict(base, lid_offset_mm=0.0, volumes={}, reported={}))
            continue
        scan = load_scan(st["out_dir"])
        checks = scan.check_against_pipeline()
        extra = {"reported": scan.reported, "segmentation": scan.segmentation_method, "best_frame": scan.best_frame,
                 "bed_area_mm2": scan.bed_area_mm2, "pipeline_check_ok": all(c[2] for c in checks.values()),
                 "plane_rmse_mm": scan.quality.get("plane_rmse_mm")}
        for off in (lid_offsets or [0.0]):
            s = scan if off == 0 else scan.with_lid_offset(off)
            rows.append(dict(base, lid_offset_mm=off, volumes=evaluate(s, formulas), **extra))
    return rows


# ============================================================================ tables

def _fmt(v, spec="9.1f", width=9):
    return f"{v:{spec}}" if v is not None and not (isinstance(v, float) and math.isnan(v)) else "-".rjust(width)


def _name_width(names, minimum=22):
    """Width of a name column: at least ``minimum``, and two more than the longest name."""
    return max(minimum, max((len(n) for n in names), default=0) + 2)


def _widths(names):
    return [max(9, len(n) + 1) for n in names]


def scoreboard(rows, formulas, title, visible=None):
    """Two tables (volume, signed % error) and the per-formula summary."""
    names = [n for n, _ in formulas]
    ws = _widths(names)
    lw = max(18, max(len(r["label"]) for r in rows) + 1) if rows else 18
    lines = [title, ""]
    has_vis = bool(visible)
    head = f"{'scene':<{lw}s}{'truth':>10s}" + (f"{'visible':>10s}" if has_vis else "")
    lines.append("Volume (mm^3)" + ("; visible = what one camera view can see of the cavity" if has_vis else ""))
    lines.append(head + "".join(f"{n:>{w}s}" for n, w in zip(names, ws)))
    for r in rows:
        line = f"{r['label']:<{lw}s}{_fmt(r['truth_mm3'], '10.1f', 10)}"
        if has_vis:
            line += _fmt(visible.get(r["label"]), "10.1f", 10)
        if r["status"] != "COMPLETE":
            lines.append(line + f"   {r['status']}: {(r.get('error') or '')[:70]}")
            continue
        line += "".join(_fmt(r["volumes"].get(n), f"{w}.1f", w) for n, w in zip(names, ws))
        lines.append(line)
    lines += ["", "Signed error vs truth (%)"]
    lines.append(f"{'scene':<{lw}s}{'':>10s}" + (f"{'visible':>10s}" if has_vis else "")
                 + "".join(f"{n:>{w}s}" for n, w in zip(names, ws)))
    for r in rows:
        if r["status"] != "COMPLETE":
            continue
        line = f"{r['label']:<{lw}s}{'':>10s}"
        if has_vis:
            line += _fmt(err_pct(visible.get(r["label"]), r["truth_mm3"]), "+10.2f", 10)
        line += "".join(_fmt(err_pct(r["volumes"].get(n), r["truth_mm3"]), f"+{w}.2f", w) for n, w in zip(names, ws))
        lines.append(line)
    lines += ["", summary_table(rows, names)]
    return "\n".join(lines)


def summarise(rows, names):
    out = {}
    for n in names:
        e = np.array([err_pct(r["volumes"].get(n), r["truth_mm3"]) for r in rows if r["status"] == "COMPLETE"
                      and r["truth_mm3"] and r["volumes"].get(n) is not None], dtype=float)
        if e.size == 0:
            out[n] = {"n": 0}
            continue
        worst = float(e[np.argmax(np.abs(e))])
        out[n] = {"n": int(e.size), "mean_pct": float(e.mean()), "sd_pct": float(e.std(ddof=1)) if e.size > 1 else 0.0,
                  "worst_pct": worst, "mean_abs_pct": float(np.abs(e).mean())}
    return out


def summary_table(rows, names):
    s = summarise(rows, names)
    nw = _name_width(names)
    lines = ["Per formula (signed % error over scenes)",
             f"{'formula':<{nw}s}{'n':>4s}{'mean':>9s}{'sd':>8s}{'worst':>9s}{'mean |e|':>10s}"]
    for n in names:
        v = s[n]
        if not v.get("n"):
            lines.append(f"{n:<{nw}s}{0:>4d}       -")
            continue
        lines.append(f"{n:<{nw}s}{v['n']:>4d}{v['mean_pct']:+9.2f}{v['sd_pct']:8.2f}{v['worst_pct']:+9.2f}"
                     f"{v['mean_abs_pct']:10.2f}")
    return "\n".join(lines)


def sweep_table(kind, rows, names, values):
    """Per formula: signed % error per scene (rows) and sweep value (columns), then the sweep's own check.

    With several seeds each cell is the mean over seeds, followed by the standard deviation.
    """
    param = SWEEPS[kind][0]
    seeds = sorted({r["seed"] for r in rows})
    multi = len(seeds) > 1
    lines = [f"Sweep: {kind}; signed % error vs truth, per formula, scene and {param}"
             + (f"; mean and sd over seeds {seeds[0]}-{seeds[-1]}" if multi else ""), ""]
    scenes = list(dict.fromkeys(r["scene"] for r in rows))
    lw = max(18, max((len(x) for x in scenes), default=0) + 2)
    cw = 15 if multi else 9
    head = f"{param + ' =':<{lw}s}" + "".join(f"{v:>{cw}g}" for v in values)

    def cell(errs):
        if not errs:
            return "-".rjust(cw)
        if multi and len(errs) > 1:
            return f"{np.mean(errs):+.2f} {np.std(errs, ddof=1):5.2f}".rjust(cw)
        return f"{np.mean(errs):+{cw}.2f}"

    for n in names:
        lines += [f"{n}" + ("   (mean sd)" if multi else ""), head]
        for sc in scenes:
            cells = []
            for v in values:
                errs = [err_pct(r["volumes"].get(n), r["truth_mm3"]) for r in rows
                        if r["scene"] == sc and r.get(param, 0.0) == v and r["status"] == "COMPLETE"]
                cells.append(cell([e for e in errs if e is not None]))
            lines.append(f"  {sc:<{lw - 2}s}" + "".join(cells))
        for stat, key in (("all scenes, mean", "mean_pct"), ("all scenes, sd", "sd_pct")):
            ss = [summarise([r for r in rows if r.get(param, 0.0) == v and r["status"] == "COMPLETE"], [n])[n]
                  for v in values]
            lines.append(f"  {stat:<{lw - 2}s}" + "".join(_fmt(x.get(key), f"+{cw}.2f", cw) for x in ss))
        lines.append("")
    failed = [r["label"] for r in rows if r["status"] != "COMPLETE"]
    if failed:
        lines.append(f"failed runs: {', '.join(failed)}")
    ws = _widths(names)
    lines.append("")
    if kind == "scale":
        lines.append("V(k) / V(1) divided by k^3, per scene (1.000 = the volume scales exactly as k^3)")
        multi = len({r["seed"] for r in rows}) > 1

        def lab(r):
            return r["scene"] + (f" seed={r['seed']}" if multi else "")

        slw = _name_width([lab(r) for r in rows], 18)
        lines.append(f"{'scene':<{slw}s}{'k':>6s}" + "".join(f"{n:>{w}s}" for n, w in zip(names, ws)))
        ref = {(r["scene"], r["seed"]): r for r in rows if r.get("scale_k") == 1.0 and r["status"] == "COMPLETE"}
        for r in rows:
            if r["status"] != "COMPLETE" or r["scale_k"] == 1.0 or (r["scene"], r["seed"]) not in ref:
                continue
            r1, k = ref[(r["scene"], r["seed"])], r["scale_k"]
            cells = []
            for n, w in zip(names, ws):
                a, b = r["volumes"].get(n), r1["volumes"].get(n)
                cells.append(_fmt(a / b / k ** 3 if a is not None and b else None, f"{w}.4f", w))
            lines.append(f"{lab(r):<{slw}s}{k:6.2f}" + "".join(cells))
    if kind == "lid":
        lines.append("dV/d(offset), the slope of a straight-line fit over the offsets, divided by the bed area "
                     "(1.000 = V changes by area x offset)")
        groups = {}
        for r in rows:
            if r["status"] == "COMPLETE":
                groups.setdefault(r["label"], []).append(r)
        glw = _name_width(list(groups), 18)
        lines.append(f"{'scene':<{glw}s}{'area mm2':>10s}" + "".join(f"{n:>{w}s}" for n, w in zip(names, ws)))
        for label, rs in groups.items():
            offs = np.array([r["lid_offset_mm"] for r in rs])
            cells = []
            for n, w in zip(names, ws):
                vs = [r["volumes"].get(n) for r in rs]
                if any(v is None for v in vs) or len(set(offs)) < 2:
                    cells.append(_fmt(None, "", w))
                    continue
                slope = float(np.polyfit(offs, np.array(vs), 1)[0])
                cells.append(_fmt(slope / rs[0]["bed_area_mm2"], f"{w}.3f", w))
            lines.append(f"{label:<{glw}s}{rs[0]['bed_area_mm2']:10.1f}" + "".join(cells))
    return "\n".join(lines)


# ============================================================================ scan mode

def _truth_notes(pid):
    """Warnings about what one camera view can see of a phantom's truth volume (P10, W4)."""
    rec = S.phantom_truth(pid)
    lid = (rec.get("with_lid") or {}).get("L1") or {}
    if lid.get("hidden"):                       # P10: cavity_volume_mm3 includes the undermined pocket
        return [f"warning: {lid['hidden']:.1f} mm3 ({100 * lid['hidden'] / lid['volume']:.1f} %) of {pid}'s cavity is "
                f"hidden under the rim, so one camera view can see at most {lid['visible']:.1f} mm3; score a "
                f"single-view formula against that with --truth-mm3 {lid['visible']:.1f}"]
    if rec.get("total_volume_mm3"):            # W-series: volume_mm3 is the visible part
        return [f"note: {pid}'s volume_mm3 is the part one camera view can see; with its undermined pocket the "
                f"cavity holds {rec['total_volume_mm3']:.1f} mm3"]
    return []


def run_scan_mode(args, formulas, log):
    try:
        sid = args.scan_id or guess_scan_id(args.scan) or "local-scan"
    except ValueError as e:                     # several scans in DIR
        raise SystemExit(f"error: {e}")
    scan = load_scan(args.scan, sid)
    truth = args.truth_mm3
    truth_src = "--truth-mm3" if truth is not None else None
    notes = []
    if truth is None and args.truth_id:
        truth = S.truth_volume_mm3(args.truth_id)
        truth_src = f"{args.truth_id} ({S.phantom_truth(args.truth_id)['_file']})"
        notes = _truth_notes(args.truth_id)
    out = [f"volume_lab {__version__} scan {args.scan} (scan id {sid})", "",
           f"pipeline: segmentation {scan.segmentation_method}, best frame {scan.best_frame}, "
           f"grid {scan.w}x{scan.h}, wound {int(scan.wound.sum())} px "
           f"({scan.describe()['wound_valid_fraction']:.3f} valid), ring {int(scan.ring.sum())} px",
           "reported: " + ", ".join(f"{k} {v}" for k, v in scan.reported.items()),
           "quality: " + ", ".join(f"{k} {scan.quality.get(k)}" for k in
                                   ("plane_rmse_mm", "ring_coverage", "camera_distance_mm", "max_raise_mm")),
           "check (ours, reported, equal): " + ", ".join(f"{k} {v}" for k, v in scan.check_against_pipeline().items()),
           ""]
    if truth is not None:
        out.append(f"truth {truth:.1f} mm3 from {truth_src}")
    out += notes
    nw = _name_width([n for n, _ in formulas])
    out.append(f"{'formula':<{nw}s}{'volume mm3':>12s}{'error %':>10s}   description")
    vals = evaluate(scan, formulas)
    for n, f in formulas:
        v = vals.get(n)
        out.append(f"{n:<{nw}s}{_fmt(v, '12.1f', 12)}{_fmt(err_pct(v, truth), '+10.2f', 10)}   {F.describe(f)}")
    if vals.get("_errors"):
        out.append("formula errors: " + json.dumps(vals["_errors"]))
    unc = []
    if not args.no_uncertainty:
        out += ["", f"Monte Carlo uncertainty (n={args.mc_n}, sigma_k={args.sigma_k}, lid bootstrap, LiDAR noise)"]
        out.append(f"{'formula':<{nw}s}{'nominal':>10s}{'mean':>10s}{'sd':>9s}{'2.5%':>10s}{'97.5%':>10s}   "
                   "sd from: scale / lid / noise")
        for n in args.mc_formulas.split(","):
            if n not in dict(formulas):
                continue
            r = F.with_uncertainty(dict(formulas)[n], scan, n=args.mc_n, sigma_k=args.sigma_k, breakdown=True)
            r["formula"] = n
            unc.append(r)
            bd = r.get("breakdown_sd_mm3", {})
            out.append(f"{n:<{nw}s}{r['nominal_mm3']:10.1f}{r['mean_mm3']:10.1f}{r['sd_mm3']:9.1f}"
                       f"{r['ci95_mm3'][0]:10.1f}{r['ci95_mm3'][1]:10.1f}   "
                       f"{bd.get('scale', 0):.1f} / {bd.get('lid', 0):.1f} / {bd.get('noise', 0):.1f}  "
                       f"(noise {r['settings']['noise_mm_lidar_px']:.3f} mm per LiDAR px, {r['seconds']} s)")
    text = "\n".join(out)
    log(text)
    return text, {"scan": scan.describe(), "truth_mm3": truth, "truth_notes": notes, "volumes": vals,
                  "uncertainty": unc}


# ============================================================================ main

def build_parser():
    p = argparse.ArgumentParser(prog="python -m volume_lab.bench", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scenes", default=",".join(S.DEFAULT_SCENES),
                   help=f"comma list; 'all' for every available scene. Default: {','.join(S.DEFAULT_SCENES)}")
    p.add_argument("--seeds", type=int, default=1, help="random seeds per scene (1..N)")
    p.add_argument("--sweep", action="append", choices=sorted(SWEEPS), default=[],
                   help="sensitivity sweep; repeat for several")
    p.add_argument("--formula", action="append", default=[], metavar="MODULE:FUNCTION",
                   help="add your formula f(scan) -> mm^3 (module:function or path/file.py:function)")
    p.add_argument("--only", default=None, help="comma list of built-in formulas to keep")
    p.add_argument("--noise", type=float, default=None, help="depth noise sd in mm (default 0.4, as synthetic.py)")
    p.add_argument("--dropout", type=float, default=None, help="fraction of confidence-0 samples (default 0.05)")
    p.add_argument("--distance", type=float, default=None, help="camera distance in mm for every scene")
    p.add_argument("--tilt", type=float, default=None, help="camera tilt in degrees for every scene")
    p.add_argument("--visible", action="store_true", help="also report the camera-visible volume of the twins")
    p.add_argument("--uncertainty", action="store_true",
                   help="Monte Carlo uncertainty of the --mc-formulas on every scene (slow for slow formulas)")
    p.add_argument("--out", default=None, help="output directory (default $VOLUME_LAB_OUT or a temp dir)")
    p.add_argument("--csv", default=None, help="also write every row to this CSV file")
    p.add_argument("--cache", default=None, help="scene/run cache (default $VOLUME_LAB_CACHE or a temp dir)")
    p.add_argument("--no-cache", action="store_true", help="re-render and re-run everything")
    p.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1), help="parallel pipeline runs")
    p.add_argument("--scan", default=None, help="score the formulas on an existing pipeline output directory")
    p.add_argument("--scan-id", default=None,
                   help="scan id inside --scan (default: the one scan in DIR/state/work/, DIR/work/ or DIR/; "
                        "a flat copy needs none)")
    p.add_argument("--truth-mm3", type=float, default=None, help="true volume for --scan")
    p.add_argument("--truth-id", default=None,
                   help="phantom id for --scan truth (P1-P10 or W1-W8; P10 includes a pocket one view cannot see)")
    p.add_argument("--no-uncertainty", action="store_true", help="skip Monte Carlo in --scan mode")
    p.add_argument("--mc-n", type=int, default=200, help="Monte Carlo samples")
    p.add_argument("--mc-formulas", default="frustum,curved_lid", help="formulas to give an uncertainty")
    p.add_argument("--sigma-k", type=float, default=0.01, help="LiDAR scale sd for Monte Carlo (placeholder)")
    return p


def make_scenes(names, args, seeds, **overrides):
    common = {"noise_mm": args.noise, "dropout": args.dropout, "distance_mm": args.distance, "tilt_deg": args.tilt}
    out = []
    for name in names:
        for seed in seeds:
            out.append(S.get_scene(name, seed=seed, **{**common, **overrides}))
    return out


def main(argv=None, log=print):
    args = build_parser().parse_args(argv)
    t_start = time.time()
    formulas = collect_formulas(args.formula, args.only.split(",") if args.only else None)
    names = [n for n, _ in formulas]
    out_dir = args.out or default_dir("out")
    cache_dir = args.cache or default_dir("cache")
    if any(_inside_repo(p) for p in (out_dir, cache_dir, args.csv) if p):
        log("warning: --out, --cache or --csv is inside the repository; run outputs do not belong in git")
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    meta = {"date": stamp, "volume_lab": __version__, "python": platform.python_version(), "numpy": np.__version__,
            "argv": sys.argv[1:] if argv is None else list(argv), "formulas": names,
            "phantom_truth_dir": S.phantoms_dir()}

    if args.scan:
        text, res = run_scan_mode(args, formulas, log)
        with open(os.path.join(out_dir, "scan_scoreboard.txt"), "w") as f:
            f.write(text + "\n")
        with open(os.path.join(out_dir, "scan_results.json"), "w") as f:
            json.dump({"meta": meta, **res}, f, indent=2, default=str)
        log(f"\nwrote {out_dir}/scan_scoreboard.txt and scan_results.json")
        return res

    os.makedirs(cache_dir, exist_ok=True)
    scene_names = S.available_scenes() if args.scenes == "all" else [s.strip() for s in args.scenes.split(",") if s]
    seeds = list(range(1, max(1, args.seeds) + 1))
    base = make_scenes(scene_names, args, seeds)
    plan = {"base": base}
    for kind in args.sweep:
        param, values = SWEEPS[kind]
        if kind == "lid":
            continue
        plan[kind] = [sc for v in values for sc in make_scenes(scene_names, args, seeds, **{param: v})]
    all_scenes = [sc for group in plan.values() for sc in group]
    log(f"volume_lab {__version__}: {len(set(all_scenes))} scene runs, {len(formulas)} formulas, cache {cache_dir}, "
        f"phantom truth from {meta['phantom_truth_dir']}")
    status = dict(zip(all_scenes, run_scenes(all_scenes, cache_dir, args.jobs, args.no_cache, log)))

    visible = {}
    if args.visible:
        for sc in base:
            if sc.family == "twin":
                visible[sc.label] = _cached_visible(sc, cache_dir)
            elif sc.family == "synthetic":
                visible[sc.label] = sc.truth_mm3()          # the synthetic solid is fully visible

    title = (f"volume_lab {__version__} bench, {stamp}; python {meta['python']}, numpy {meta['numpy']}\n"
             f"scenes: {', '.join(scene_names)}; seeds {len(seeds)}; noise "
             f"{base[0].noise_mm if base else '-'} mm; dropout {base[0].dropout if base else '-'}; "
             f"truth: synthetic = closed-form rendered solid, P* = truth_step.json cavity_volume_mm3")
    base_rows = score_runs([status[sc] for sc in base], formulas)
    report = [scoreboard(base_rows, formulas, title, visible if args.visible else None)]
    done = sum(1 for r in base_rows if r["status"] == "COMPLETE")
    bad = [r["label"] for r in base_rows if r["status"] == "COMPLETE" and not r.get("pipeline_check_ok")]
    report.append(f"\nload_scan reproduced the pipeline's depth, bed area, peri-wound area and recess statistics "
                  f"on {done - len(bad)} of {done} runs" + (f" (mismatch: {bad})" if bad else ""))
    errs = [f"  {n} on {r['label']}: {msg}" for r in base_rows for n, msg in r["volumes"].get("_errors", {}).items()]
    if errs:
        report.append("\nFormula errors (shown as '-' above)\n" + "\n".join(errs))
    all_rows = [dict(r, sweep="base") for r in base_rows]
    sweeps_out = {}
    for kind in args.sweep:
        param, values = SWEEPS[kind]
        if kind == "lid":
            rows = score_runs([status[sc] for sc in base], formulas, lid_offsets=values)
        else:
            rows = score_runs([status[sc] for sc in plan[kind]], formulas)
        report.append("\n" + sweep_table(kind, rows, names, values))
        all_rows += [dict(r, sweep=kind) for r in rows]
        sweeps_out[kind] = {"param": param, "values": values, "summary": {
            f"{v:g}": summarise([r for r in rows if r.get(param, 0.0) == v], names) for v in values}}

    if args.uncertainty:
        mc_names = [n for n in args.mc_formulas.split(",") if n in dict(formulas)]
        lw, fw = _name_width([r["label"] for r in base_rows]), _name_width(mc_names, 14)
        report.append("\nMonte Carlo uncertainty (n=%d, sigma_k=%g; lid bootstrap; LiDAR-resolution noise)"
                      % (args.mc_n, args.sigma_k))
        report.append(f"{'scene':<{lw}s}{'formula':<{fw}s}{'nominal':>10s}{'mean':>10s}{'sd':>9s}{'2.5%':>10s}"
                      f"{'97.5%':>10s}{'truth':>10s}  in 95%?")
        n_in = n_all = 0
        for r in base_rows:
            if r["status"] != "COMPLETE":
                continue
            scan = load_scan(r["out_dir"])
            for n in mc_names:
                u = F.with_uncertainty(dict(formulas)[n], scan, n=args.mc_n, sigma_k=args.sigma_k)
                log(f"  Monte Carlo {r['label']}, {n}: {u['seconds']:.1f} s")
                inside = u["ci95_mm3"][0] <= r["truth_mm3"] <= u["ci95_mm3"][1]
                n_in, n_all = n_in + inside, n_all + 1
                report.append(f"{r['label']:<{lw}s}{n:<{fw}s}{u['nominal_mm3']:10.1f}{u['mean_mm3']:10.1f}"
                              f"{u['sd_mm3']:9.1f}{u['ci95_mm3'][0]:10.1f}{u['ci95_mm3'][1]:10.1f}"
                              f"{r['truth_mm3']:10.1f}  {'yes' if inside else 'no'}")
                r.setdefault("uncertainty", {})[n] = u
        report.append(f"the 95 % interval holds the truth on {n_in} of {n_all}; it covers random errors only, "
                      "not a formula's bias (LIDAR_VOLUME_GUIDE.md, section 6.9)")

    report.append("\nFormulas")
    nw = _name_width(names, 20)
    report += [f"  {n:<{nw}s}{F.describe(f)}" for n, f in formulas]
    report.append(f"total {time.time() - t_start:.1f} s; outputs in {out_dir}")
    text = "\n".join(report)
    log(text)
    with open(os.path.join(out_dir, "scoreboard.txt"), "w") as f:
        f.write(text + "\n")
    with open(os.path.join(out_dir, "results.json"), "w") as f:
        json.dump({"meta": meta, "summary": summarise(base_rows, names), "sweeps": sweeps_out, "rows": all_rows,
                   "visible_mm3": visible}, f, indent=2, default=str)
    if args.csv:
        write_csv(args.csv, all_rows, names)
    return {"rows": all_rows, "summary": summarise(base_rows, names), "text": text}


def _cached_visible(scene, cache_dir):
    key = os.path.join(cache_dir, f"visible-{scene.name}-{scene.key()}.json")
    if os.path.exists(key):
        with open(key) as f:
            return json.load(f)["visible_mm3"]
    v = S.visible_volume(scene)
    with open(key, "w") as f:
        json.dump({"visible_mm3": v, "scene": scene.label}, f)
    return v


def write_csv(path, rows, names):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    cols = ["sweep", "label", "scene", "family", "seed", "distance_mm", "tilt_deg", "rot_deg", "noise_mm", "dropout",
            "hole_mm", "scale_k", "lid_offset_mm", "status", "truth_mm3", "formula", "volume_mm3", "error_pct",
            "reported_depth_mm", "reported_bed_area_cm2", "segmentation"]
    with open(path, "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(cols)
        for r in rows:
            rep = r.get("reported") or {}
            for n in names:
                v = (r.get("volumes") or {}).get(n)
                wr.writerow([r.get("sweep"), r["label"], r["scene"], r["family"], r["seed"], r["distance_mm"],
                             r["tilt_deg"], r["rot_deg"], r["noise_mm"],
                             r["dropout"], r["hole_mm"], r["scale_k"], r.get("lid_offset_mm", 0.0), r["status"],
                             r["truth_mm3"], n,
                             "" if v is None else round(v, 3), "" if err_pct(v, r["truth_mm3"]) is None
                             else round(err_pct(v, r["truth_mm3"]), 4), rep.get("depth_mm"), rep.get("bed_area_cm2"),
                             r.get("segmentation")])


if __name__ == "__main__":
    main()
