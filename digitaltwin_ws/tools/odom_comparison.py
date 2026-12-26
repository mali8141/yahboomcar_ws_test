#!/usr/bin/env python3
"""
odom_comparison.py - compare wheel odometry, EKF odometry and ground truth
from one ROS 2 bag (offline, no ROS needed; uses the `rosbags` package).

Record (while the robot drives):
    ros2 bag record /odom_raw /odom /ground_truth/M3Pro/odom -o ~/bags/odom_test

Run:
    python3 odom_comparison.py ~/bags/odom_test [--out DIR] [--t-start S] [--t-end S]

Every trajectory is expressed relative to its own first pose, so all three
start at (0, 0) with heading 0. Output in DIR (default <bag>_odom):
    odom_comparison.png   path in the plane (left) and heading error over time (right)
    summary.csv           final / max / RMSE position and heading error per source
"""
import argparse
import csv
import math
from pathlib import Path

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from rosbags.highlevel import AnyReader

TOPICS = {
    "/ground_truth/M3Pro/odom": "Ground truth",
    "/odom_raw": "Wheel odometry",
    "/odom": "EKF (wheels + IMU)",
}
COLORS = {"Ground truth": "black", "Wheel odometry": "tab:red", "EKF (wheels + IMU)": "tab:blue"}


def yaw_from_quat(q):
    return math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))


def read_bag(path):
    data = {name: [] for name in TOPICS.values()}
    with AnyReader([Path(path)]) as reader:
        conns = [c for c in reader.connections if c.topic in TOPICS]
        missing = set(TOPICS) - {c.topic for c in conns}
        if missing:
            raise SystemExit(f"Topics missing in bag: {', '.join(sorted(missing))}")
        for conn, t_ns, raw in reader.messages(connections=conns):
            msg = reader.deserialize(raw, conn.msgtype)
            p = msg.pose.pose
            data[TOPICS[conn.topic]].append(
                (t_ns * 1e-9, p.position.x, p.position.y, yaw_from_quat(p.orientation)))
    return {k: np.array(v) for k, v in data.items()}


def relative_to_start(a):
    t, x, y, yaw = a.T
    c, s = math.cos(yaw[0]), math.sin(yaw[0])
    dx, dy = x - x[0], y - y[0]
    xr = c * dx + s * dy
    yr = -s * dx + c * dy
    yr_unwrapped = np.unwrap(yaw) - yaw[0]
    return np.column_stack([t, xr, yr, yr_unwrapped])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bag")
    ap.add_argument("--out", default=None)
    ap.add_argument("--t-start", type=float, default=None, help="seconds from bag start")
    ap.add_argument("--t-end", type=float, default=None, help="seconds from bag start")
    args = ap.parse_args()

    raw = read_bag(args.bag)
    t0 = min(a[0, 0] for a in raw.values() if len(a))
    for k, a in raw.items():
        if not len(a):
            raise SystemExit(f"No messages for {k}")
        a[:, 0] -= t0
        m = np.ones(len(a), bool)
        if args.t_start is not None:
            m &= a[:, 0] >= args.t_start
        if args.t_end is not None:
            m &= a[:, 0] <= args.t_end
        raw[k] = a[m]
    tr = {k: relative_to_start(a) for k, a in raw.items()}

    gt = tr["Ground truth"]
    out = Path(args.out) if args.out else Path(str(Path(args.bag).resolve()) + "_odom")
    out.mkdir(parents=True, exist_ok=True)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.6), gridspec_kw={"width_ratios": [1, 1.3]})
    rows = []
    for name, a in tr.items():
        ax1.plot(a[:, 1], a[:, 2], color=COLORS[name], lw=1.6 if name == "Ground truth" else 1.3,
                 ls="--" if name == "Ground truth" else "-", label=name)
        if name == "Ground truth":
            continue
        # interpolate ground truth at this source's timestamps
        gx = np.interp(a[:, 0], gt[:, 0], gt[:, 1])
        gy = np.interp(a[:, 0], gt[:, 0], gt[:, 2])
        gyaw = np.interp(a[:, 0], gt[:, 0], gt[:, 3])
        e_pos = np.hypot(a[:, 1] - gx, a[:, 2] - gy)
        e_yaw = np.degrees(a[:, 3] - gyaw)
        ax2.plot(a[:, 0], e_yaw, color=COLORS[name], label=name)
        rows.append([name, f"{e_pos[-1]:.3f}", f"{e_pos.max():.3f}", f"{math.sqrt((e_pos**2).mean()):.3f}",
                     f"{e_yaw[-1]:.1f}", f"{np.abs(e_yaw).max():.1f}"])
    ax1.plot(0, 0, "ko", ms=5)
    ax1.set_aspect("equal", adjustable="datalim")
    ax1.set_xlabel("x relative to start (m)")
    ax1.set_ylabel("y relative to start (m)")
    ax1.set_title("Path in the plane")
    ax1.grid(alpha=0.3)
    ax1.legend(fontsize=8, loc="best")
    ax2.axhline(0, color="black", lw=0.8)
    ax2.set_xlabel("Time (s)")
    ax2.set_ylabel("Heading error (deg)")
    ax2.set_title("Heading error against ground truth")
    ax2.grid(alpha=0.3)
    ax2.legend(fontsize=8, loc="best")
    fig.tight_layout()
    fig.savefig(out / "odom_comparison.png", dpi=200)

    header = ["source", "final_pos_err_m", "max_pos_err_m", "rmse_pos_m", "final_yaw_err_deg", "max_abs_yaw_err_deg"]
    with open(out / "summary.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    gt_len = np.hypot(np.diff(gt[:, 1]), np.diff(gt[:, 2])).sum()
    gt_turn = np.degrees(np.abs(np.diff(gt[:, 3])).sum())
    print(f"Ground truth: {gt[-1,0]-gt[0,0]:.1f} s, path length {gt_len:.2f} m, total turning {gt_turn:.0f} deg")
    print(("{:<20}" + "{:>21}" * 5).format(*header))
    for r in rows:
        print(("{:<20}" + "{:>21}" * 5).format(*r))
    print(f"Written to {out}")


if __name__ == "__main__":
    main()
