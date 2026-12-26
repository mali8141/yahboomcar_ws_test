#!/usr/bin/env python3
"""
loc_error_report.py - compare the localization logs of several methods (offline, no ROS).

Input: CSV files written by localization_error_logger.py (one per method), and
optionally the per-leg CSVs of run_waypoints.py.

    python3 tools/loc_error_report.py --loc /tmp/loc_error_amcl.csv /tmp/loc_error_rtabmap*.csv \
        --nav /tmp/nav_*.csv --map src/slam/saved_maps/slamtoolbox_lidar/map_maze.yaml --out ~/eval_ch7

Output in --out (default ./loc_report):
    loc_error.png        position and heading error over the distance travelled
    trajectories.png     estimated and true path of every method (on the map, if --map is given)
    loc_table.tex        LaTeX rows for the localization table
    nav_table.tex        LaTeX rows for the navigation table (with --nav)
    summary.txt          the same numbers as plain text
"""
import argparse
import csv
import math
from collections import OrderedDict
from pathlib import Path

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

NAMES = {"amcl": "AMCL (LiDAR)", "rtabmap": "RTAB-Map", "rtabmap_cam_lidar": "RTAB-Map camera + LiDAR",
         "rtabmap_camera_lidar": "RTAB-Map camera + LiDAR", "rtabmap_cam_only": "RTAB-Map camera only",
         "rtabmap_camera_only": "RTAB-Map camera only"}
COLORS = ["tab:blue", "tab:orange", "tab:green", "tab:red", "tab:purple"]


def read_csv(path):
    with open(path) as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise SystemExit(f"{path} is empty")
    return rows


def pretty(label):
    return NAMES.get(label, label)


def loc_stats(rows):
    e = np.array([float(r["err_xy"]) for r in rows])
    y = np.array([float(r["err_yaw"]) for r in rows])
    return OrderedDict(mean=e.mean(), median=np.median(e), std=e.std(), max=e.max(),
                       rmse=math.sqrt((e ** 2).mean()), yaw=np.abs(y).mean(), n=len(e),
                       dist=float(rows[-1]["dist"]), time=float(rows[-1]["t"]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--loc", nargs="+", required=True, help="CSV files of localization_error_logger.py")
    ap.add_argument("--nav", nargs="*", default=[], help="CSV files of run_waypoints.py")
    ap.add_argument("--map", default=None, help="map YAML drawn under the trajectories")
    ap.add_argument("--out", default="loc_report")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    logs = OrderedDict()
    for p in args.loc:
        rows = read_csv(p)
        logs[rows[0]["label"] if rows[0]["label"] not in logs else Path(p).stem] = rows

    # ---- error over distance --------------------------------------------------------
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(9, 5.6), sharex=True)
    for k, (lab, rows) in enumerate(logs.items()):
        d = [float(r["dist"]) for r in rows]
        a1.plot(d, [float(r["err_xy"]) for r in rows], color=COLORS[k % 5], lw=1.2, label=pretty(lab))
        a2.plot(d, [float(r["err_yaw"]) for r in rows], color=COLORS[k % 5], lw=1.2, label=pretty(lab))
    a1.set_ylabel("Position error (m)")
    a2.set_ylabel("Heading error (deg)")
    a2.set_xlabel("Distance travelled (m)")
    a2.axhline(0, color="black", lw=0.7)
    for a in (a1, a2):
        a.grid(alpha=0.3)
    a1.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(out / "loc_error.png", dpi=200)
    plt.close(fig)

    # ---- trajectories ----------------------------------------------------------------
    n = len(logs)
    fig, axes = plt.subplots(1, n, figsize=(4.2 * n, 4.4), squeeze=False)
    bg = None
    if args.map:
        import yaml
        from PIL import Image
        m = yaml.safe_load(open(args.map))
        img = np.array(Image.open(Path(args.map).parent / m["image"]).convert("L"))
        r, (ox, oy) = m["resolution"], m["origin"][:2]
        bg = (img, [ox, ox + img.shape[1] * r, oy, oy + img.shape[0] * r])
    for k, (lab, rows) in enumerate(logs.items()):
        a = axes[0, k]
        if bg is not None:
            a.imshow(bg[0], cmap="gray", extent=bg[1], origin="upper", vmin=0, vmax=255)
        a.plot([float(r["gt_x"]) for r in rows], [float(r["gt_y"]) for r in rows], "k--", lw=1.2,
               label="Ground truth")
        a.plot([float(r["est_x"]) for r in rows], [float(r["est_y"]) for r in rows], color=COLORS[k % 5],
               lw=1.2, label="Estimate")
        a.set_title(pretty(lab), fontsize=10)
        a.set_aspect("equal")
        a.set_xlim(-10.5, 10.5)
        a.set_ylim(-10.5, 10.5)
        a.set_xlabel("x (m)")
        if k == 0:
            a.set_ylabel("y (m)")
        a.legend(fontsize=7, loc="lower right")
    fig.tight_layout()
    fig.savefig(out / "trajectories.png", dpi=200)
    plt.close(fig)

    # ---- tables ----------------------------------------------------------------------
    txt = ["Localization error against ground truth"]
    tex = []
    for lab, rows in logs.items():
        s = loc_stats(rows)
        txt.append(f"{pretty(lab):<28} mean {s['mean']:.3f}  median {s['median']:.3f}  std {s['std']:.3f}  "
                   f"max {s['max']:.3f}  RMSE {s['rmse']:.3f} m   mean|yaw| {s['yaw']:.2f} deg   "
                   f"({s['n']} samples, {s['dist']:.1f} m, {s['time']:.0f} s)")
        tex.append(f"{pretty(lab)} & {s['mean']:.3f} & {s['median']:.3f} & {s['std']:.3f} & {s['max']:.3f} & "
                   f"{s['rmse']:.3f} & {s['yaw']:.2f} \\\\")
    (out / "loc_table.tex").write_text("\n".join(tex) + "\n")

    if args.nav:
        txt.append("")
        txt.append("Navigation along the route")
        ntex = []
        for p in args.nav:
            rows = read_csv(p)
            lab = rows[0]["label"]
            ok = [r for r in rows if r["result"] == "succeeded"]
            t = sum(float(r["time"]) for r in rows)
            L = sum(float(r["path_length"]) for r in rows)
            rec = sum(int(r["recoveries"]) for r in rows)
            fe = np.mean([float(r["final_error"]) for r in ok]) if ok else float("nan")
            txt.append(f"{pretty(lab):<28} reached {len(ok)}/{len(rows)}  time {t:.0f} s  path {L:.1f} m  "
                       f"recoveries {rec}  final error {fe:.3f} m")
            ntex.append(f"{pretty(lab)} & {len(ok)}/{len(rows)} & {t:.0f} & {L:.1f} & {rec} & {fe:.2f} \\\\")
        (out / "nav_table.tex").write_text("\n".join(ntex) + "\n")

    (out / "summary.txt").write_text("\n".join(txt) + "\n")
    print("\n".join(txt))
    print(f"\nWritten to {out}")


if __name__ == "__main__":
    main()
