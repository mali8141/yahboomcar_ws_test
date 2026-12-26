#!/usr/bin/env python3
"""
localization_error_logger.py - log the localization error against Gazebo ground truth.

Works with every localization method that publishes map -> odom (AMCL, RTAB-Map, ...):
the estimated pose is the TF map -> base_footprint, the true pose comes from
/ground_truth/M3Pro/odom. The robot is spawned at the world origin and every map
was built from there, so map and world frame coincide (optional offset below).

Start next to a navigation pipeline (the pipelines do this with --eval):
    python3 tools/localization_error_logger.py --ros-args -p use_sim_time:=true \
        -p label:=amcl -p csv_path:=/tmp/loc_error_amcl.csv

Parameters
    csv_path      output CSV (default /tmp/loc_error_<label>_<date>.csv)
    label         name of the method, written into every row (default "loc")
    rate          samples per second of simulation time (default 5.0)
    map_frame     default "map"
    base_frame    default "base_footprint"
    gt_topic      default "/ground_truth/M3Pro/odom"
    map_offset_x / map_offset_y / map_offset_yaw
                  pose of the map frame in the world frame, if a map was not
                  built from the spawn pose (default 0, 0, 0)

CSV columns: label, t (s since first sample), est_x, est_y, est_yaw, gt_x, gt_y,
gt_yaw, err_xy (m), err_yaw (deg, signed), dist (m travelled, from ground truth).
On Ctrl+C / SIGTERM a summary is printed and written to <csv>_summary.txt.
"""
import csv
import math
import signal
import time
from collections import deque
from datetime import datetime

import numpy as np
import rclpy
from rclpy.duration import Duration
from rclpy.executors import ExternalShutdownException
from rclpy.node import Node
from rclpy.time import Time
from nav_msgs.msg import Odometry
from tf2_ros import Buffer, TransformListener, TransformException


def yaw_of(q):
    return math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))


def wrap(a):
    return (a + math.pi) % (2.0 * math.pi) - math.pi


def summarize(err, yaw_err, t, dist):
    """Return summary lines for arrays of position error (m) and heading error (deg)."""
    if len(err) == 0:
        return ["No samples were logged (was map -> base_footprint available?)."]
    e = np.asarray(err)
    y = np.abs(np.asarray(yaw_err))
    below = np.nonzero(e < 0.3)[0]
    lines = [
        f"samples            {len(e)} over {t[-1]:.1f} s, {dist[-1]:.2f} m travelled",
        f"position error     mean {e.mean():.3f}  median {np.median(e):.3f}  std {e.std():.3f}"
        f"  max {e.max():.3f}  RMSE {math.sqrt((e ** 2).mean()):.3f}  final {e[-1]:.3f}  [m]",
        f"heading error      mean |.| {y.mean():.2f}  max |.| {y.max():.2f}  final {yaw_err[-1]:+.2f}  [deg]",
        f"first error < 0.3 m at t = {t[below[0]]:.1f} s" if len(below) else "error never below 0.3 m",
    ]
    return lines


class LocalizationErrorLogger(Node):
    def __init__(self):
        super().__init__("localization_error_logger")
        self.label = self.declare_parameter("label", "loc").value
        default_csv = f"/tmp/loc_error_{self.label}_{datetime.now():%Y%m%d_%H%M%S}.csv"
        self.csv_path = self.declare_parameter("csv_path", default_csv).value
        rate = float(self.declare_parameter("rate", 5.0).value)
        self.map_frame = self.declare_parameter("map_frame", "map").value
        self.base_frame = self.declare_parameter("base_frame", "base_footprint").value
        gt_topic = self.declare_parameter("gt_topic", "/ground_truth/M3Pro/odom").value
        self.off = (float(self.declare_parameter("map_offset_x", 0.0).value),
                    float(self.declare_parameter("map_offset_y", 0.0).value),
                    float(self.declare_parameter("map_offset_yaw", 0.0).value))

        self.tf_buffer = Buffer(cache_time=Duration(seconds=10.0))
        self.tf_listener = TransformListener(self.tf_buffer, self)
        self.gt = deque(maxlen=400)           # (t, x, y, yaw), a few seconds of ground truth
        self.create_subscription(Odometry, gt_topic, self.on_gt, 20)

        self.f = open(self.csv_path, "w", newline="")
        self.w = csv.writer(self.f)
        self.w.writerow(["label", "t", "est_x", "est_y", "est_yaw", "gt_x", "gt_y", "gt_yaw",
                         "err_xy", "err_yaw", "dist"])
        self.t0 = None
        self.last_stamp = None
        self.last_gt_xy = None
        self.dist = 0.0
        self.err, self.yaw_err, self.ts, self.ds = [], [], [], []
        self.warned = 0.0
        self.create_timer(1.0 / rate, self.on_timer)
        self.get_logger().info(f"[{self.label}] logging {self.map_frame}->{self.base_frame} "
                               f"against {gt_topic} -> {self.csv_path}")

    def on_gt(self, msg):
        p = msg.pose.pose
        t = Time.from_msg(msg.header.stamp).nanoseconds * 1e-9
        self.gt.append((t, p.position.x, p.position.y, yaw_of(p.orientation)))

    def gt_at(self, t):
        """Ground truth interpolated at time t, or None if t is not covered."""
        if len(self.gt) < 2 or t < self.gt[0][0] - 0.05 or t > self.gt[-1][0] + 0.2:
            return None
        g = np.array(self.gt)
        k = int(np.clip(np.searchsorted(g[:, 0], t), 1, len(g) - 1))
        (ta, xa, ya, wa), (tb, xb, yb, wb) = g[k - 1], g[k]
        s = 0.0 if tb == ta else float(np.clip((t - ta) / (tb - ta), 0.0, 1.0))
        return xa + s * (xb - xa), ya + s * (yb - ya), wrap(wa + s * wrap(wb - wa))

    def on_timer(self):
        try:
            tf = self.tf_buffer.lookup_transform(self.map_frame, self.base_frame, Time())
        except TransformException as ex:
            now = time.monotonic()
            if now - self.warned > 10.0:
                self.get_logger().warn(f"waiting for {self.map_frame}->{self.base_frame}: {ex}")
                self.warned = now
            return
        stamp = Time.from_msg(tf.header.stamp).nanoseconds * 1e-9
        if stamp == self.last_stamp:
            return                            # no new transform since the last sample
        g = self.gt_at(stamp)
        if g is None:
            return
        self.last_stamp = stamp

        # estimated pose in the map frame -> world frame
        tr, q = tf.transform.translation, tf.transform.rotation
        ox, oy, oyaw = self.off
        c, s = math.cos(oyaw), math.sin(oyaw)
        ex, ey = ox + c * tr.x - s * tr.y, oy + s * tr.x + c * tr.y
        eyaw = wrap(yaw_of(q) + oyaw)
        gx, gy, gyaw = g

        if self.last_gt_xy is not None:
            self.dist += math.hypot(gx - self.last_gt_xy[0], gy - self.last_gt_xy[1])
        self.last_gt_xy = (gx, gy)
        if self.t0 is None:
            self.t0 = stamp
        t = stamp - self.t0
        e_xy = math.hypot(ex - gx, ey - gy)
        e_yaw = math.degrees(wrap(eyaw - gyaw))

        self.w.writerow([self.label, f"{t:.3f}", f"{ex:.4f}", f"{ey:.4f}", f"{eyaw:.4f}",
                         f"{gx:.4f}", f"{gy:.4f}", f"{gyaw:.4f}", f"{e_xy:.4f}", f"{e_yaw:.3f}",
                         f"{self.dist:.3f}"])
        self.f.flush()
        self.err.append(e_xy)
        self.yaw_err.append(e_yaw)
        self.ts.append(t)
        self.ds.append(self.dist)

    def finish(self):
        lines = [f"[{self.label}] {self.csv_path}"] + summarize(self.err, self.yaw_err, self.ts, self.ds)
        print("\n" + "\n".join(lines), flush=True)
        self.f.close()
        with open(self.csv_path.rsplit(".", 1)[0] + "_summary.txt", "w") as fs:
            fs.write("\n".join(lines) + "\n")


def main():
    rclpy.init()
    node = LocalizationErrorLogger()
    # the AMCL pipeline stops its nodes with SIGTERM: treat it like Ctrl+C
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.finish()
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == "__main__":
    main()
