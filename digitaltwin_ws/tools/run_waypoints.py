#!/usr/bin/env python3
"""
run_waypoints.py - drive the fixed evaluation route with Nav2 and record every leg.

All navigation configurations drive the same route, so their results can be compared.
The default route is a 45 m loop through the maze: from the spawn pose (0, 0) to four
waypoints with at least 0.8 m clearance from obstacles, and back to the start.

Start it once a navigation pipeline is up (map visible in RViz2), in a second terminal:
    python3 tools/run_waypoints.py --ros-args -p use_sim_time:=true -p label:=amcl -p set_initial_pose:=true
    python3 tools/run_waypoints.py --ros-args -p use_sim_time:=true -p label:=rtabmap_cam_lidar
    python3 tools/run_waypoints.py --ros-args -p use_sim_time:=true -p label:=rtabmap_cam_only

Parameters
    label             name of the configuration (default "nav")
    csv_path          output CSV (default /tmp/nav_<label>_<date>.csv)
    set_initial_pose  true for AMCL: publishes the spawn pose as initial pose (default false)
    timeout           seconds of simulation time per leg before the goal is cancelled (default 600)
    gt_topic          default "/ground_truth/M3Pro/odom"

CSV columns per leg: label, leg, goal_x, goal_y, result (succeeded/failed/canceled/timeout),
time (s), recoveries, path_length (m, from ground truth), final_error (m, true position to goal).
A summary is printed at the end and written to <csv>_summary.txt.
"""
import csv
import math
from datetime import datetime

import rclpy
from geometry_msgs.msg import PoseStamped
from nav_msgs.msg import Odometry
from nav2_simple_commander.robot_navigator import BasicNavigator, TaskResult

# (x, y) in the map frame = world frame; the robot starts at (0, 0) facing +x
ROUTE = [(4.2, 5.0), (5.0, -3.2), (-5.0, -5.0), (-4.2, 4.6), (0.0, 0.0)]


def pose(nav, x, y, yaw):
    p = PoseStamped()
    p.header.frame_id = "map"
    p.header.stamp = nav.get_clock().now().to_msg()
    p.pose.position.x, p.pose.position.y = float(x), float(y)
    p.pose.orientation.z, p.pose.orientation.w = math.sin(yaw / 2.0), math.cos(yaw / 2.0)
    return p


class Runner(BasicNavigator):
    def __init__(self):
        super().__init__(node_name="waypoint_runner")
        self.label = self.declare_parameter("label", "nav").value
        self.csv_path = self.declare_parameter(
            "csv_path", f"/tmp/nav_{self.label}_{datetime.now():%Y%m%d_%H%M%S}.csv").value
        self.set_init = bool(self.declare_parameter("set_initial_pose", False).value)
        self.timeout = float(self.declare_parameter("timeout", 600.0).value)
        gt_topic = self.declare_parameter("gt_topic", "/ground_truth/M3Pro/odom").value
        self.gt = None
        self.leg_len = 0.0
        self.create_subscription(Odometry, gt_topic, self.on_gt, 20)

    def on_gt(self, msg):
        p = msg.pose.pose.position
        if self.gt is not None:
            self.leg_len += math.hypot(p.x - self.gt[0], p.y - self.gt[1])
        self.gt = (p.x, p.y)

    def now_s(self):
        return self.get_clock().now().nanoseconds * 1e-9


def main():
    rclpy.init()
    nav = Runner()
    rows = []
    f = open(nav.csv_path, "w", newline="")
    w = csv.writer(f)
    w.writerow(["label", "leg", "goal_x", "goal_y", "result", "time", "recoveries",
                "path_length", "final_error"])
    try:
        if nav.set_init:
            nav.setInitialPose(pose(nav, 0.0, 0.0, 0.0))
            nav.waitUntilNav2Active(localizer="amcl")
        else:
            nav.waitUntilNav2Active(localizer="robot_localization")   # skips the AMCL check
        while nav.gt is None:
            rclpy.spin_once(nav, timeout_sec=0.2)
        nav.get_logger().info(f"[{nav.label}] driving {len(ROUTE)} legs -> {nav.csv_path}")

        prev = nav.gt
        for i, (gx, gy) in enumerate(ROUTE, start=1):
            nx, ny = ROUTE[i] if i < len(ROUTE) else (gx + 1.0, gy)   # face the next waypoint
            yaw = math.atan2(ny - gy, nx - gx) if (nx, ny) != (gx, gy) else 0.0
            nav.leg_len = 0.0
            t0 = nav.now_s()
            rec = 0
            nav.goToPose(pose(nav, gx, gy, yaw))
            timed_out = False
            while not nav.isTaskComplete():
                fb = nav.getFeedback()
                if fb is not None:
                    rec = max(rec, fb.number_of_recoveries)
                if nav.now_s() - t0 > nav.timeout:
                    nav.cancelTask()
                    timed_out = True
                    break
            res = nav.getResult()
            result = "timeout" if timed_out else {TaskResult.SUCCEEDED: "succeeded",
                                                  TaskResult.FAILED: "failed",
                                                  TaskResult.CANCELED: "canceled"}.get(res, str(res))
            dt = nav.now_s() - t0
            err = math.hypot(nav.gt[0] - gx, nav.gt[1] - gy)
            row = [nav.label, i, gx, gy, result, f"{dt:.1f}", rec, f"{nav.leg_len:.2f}", f"{err:.3f}"]
            w.writerow(row)
            f.flush()
            rows.append(row)
            nav.get_logger().info(f"leg {i}: ({prev[0]:.1f}, {prev[1]:.1f}) -> ({gx}, {gy}) {result}, "
                                  f"{dt:.0f} s, {rec} recoveries, {nav.leg_len:.1f} m, error {err:.2f} m")
            prev = nav.gt
    except KeyboardInterrupt:
        nav.cancelTask()
    finally:
        f.close()
        ok = [r for r in rows if r[4] == "succeeded"]
        lines = [f"[{nav.label}] {nav.csv_path}",
                 f"goals reached      {len(ok)} of {len(ROUTE)}"]
        if rows:
            lines += [f"total time         {sum(float(r[5]) for r in rows):.0f} s",
                      f"total path length  {sum(float(r[7]) for r in rows):.1f} m",
                      f"recoveries         {sum(int(r[6]) for r in rows)}"]
        if ok:
            lines.append(f"final error (mean over reached goals) {sum(float(r[8]) for r in ok) / len(ok):.3f} m")
        print("\n" + "\n".join(lines), flush=True)
        with open(nav.csv_path.rsplit(".", 1)[0] + "_summary.txt", "w") as fs:
            fs.write("\n".join(lines) + "\n")
        nav.destroy_node()
        rclpy.try_shutdown()


if __name__ == "__main__":
    main()
