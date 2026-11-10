#!/usr/bin/env python3
"""
localization_error_logger.py

Measures how accurate the robot's localization is by comparing the pose the
localizer believes in (TF  map -> base_footprint) with Gazebo's ground truth
(/ground_truth/M3Pro/odom, published by ground_truth_publisher in the 'world'
frame).

Works for ANY localizer that publishes map -> odom, so the same tool is used
for the AMCL run and the RTAB-Map (camera) run - that is what makes the two
directly comparable in the thesis.

Assumption: the map frame coincides with the Gazebo world frame. This holds
when the map was built starting from the spawn pose (both slam_toolbox and
RTAB-Map put the map origin at the first robot pose). If not, pass the
offset via the offset_x / offset_y / offset_yaw parameters.

Output:
  * CSV with one row per sample:
      t, gt_x, gt_y, gt_yaw, est_x, est_y, est_yaw, err_xy, err_yaw_deg
  * running summary every `report_period` seconds and a final summary on Ctrl+C
    (RMSE / mean / max position error, RMSE yaw error, % of samples < 0.10 m)

Usage (standalone, next to either pipeline):
  python3 tools/localization_error_logger.py --ros-args \
      -p use_sim_time:=true -p label:=amcl -p csv_path:=/tmp/loc_error_amcl.csv
"""

import csv
import math

import rclpy
from nav_msgs.msg import Odometry
from rclpy.node import Node
from rclpy.time import Time
from tf2_ros import Buffer, TransformException, TransformListener


def yaw_from_quat(q) -> float:
    return math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))


def wrap(a: float) -> float:
    return math.atan2(math.sin(a), math.cos(a))


class LocalizationErrorLogger(Node):
    def __init__(self):
        super().__init__('localization_error_logger')

        self.declare_parameter('ground_truth_topic', '/ground_truth/M3Pro/odom')
        self.declare_parameter('map_frame', 'map')
        self.declare_parameter('base_frame', 'base_footprint')
        self.declare_parameter('csv_path', '/tmp/loc_error.csv')
        self.declare_parameter('label', 'localizer')
        self.declare_parameter('sample_period', 0.2)   # s between samples
        self.declare_parameter('report_period', 5.0)   # s between console reports
        self.declare_parameter('offset_x', 0.0)        # world -> map offset, if any
        self.declare_parameter('offset_y', 0.0)
        self.declare_parameter('offset_yaw', 0.0)

        gp = self.get_parameter
        self.map_frame = gp('map_frame').value
        self.base_frame = gp('base_frame').value
        self.label = gp('label').value
        self.sample_period = float(gp('sample_period').value)
        self.ox = float(gp('offset_x').value)
        self.oy = float(gp('offset_y').value)
        self.oyaw = float(gp('offset_yaw').value)

        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, self)

        self.csv_path = gp('csv_path').value
        self.csv_file = open(self.csv_path, 'w', newline='')
        self.writer = csv.writer(self.csv_file)
        self.writer.writerow(['t', 'gt_x', 'gt_y', 'gt_yaw', 'est_x', 'est_y', 'est_yaw',
                              'err_xy', 'err_yaw_deg'])

        self.err_xy = []
        self.err_yaw = []
        self.last_sample_t = None
        self.tf_warned = False

        self.create_subscription(Odometry, gp('ground_truth_topic').value, self.gt_cb, 10)
        self.create_timer(float(gp('report_period').value), self.report)

        self.get_logger().info(
            f'[{self.label}] comparing TF {self.map_frame}->{self.base_frame} with '
            f'{gp("ground_truth_topic").value}; writing {self.csv_path}')

    def gt_cb(self, msg: Odometry):
        now = self.get_clock().now().nanoseconds * 1e-9
        if self.last_sample_t is not None and now - self.last_sample_t < self.sample_period:
            return

        try:
            tf = self.tf_buffer.lookup_transform(self.map_frame, self.base_frame, Time())
        except TransformException as e:
            if not self.tf_warned:
                self.get_logger().warn(f'No {self.map_frame}->{self.base_frame} yet ({e}); '
                                       'waiting for the localizer...')
                self.tf_warned = True
            return
        self.last_sample_t = now

        # ground truth, expressed in the map frame
        p = msg.pose.pose.position
        gx_w, gy_w = p.x - self.ox, p.y - self.oy
        c, s = math.cos(-self.oyaw), math.sin(-self.oyaw)
        gx, gy = c * gx_w - s * gy_w, s * gx_w + c * gy_w
        gyaw = wrap(yaw_from_quat(msg.pose.pose.orientation) - self.oyaw)

        # localizer estimate
        t = tf.transform.translation
        ex, ey = t.x, t.y
        eyaw = yaw_from_quat(tf.transform.rotation)

        exy = math.hypot(ex - gx, ey - gy)
        eyaw_deg = math.degrees(abs(wrap(eyaw - gyaw)))
        self.err_xy.append(exy)
        self.err_yaw.append(eyaw_deg)
        self.writer.writerow([f'{now:.3f}', f'{gx:.4f}', f'{gy:.4f}', f'{gyaw:.4f}',
                              f'{ex:.4f}', f'{ey:.4f}', f'{eyaw:.4f}',
                              f'{exy:.4f}', f'{eyaw_deg:.3f}'])

    def summary(self) -> str:
        n = len(self.err_xy)
        if n == 0:
            return f'[{self.label}] no samples yet'
        rmse = math.sqrt(sum(e * e for e in self.err_xy) / n)
        rmse_yaw = math.sqrt(sum(e * e for e in self.err_yaw) / n)
        within = 100.0 * sum(1 for e in self.err_xy if e < 0.10) / n
        return (f'[{self.label}] n={n}  pos RMSE={rmse:.3f} m  mean={sum(self.err_xy) / n:.3f} m  '
                f'max={max(self.err_xy):.3f} m  yaw RMSE={rmse_yaw:.2f} deg  '
                f'<0.10 m: {within:.1f}%  last={self.err_xy[-1]:.3f} m')

    def report(self):
        self.csv_file.flush()
        self.get_logger().info(self.summary())

    def close(self):
        self.csv_file.close()


def main(args=None):
    rclpy.init(args=args)
    node = LocalizationErrorLogger()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        print('\nFINAL ' + node.summary())
        print(f'CSV: {node.csv_path}')
        node.close()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
