#!/usr/bin/env python3
"""
frontier_explorer.py
Autonomous frontier exploration for RTAB-Map mapping in the digital twin.

The robot repeatedly drives to the nearest *frontier* - the border between
known free space and unexplored space in the 2D map - until no frontier is
left. Then it stops and prints how to save the map. Nothing is saved
automatically.

How it works (every `check_period` seconds):
  1. Read the latest 2D grid (/rtabmap/map): 0 = free, 100 = occupied, -1 = unknown.
  2. Frontier cells = free cells with at least one unknown neighbour.
  3. Group touching frontier cells into clusters; ignore clusters smaller than
     `min_frontier_size` cells (noise, gaps between depth rays).
  4. Send the nearest cluster as a Nav2 goal (NavigateToPose), facing away from
     the robot so the camera looks into the unexplored area.
  5. A goal that fails, times out, or makes no progress is blacklisted, so the
     robot never tries the same spot forever.
  6. When no usable frontier is found `done_checks` times in a row, exploration
     is complete: the robot stops and the node exits.

Limits, so exploration always ends:
  - max_radius:   frontiers farther than this from the start point are ignored.
                  Gaps in walls make the map "leak" to the outside world; without
                  a limit the robot could follow them into the empty world around
                  the maze. 12 m covers the ~20 x 20 m maze from anywhere inside.
  - max_duration: optional time limit in seconds (sim time); 0 = no limit.

Needs: RTAB-Map publishing /rtabmap/map and map -> base_footprint (TF),
and Nav2's navigate_to_pose action server.

Run (normally started by mapping_rtabmap_camera_only.sh --explore):
    python3 frontier_explorer.py --ros-args -p use_sim_time:=true
"""
import math
from collections import deque

import numpy as np
import rclpy
from action_msgs.msg import GoalStatus
from geometry_msgs.msg import PoseStamped, Twist
from nav2_msgs.action import NavigateToPose
from nav_msgs.msg import OccupancyGrid
from rclpy.action import ActionClient
from rclpy.duration import Duration
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy
from rclpy.time import Time
from tf2_ros import Buffer, TransformListener


class FrontierExplorer(Node):
    def __init__(self):
        super().__init__('frontier_explorer')

        p = self.declare_parameter
        self.map_topic = p('map_topic', '/rtabmap/map').value
        self.global_frame = p('global_frame', 'map').value
        self.robot_frame = p('robot_frame', 'base_footprint').value
        self.min_frontier_size = int(p('min_frontier_size', 10).value)    # cells (10 x 5 cm = 0.5 m)
        self.min_goal_distance = float(p('min_goal_distance', 0.4).value)  # m, ignore frontiers under the robot
        self.goal_timeout = float(p('goal_timeout', 120.0).value)          # s (sim time) per goal
        self.stuck_timeout = float(p('stuck_timeout', 30.0).value)         # s without moving 0.1 m
        self.blacklist_radius = float(p('blacklist_radius', 0.6).value)    # m around a failed goal
        self.done_checks = int(p('done_checks', 3).value)                  # empty checks in a row = done
        self.check_period = float(p('check_period', 2.0).value)            # s
        self.max_radius = float(p('max_radius', 12.0).value)               # m from start, 0 = no limit
        self.max_duration = float(p('max_duration', 0.0).value)            # s (sim time), 0 = no limit

        # RTAB-Map publishes the grid "latched" (transient local): it is sent
        # when the map changes, and a late subscriber only gets the stored copy
        # if it subscribes as transient local too. While the robot stands still
        # the map does not change, so a volatile-only subscriber would wait
        # forever. Subscribe both ways so either publisher style works.
        for durability in (DurabilityPolicy.TRANSIENT_LOCAL, DurabilityPolicy.VOLATILE):
            qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE,
                             durability=durability)
            self.create_subscription(OccupancyGrid, self.map_topic, self.on_map, qos)
        self.cmd_pub = self.create_publisher(Twist, '/cmd_vel', 10)
        self.goal_pub = self.create_publisher(PoseStamped, 'explore/current_goal', 10)

        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, self)
        self.nav = ActionClient(self, NavigateToPose, 'navigate_to_pose')

        self.map = None
        self.goal_handle = None
        self.goal_xy = None
        self.goal_sent_time = None
        self.goal_pending = False
        self.last_progress_xy = None
        self.last_progress_time = None
        self.blacklist = []
        self.empty_count = 0
        self.goals_reached = 0
        self.goals_failed = 0
        self.done = False
        self.start_xy = None
        self.start_time = None

        self.create_timer(self.check_period, self.tick)
        self.get_logger().info(
            f'Frontier explorer started: map={self.map_topic}, '
            f'min frontier={self.min_frontier_size} cells, max radius={self.max_radius} m, '
            f'max duration={self.max_duration or "none"} s - waiting for map and Nav2 ...')

    # ------------------------------------------------------------------ inputs
    def on_map(self, msg):
        if self.map is None:
            self.get_logger().info(
                f'Map received: {msg.info.width} x {msg.info.height} cells '
                f'at {msg.info.resolution:.2f} m')
        self.map = msg

    def robot_xy(self):
        try:
            t = self.tf_buffer.lookup_transform(self.global_frame, self.robot_frame, Time())
            return t.transform.translation.x, t.transform.translation.y
        except Exception:
            return None

    # -------------------------------------------------------------- frontiers
    def find_frontiers(self):
        m = self.map
        w, h, res = m.info.width, m.info.height, m.info.resolution
        ox, oy = m.info.origin.position.x, m.info.origin.position.y
        grid = np.asarray(m.data, dtype=np.int16).reshape(h, w)
        free = grid == 0
        unknown = grid == -1

        nb_unknown = np.zeros_like(unknown)
        nb_unknown[1:, :] |= unknown[:-1, :]
        nb_unknown[:-1, :] |= unknown[1:, :]
        nb_unknown[:, 1:] |= unknown[:, :-1]
        nb_unknown[:, :-1] |= unknown[:, 1:]
        frontier = free & nb_unknown

        # Group touching frontier cells (8-connectivity) into clusters
        remaining = set(map(tuple, np.argwhere(frontier)))
        clusters = []
        while remaining:
            seed = remaining.pop()
            queue, cluster = deque([seed]), [seed]
            while queue:
                r, c = queue.popleft()
                for dr in (-1, 0, 1):
                    for dc in (-1, 0, 1):
                        n = (r + dr, c + dc)
                        if n in remaining:
                            remaining.remove(n)
                            queue.append(n)
                            cluster.append(n)
            if len(cluster) >= self.min_frontier_size:
                cells = np.array(cluster)
                centre = cells.mean(axis=0)
                # goal = the cluster cell closest to its centre (always a free cell)
                r, c = cells[np.argmin(((cells - centre) ** 2).sum(axis=1))]
                clusters.append((ox + (c + 0.5) * res, oy + (r + 0.5) * res, len(cluster)))

        known = int(np.count_nonzero(grid != -1)) * res * res
        return clusters, known

    def blacklisted(self, x, y):
        return any(math.hypot(x - bx, y - by) < self.blacklist_radius for bx, by in self.blacklist)

    # -------------------------------------------------------------- main loop
    def tick(self):
        if self.done:
            return
        if self.map is None:
            self.get_logger().info('Waiting for the map ...', throttle_duration_sec=10.0)
            return
        robot = self.robot_xy()
        if robot is None:
            self.get_logger().info(f'Waiting for TF {self.global_frame} -> {self.robot_frame} ...',
                                   throttle_duration_sec=10.0)
            return
        if not self.nav.server_is_ready():
            self.get_logger().info('Waiting for Nav2 (navigate_to_pose) ...', throttle_duration_sec=10.0)
            return

        now = self.get_clock().now()
        if self.start_xy is None:
            self.start_xy, self.start_time = robot, now
            self.get_logger().info(f'Start point ({robot[0]:.2f}, {robot[1]:.2f}) - exploring')
        if self.max_duration > 0 and (now - self.start_time).nanoseconds * 1e-9 > self.max_duration:
            if self.goal_handle is not None:
                self.goal_handle.cancel_goal_async()
                self.goal_handle = None
            self.get_logger().warn(f'Time limit of {self.max_duration:.0f} s reached')
            self.finish(self.find_frontiers()[1])
            return
        if self.goal_pending:
            return
        if self.goal_handle is not None:
            self.watch_goal(robot, now)
            return

        clusters, known = self.find_frontiers()
        candidates = [(math.hypot(x - robot[0], y - robot[1]), x, y, n) for x, y, n in clusters
                      if not self.blacklisted(x, y)
                      and math.hypot(x - robot[0], y - robot[1]) >= self.min_goal_distance
                      and (self.max_radius <= 0 or
                           math.hypot(x - self.start_xy[0], y - self.start_xy[1]) <= self.max_radius)]

        if not candidates:
            self.empty_count += 1
            self.get_logger().info(
                f'No reachable frontier ({self.empty_count}/{self.done_checks}) - '
                f'mapped area {known:.1f} m2')
            if self.empty_count >= self.done_checks:
                self.finish(known)
            return

        self.empty_count = 0
        dist, x, y, n = min(candidates)
        self.get_logger().info(
            f'{len(candidates)} frontier(s), mapped area {known:.1f} m2 -> '
            f'going to ({x:.2f}, {y:.2f}), {dist:.1f} m away, {n} cells')
        self.send_goal(x, y, robot)

    def watch_goal(self, robot, now):
        elapsed = (now - self.goal_sent_time).nanoseconds * 1e-9
        moved = math.hypot(robot[0] - self.last_progress_xy[0], robot[1] - self.last_progress_xy[1])
        if moved > 0.1:
            self.last_progress_xy, self.last_progress_time = robot, now
        stuck = (now - self.last_progress_time).nanoseconds * 1e-9
        if elapsed > self.goal_timeout or stuck > self.stuck_timeout:
            reason = 'timed out' if elapsed > self.goal_timeout else 'no progress'
            self.get_logger().warn(f'Goal {reason} - cancelling and blacklisting it')
            self.goal_handle.cancel_goal_async()
            self.fail_goal()

    # ---------------------------------------------------------------- Nav2 I/O
    def send_goal(self, x, y, robot):
        yaw = math.atan2(y - robot[1], x - robot[0])  # face into the unexplored area
        goal = NavigateToPose.Goal()
        goal.pose.header.frame_id = self.global_frame
        goal.pose.header.stamp = self.get_clock().now().to_msg()
        goal.pose.pose.position.x = x
        goal.pose.pose.position.y = y
        goal.pose.pose.orientation.z = math.sin(yaw / 2.0)
        goal.pose.pose.orientation.w = math.cos(yaw / 2.0)
        self.goal_pub.publish(goal.pose)

        self.goal_xy = (x, y)
        self.goal_pending = True
        future = self.nav.send_goal_async(goal)
        future.add_done_callback(self.on_goal_response)

    def on_goal_response(self, future):
        self.goal_pending = False
        handle = future.result()
        if not handle.accepted:
            self.get_logger().warn('Nav2 rejected the goal - blacklisting it')
            self.fail_goal()
            return
        now = self.get_clock().now()
        self.goal_handle = handle
        self.goal_sent_time = now
        self.last_progress_time = now
        self.last_progress_xy = self.robot_xy() or self.goal_xy
        handle.get_result_async().add_done_callback(self.on_result)

    def on_result(self, future):
        if self.goal_handle is None:  # already handled (cancelled by timeout)
            return
        status = future.result().status
        if status == GoalStatus.STATUS_SUCCEEDED:
            self.goals_reached += 1
            self.goal_handle = None
            self.goal_xy = None
        else:
            self.get_logger().warn(f'Goal ended with status {status} - blacklisting it')
            self.fail_goal()

    def fail_goal(self):
        if self.goal_xy is not None:
            self.blacklist.append(self.goal_xy)
        self.goals_failed += 1
        self.goal_handle = None
        self.goal_xy = None

    # ------------------------------------------------------------------ finish
    def finish(self, known):
        self.done = True
        for _ in range(5):
            self.cmd_pub.publish(Twist())
        line = '=' * 64
        self.get_logger().info(
            f'\n{line}\n EXPLORATION COMPLETE - robot stopped\n'
            f' mapped area: {known:.1f} m2 | goals reached: {self.goals_reached}, '
            f'failed: {self.goals_failed}\n'
            f' Check the map in RViz. If it looks good, save it now with the\n'
            f' map_saver_cli command printed by the mapping script, then press\n'
            f' Ctrl+C in the mapping terminal.\n{line}')


def main():
    rclpy.init()
    node = FrontierExplorer()
    try:
        while rclpy.ok() and not node.done:
            rclpy.spin_once(node, timeout_sec=0.5)
        # publish a few more stops so the last command is definitely zero
        for _ in range(5):
            node.cmd_pub.publish(Twist())
            rclpy.spin_once(node, timeout_sec=0.1)
    except KeyboardInterrupt:
        pass
    node.destroy_node()
    rclpy.try_shutdown()


if __name__ == '__main__':
    main()
