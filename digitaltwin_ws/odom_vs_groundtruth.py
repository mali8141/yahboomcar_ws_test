#!/usr/bin/env python3
"""
odom_vs_groundtruth.py
Measures how far Gazebo's wheel odometry (/odom_raw) drifts from the true pose
(/ground_truth/M3Pro/odom, from ground_truth_publisher).

Both poses are expressed relative to where the robot was when this node
started, so the two numbers are directly comparable.

Usage (sim running, in a second terminal):
    python3 odom_vs_groundtruth.py --ros-args -p use_sim_time:=true
    # check the EKF output instead of raw wheel odometry:
    python3 odom_vs_groundtruth.py --ros-args -p use_sim_time:=true -p odom_topic:=/odom
Then drive with teleop, e.g. rotate one full turn in place, or drive 2 m
straight. Prints a line every second; Ctrl+C prints a summary.
"""
import math

import rclpy
from rclpy.node import Node
from nav_msgs.msg import Odometry


def yaw_of(q):
    return math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))


def wrap(a):
    return math.atan2(math.sin(a), math.cos(a))


def relative(start, cur):
    """Pose of cur expressed in the frame of start: (dx, dy, dyaw)."""
    x0, y0, t0 = start
    x, y, t = cur
    dx, dy = x - x0, y - y0
    c, s = math.cos(-t0), math.sin(-t0)
    return (c * dx - s * dy, s * dx + c * dy, wrap(t - t0))


class OdomVsGT(Node):
    def __init__(self):
        super().__init__('odom_vs_groundtruth')
        self.odom = self.gt = None
        self.odom0 = self.gt0 = None
        self.odom_yaw_total = self.gt_yaw_total = 0.0
        self.last_odom_yaw = self.last_gt_yaw = None
        # Absolute turning (left and right both count), so errors can't cancel out
        self.odom_yaw_abs = self.gt_yaw_abs = 0.0
        self.odom_topic = self.declare_parameter('odom_topic', '/odom_raw').value
        self.create_subscription(Odometry, self.odom_topic, self.on_odom, 50)
        self.create_subscription(Odometry, '/ground_truth/M3Pro/odom', self.on_gt, 50)
        self.create_timer(1.0, self.report)
        self.get_logger().info(f'Waiting for {self.odom_topic} and /ground_truth/M3Pro/odom ...')

    @staticmethod
    def pose(msg):
        p = msg.pose.pose
        return (p.position.x, p.position.y, yaw_of(p.orientation))

    def on_odom(self, msg):
        self.odom = self.pose(msg)
        if self.odom0 is None:
            self.odom0 = self.odom
        if self.last_odom_yaw is not None:
            d = wrap(self.odom[2] - self.last_odom_yaw)
            self.odom_yaw_total += d
            self.odom_yaw_abs += abs(d)
        self.last_odom_yaw = self.odom[2]

    def on_gt(self, msg):
        self.gt = self.pose(msg)
        if self.gt0 is None:
            self.gt0 = self.gt
        if self.last_gt_yaw is not None:
            d = wrap(self.gt[2] - self.last_gt_yaw)
            self.gt_yaw_total += d
            self.gt_yaw_abs += abs(d)
        self.last_gt_yaw = self.gt[2]

    def numbers(self):
        o = relative(self.odom0, self.odom)
        g = relative(self.gt0, self.gt)
        dist_o = math.hypot(o[0], o[1])
        dist_g = math.hypot(g[0], g[1])
        pos_err = math.hypot(o[0] - g[0], o[1] - g[1])
        return dist_o, dist_g, pos_err

    def report(self):
        if self.odom is None or self.gt is None:
            return
        dist_o, dist_g, pos_err = self.numbers()
        self.get_logger().info(
            f'distance odom={dist_o:5.2f} m  true={dist_g:5.2f} m | '
            f'turned odom={math.degrees(self.odom_yaw_total):7.1f} deg  '
            f'true={math.degrees(self.gt_yaw_total):7.1f} deg | '
            f'position error={pos_err:4.2f} m')

    def summary(self):
        if self.odom is None or self.gt is None:
            print('No data received - is the sim running and ground_truth_publisher up?')
            return
        dist_o, dist_g, pos_err = self.numbers()
        yo, yg = math.degrees(self.odom_yaw_total), math.degrees(self.gt_yaw_total)
        ao, ag = math.degrees(self.odom_yaw_abs), math.degrees(self.gt_yaw_abs)
        print(f'\n===== {self.odom_topic} vs ground truth =====')
        print(f'net distance   : odom {dist_o:.2f} m   true {dist_g:.2f} m')
        print(f'net rotation   : odom {yo:.1f} deg   true {yg:.1f} deg')
        print(f'total turning  : odom {ao:.1f} deg   true {ag:.1f} deg', end='')
        if ag > 5:
            print(f'   (odom/true = {ao / ag:.3f}, heading error {abs(yo - yg):.1f} deg)')
        else:
            print()
        print(f'position error at end: {pos_err:.2f} m')


def main():
    rclpy.init()
    node = OdomVsGT()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    node.summary()
    node.destroy_node()
    rclpy.try_shutdown()


if __name__ == '__main__':
    main()
