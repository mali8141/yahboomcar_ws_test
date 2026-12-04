# Digital Twin — ROSMASTER M3Pro

Gazebo Harmonic / ROS 2 Jazzy digital twin of the Yahboom ROSMASTER M3Pro,
developed as part of the thesis *"Autonomous Navigation and Path Planning
for the ROSMaster M3Pro Mobile Manipulator: A Digital Twin Approach Using
ROS 2."*

This workspace is the **simulation-only** side of the project. Real-hardware
code (arm driver, serial-port nodes, etc.) lives separately in
[`realworld_ws`](../realworld_ws) and is pulled into this workspace only
once a given feature reaches the point of sim-to-real transfer.

## Documentation

Each document covers one implemented feature: what changed, why it was
necessary, and how the pipeline works end to end.

1. [Gazebo Environment Setup](docs/01-gazebo-environment-setup.md) —
   world file, spawn pipeline, launch architecture
2. [Robot Base Movement](docs/02-robot-base-movement.md) — mecanum
   drive simulation via `planar_move`, the `ros2_control` attempt that
   was ruled out, and the wheel-friction/tipping fix
3. [Dual-LiDAR Integration](docs/03-lidar-integration.md) — simulated
   LiDAR sensors, scan merging/filtering, SLAM topic wiring
4. [Depth Camera Integration](docs/04-depth-camera-integration.md) —
   simulated RGB-D camera, topic layout, image orientation fix
5. [SLAM Mapping](docs/05-slam-mapping.md) —
   slam_toolbox setup, map saving, topic wiring
6. [Nav2 Navigation](docs/06-nav2-navigation.md) —
   Nav2 stack, AMCL, costmaps, path planning
7. [Simulated Audio Field](docs/07-sim-audio-field.md) —
   pre-baked audio field, IDW interpolation, `audio_field_builder`, `sim_audio_publisher`, pipeline design and limitations
8. [RTAB-Map Visual SLAM & Localization](docs/08-rtabmap-visual-slam-localization.md) —
   camera-based mapping (camera + LiDAR / camera only), EKF odometry fix,
   autonomous exploration, localization + Nav2 with camera + LiDAR and camera only

The full thesis write-up (`main.tex`/`main.pdf`) is in [`report/`](report/).

## Getting started

```bash
git clone https://github.com/mali8141/yahboomcar_ws_test.git
cd yahboomcar_ws_test/digitaltwin_ws
./environment_setup.sh
```

Before running any script in `pipelines/`, copy `.env.example` (repo root) to
`.env` and set `REPO_ROOT` to your checkout. Every script reads
`DIGITALTWIN_WS` from it to find `install/`, `config/` and the saved maps.
`.env` is machine-specific and is not tracked in git.

`environment_setup.sh` handles the full one-time setup: `rosdep` resolution,
the system packages `rosdep` misses (see the script's comments for why),
and the initial `colcon build`. It's safe to re-run any time.

After setup, in every new terminal:
```bash
source install/setup.bash
```

## Using Gazebo sim with realworld_ws

The sim can be used in conjunction with the real-hardware workspace (`realworld_ws`) to test sim-to-real transfer of SLAM and navigation pipelines. The sim publishes the same topics as the real robot, so any nodes that work in the sim should work on the real robot without much modification.

To use the sim with `realworld_ws`, first start the sim bridge in one terminal:
```sh
source install/setup.bash
ros2 launch yahboom_M3Pro_description gazebo_display.launch.py
```

Then in another terminal, start the real-hardware workspace:
```sh
cd ../realworld_ws/custom_scripts
./start_core_robot.sh --sim
```

In another terminal, you can then run any of the other compatible `realworld_ws` scripts. Not all sensors of the real robot have been simulated yet, so some scripts might fail.

As a replacement for the joy controller the following can be used to control the robot in the sim:
```sh
ros2 run teleop_twist_keyboard teleop_twist_keyboard
```

## Repository layout

Single colcon workspace under `src/`, grouped by subsystem:

```
digitaltwin_ws/
├── README.md
├── environment_setup.sh        # one-time dependency + build bootstrap
├── pipelines/                  # one command per task: start everything, Ctrl+C stops everything
│   ├── mapping_slamtoolbox_lidar.sh          # 2D map with slam_toolbox, LiDAR only          → docs/05
│   ├── mapping_rtabmap_camera_lidar.sh       # RTAB-Map map: camera + LiDAR + EKF odometry    → docs/08
│   ├── mapping_rtabmap_camera_only.sh        # RTAB-Map map: camera only, no LiDAR            → docs/08
│   │                                         #   (--explore: the robot maps the maze by itself)
│   ├── navigation_amcl_lidar.sh              # Nav2 + AMCL, LiDAR only                        → docs/06
│   ├── navigation_rtabmap_camera_lidar.sh    # Nav2 + RTAB-Map localization, camera + LiDAR   → docs/08
│   ├── navigation_rtabmap_camera_only.sh     # Nav2 + RTAB-Map localization, camera only      → docs/08
│   └── sim_backend_realworld.sh              # Gazebo + sim audio + battery as backend for realworld_ws
├── tools/
│   ├── frontier_explorer.py                  # autonomous exploration (used by --explore)
│   ├── odom_vs_groundtruth.py                # odometry vs. Gazebo ground truth
│   └── localization_error_logger.py          # localization error vs. ground truth → CSV
├── config/
│   └── ekf_sim.yaml                          # EKF: wheel speed + IMU gyro → /odom
├── docs/                       # one Markdown document per implemented feature (01–08)
├── report/                     # thesis write-up (LaTeX source, figures, PDF)
└── src/
    ├── yahboom_M3Pro_description/  # URDF/xacro, meshes, worlds, spawn + display launch files
    ├── M3Pro_navigation/           # Nav2 launch files and parameters (yahboom_M3Pro.yaml)
    ├── lidar/
    │   ├── ira_laser_tools/        # laserscan_multi_merger: /scan0 + /scan1 → /scan
    │   └── yahboom_laser_filter/   # laser scan filtering node
    └── slam/
        ├── slam_engine/            # slam_toolbox launch/config
        └── saved_maps/             # one folder per mapping method:
            ├── slamtoolbox_lidar/      #   map_maze.pgm/.yaml          (LiDAR, used by AMCL)
            ├── rtabmap_camera_lidar/   #   maze.pgm/.yaml + maze.db    (camera + LiDAR)
            └── rtabmap_camera_only/    #   maze.pgm/.yaml + maze.db    (camera only)
                                        #   .db files stay local (too large for git)
```

Script names follow `<task>_<method>_<sensors>.sh`. Run them from
`digitaltwin_ws/`, e.g. `./pipelines/navigation_rtabmap_camera_only.sh`.

### Pipelines at a glance

| Task | Command | Map |
|---|---|---|
| Map with LiDAR (slam_toolbox) | `./pipelines/mapping_slamtoolbox_lidar.sh` | `slamtoolbox_lidar/` |
| Map with camera + LiDAR | `./pipelines/mapping_rtabmap_camera_lidar.sh` | `rtabmap_camera_lidar/` |
| Map with camera only, robot explores by itself | `./pipelines/mapping_rtabmap_camera_only.sh --explore` | `rtabmap_camera_only/` |
| Navigate, LiDAR only (AMCL) | `./pipelines/navigation_amcl_lidar.sh` | `slamtoolbox_lidar/` |
| Navigate, camera + LiDAR | `./pipelines/navigation_rtabmap_camera_lidar.sh` | `rtabmap_camera_lidar/` |
| Navigate, camera only | `./pipelines/navigation_rtabmap_camera_only.sh` | `rtabmap_camera_only/` |

RTAB-Map mapping does not save the 2D map automatically: when the map looks
good, run the `map_saver_cli` command the script prints, then press Ctrl+C once.
Details and options: [docs/08](docs/08-rtabmap-visual-slam-localization.md).

Packages related to arm manipulation (`M3Pro_config`, `arm_kin`,
`arm_interface`, `M3Pro_MoveIt_demo`, etc.) and to features not yet started
(patrol, multi-robot) are intentionally **not** in this
workspace yet. They'll be copied in from the original Yahboom source as
each roadmap step is reached, rather than carried as unused dead weight.

## Environment this was developed and tested on

- Ubuntu 24.04
- ROS 2 Jazzy
- Gazebo Harmonic (gz-sim)
- Development laptop: Lenovo LOQ, NVIDIA GeForce RTX 5050