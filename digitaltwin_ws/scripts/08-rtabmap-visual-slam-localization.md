# RTAB-Map Visual SLAM, Localization & Camera-Based Navigation

This document covers how the RTAB-Map approach from `realworld_ws`
(`custom_scripts/mapper_rtab_visual_only.sh` and
`custom_scripts/mapper_rtab_full_fusion.sh`) was brought into the digital
twin, how the resulting map is used for localization and Nav2 navigation
(camera + LiDAR, and camera only), and which simulation problems had to be
fixed on the way.

## Files added

| File | Purpose |
|---|---|
| `digitaltwin_ws/run_rtab_full_fusion_pipeline.sh` | Mapping: RGB-D camera + merged LiDAR + EKF odometry + IMU → RTAB-Map database and 2D grid |
| `digitaltwin_ws/run_rtab_visual_only_pipeline.sh` | Mapping: RGB-D camera only, with RTAB-Map visual odometry (no LiDAR, no wheel odometry) |
| `digitaltwin_ws/run_visual_localization_pipeline.sh` | Localization + Nav2 on a saved RTAB-Map database, camera + LiDAR |
| `digitaltwin_ws/run_camera_only_localization_pipeline.sh` | Localization + Nav2 on a saved RTAB-Map database, camera only (no LiDAR anywhere) |
| `digitaltwin_ws/config/ekf_sim.yaml` | `robot_localization` EKF: wheel speed (`/odom_raw`) + IMU gyro (`/imu/data_raw`) → `/odom` |
| `digitaltwin_ws/odom_vs_groundtruth.py` | Diagnostic: compares any odometry topic with Gazebo ground truth (distance, total turning, heading and position error) |
| `digitaltwin_ws/src/slam/saved_maps/rtab_full_fusion/maze_rtab_full_fusion.pgm` / `.yaml` | 2D occupancy grid of the maze produced by the full-fusion pipeline |

The RTAB-Map database itself (`maze_rtab_full_fusion.db`, ~1.3 GB) is
**not** in git: it is over GitHub's 100 MB file limit. It is kept locally
and backed up separately (`*.db` is in `.gitignore`).

## Files modified

| File | Change |
|---|---|
| `src/yahboom_M3Pro_description/urdf/M3Pro.camera_links.xacro` | Camera image orientation fix: sensor `<pose>` and optical-joint `rpy` corrected (see `04-depth-camera-integration.md`) |
| `run_visual_mapping_pipeline.sh` | `--Grid/RangeMin 0.35` added so the LiDAR's hits on the robot body are not mapped as obstacles |
| `run_navigation_pipeline.sh` | Map path can be overridden: `MAP_PATH=/path/to/map.yaml ./run_navigation_pipeline.sh` (default unchanged: `map_maze.yaml`) |

Nav2's shared parameter file (`src/M3Pro_navigation/param/yahboom_M3Pro.yaml`)
is **not** modified. The RTAB-Map localization scripts write a temporary,
adjusted copy to `/tmp` at start-up, so the AMCL pipeline is unaffected.

## Existing pipeline reused as input

- `gazebo_display.launch.py` camera topics: `/camera/color/image_raw`,
  `/camera/depth/image_raw` (32FC1, metres), `/camera/color/camera_info`
  (see `04-depth-camera-integration.md`)
- `ira_laser_tools` merger: `/scan0` + `/scan1` → `/scan` (see `03-lidar-integration.md`)
- Gazebo IMU on `/imu/data_raw` and DiffDrive wheel odometry on `/odom_raw`
- Nav2 navigation servers via `M3Pro_navigation/launch/mapping_bringup_launch.py`
  (planner, controller, behaviours, BT navigator; no AMCL, no map_server)
- `ground_truth_publisher` (`/ground_truth/M3Pro/odom`) and
  `localization_error_logger.py` for evaluation

## Why these changes were necessary

### Mapping with the camera, as on the real robot

The real robot's RTAB-Map scripts build a 3D map from the RGB-D camera
(optionally fused with LiDAR and odometry). The digital twin previously only
had LiDAR SLAM (slam_toolbox, `05-slam-mapping.md`). Bringing the same
approach into simulation allows camera-based mapping and localization to be
developed and evaluated before deployment, and allows a direct comparison
with LiDAR-only AMCL on the same map.

Differences from the real-robot scripts, and why:

| Real robot (`realworld_ws`) | Digital twin | Reason |
|---|---|---|
| `/odom` from the bringup EKF, `/imu/data` from `imu_filter_madgwick` | `/odom` from `config/ekf_sim.yaml`; IMU read raw from `/imu/data_raw` | Neither node runs in `digitaltwin_ws`; Gazebo's IMU already reports orientation |
| `Reg/Strategy 3` | `Reg/Strategy 2` (visual + ICP) | RTAB-Map only accepts 0 (visual), 1 (ICP), 2 (visual + ICP) |
| `visual_odometry:=true` **and** `icp_odometry:=true` in full fusion | Both off; odometry comes from the EKF | `rtabmap.launch.py` would start its own odometry node, which then competes with the EKF for `/odom` and `odom → base_footprint` |
| Visual-only: `frame_id:=base_link` | `frame_id:=base_footprint` | `base_link` already has `base_footprint` as parent in the URDF; visual odometry publishing directly to `base_link` would give it two parents |
| `Vis/FeatureType 6` (GFTT/BRIEF) | `Vis/FeatureType 8` (ORB) | The installed OpenCV has no `xfeatures2d`; RTAB-Map fell back to ORB anyway and warned on every start |

### Wheel odometry miscounts turns → EKF

The first full-fusion map was unusable: the same walls appeared several times
at different angles, in the LiDAR grid as well as the camera cloud. Because
every sensor was misplaced the same way, the cause was the pose estimate, not
a sensor transform.

Gazebo's `DiffDrive` plugin computes odometry from wheel rotation and assumes
no slip. A four-wheel base can only turn by skidding its wheels sideways, so
every turn is counted wrong. Measured with `odom_vs_groundtruth.py`:

| Manoeuvre | Wheel odometry (`/odom_raw`) | Ground truth | Error |
|---|---|---|---|
| Rotate in place | 373.2° | 361.4° | +3.3 % |
| Turning arc | 71.9° | 59.5° | +21 % |
| Straight, first 1.5 m | 1.57 m | 1.54 m | 2 % |
| Position error after one turn + 1.5 m straight | | | 0.32 m (= 1.5 m × sin 12°) |

The heading error, not the distance error, causes the damage: each turn
leaves the robot a few degrees off, every later wall is drawn rotated, and
RTAB-Map rejected all loop closures that could have corrected it (see
*Known issues*).

Fix: a `robot_localization` EKF (`config/ekf_sim.yaml`) takes **forward and
sideways speed from the wheels** and **rotation rate from the IMU gyro**,
which measures the true rotation. Only the gyro *rate* is used, not the IMU's
absolute yaw: Gazebo's IMU orientation never drifts, which would make the
result unrealistically good compared with the real robot. The EKF publishes
`/odom` and `odom → base_footprint`, so Gazebo's own odometry TF is disabled
(`gazebo_display.launch.py bridge_tf:=false`) in every RTAB-Map pipeline.

This mirrors the real robot, where an EKF also provides `/odom` to RTAB-Map.
The AMCL / slam_toolbox pipelines keep using Gazebo's odometry and are not
affected: they correct heading continuously by scan matching, which is why
the problem never showed up there.

### LiDAR hits on the robot itself

With the odometry fixed, the 2D grid showed rows of dots along every path the
robot drove. Both LiDARs scan 360° from opposite corners of the chassis and
measure from 5 cm (`M3Pro.lidar_links.xacro`), so part of every scan hits the
robot's own body, wheels, arm base and the other LiDAR (~0.29 m away).
slam_toolbox never showed this because its config drops readings under 0.5 m
(`min_laser_range: 0.5`); RTAB-Map's grid uses everything by default.

Fix: `--Grid/RangeMin 0.35` in every script whose grid is built from the
LiDAR (`Grid/Sensor 0`). 0.35 m (not 0.25 m) is needed to also exclude the
other LiDAR. Not used in `run_rtab_visual_only_pipeline.sh`, whose grid comes
from the forward-looking depth camera.

### RTAB-Map topics are namespaced

`rtabmap.launch.py` publishes under `/rtabmap/...`. The 2D grid is
`/rtabmap/map`, not `/map`, so:

- the map must be saved with `map_saver_cli -t /rtabmap/map`;
- Nav2's global costmap static layer must read `/rtabmap/map` (done in the
  temporary Nav2 params, see below);
- RViz's Map display must be set to `/rtabmap/map`.

## How it works

### Mapping — `run_rtab_full_fusion_pipeline.sh`

```
Gazebo (bridge_tf:=false)
   ├─ /odom_raw (wheels) ─┐
   ├─ /imu/data_raw ──────┼──► EKF (config/ekf_sim.yaml) ──► /odom, TF odom→base_footprint
   │                      │
   ├─ /scan0, /scan1 ──► ira_laser_tools merger ──► /scan ──────────────┐
   ├─ /camera/color/image_raw ───────────────────────────────────────────┤
   ├─ /camera/depth/image_raw ───────────────────────────────────────────┤
   └─ /camera/color/camera_info ─────────────────────────────────────────┤
                                                                         ▼
                                    RTAB-Map (SLAM, odometry from TF odom→base_footprint)
                                      camera: place recognition / loop closures
                                      LiDAR:  ICP refinement + 2D grid (Grid/Sensor 0)
                                      IMU:    gravity constraint
                                                                         │
                              TF map→odom, /rtabmap/map, maze_rtab_full_fusion.db
```

Key RTAB-Map parameters:

| Parameter | Value | Meaning |
|---|---|---|
| `Reg/Strategy` | 2 | Loop closures found visually, refined with LiDAR ICP |
| `Reg/Force3DoF` | true | Planar robot: x, y, yaw only |
| `Grid/Sensor` | 0 | 2D grid from LiDAR |
| `Grid/RangeMin` | 0.35 | Ignore LiDAR hits on the robot itself |
| `Vis/FeatureType` | 8 | ORB features |
| `RGBD/LinearUpdate` / `AngularUpdate` | 0.05 | New map node every 5 cm / 0.05 rad |

On Ctrl+C the script saves the 2D grid (`map_saver_cli -t /rtabmap/map`) and
then stops RTAB-Map with SIGINT so the database is written completely. An
existing database is backed up first (`*.db.bak_<timestamp>`).

### Mapping — `run_rtab_visual_only_pipeline.sh`

Camera only: RTAB-Map's `rgbd_odometry` replaces the EKF and publishes
`odom → base_footprint` itself, so Gazebo's odometry TF is disabled and no
EKF runs. The 2D grid is projected from the depth image (`Grid/Sensor 1`,
`Grid/RangeMax 4.0`). `Odom/ResetCountdown 1` lets visual odometry recover
automatically after losing track. Status: not yet tested (see *Current status*).

### Localization + navigation

Both localization scripts load the saved database read-only
(`localization:=true`), start the same EKF used during mapping, and start
Nav2's navigation servers without AMCL or map_server. RTAB-Map publishes
`map → odom` and `/rtabmap/map`; no "2D Pose Estimate" click is needed.

```
Gazebo (bridge_tf:=false) ──► EKF ──► /odom, TF odom→base_footprint
        │
        ├─ camera ──────────────────────────► RTAB-Map (localization, .db read-only)
        ├─ /scan (camera + LiDAR script only) ─┘      │
        │                                              ├─ TF map→odom
        │                                              └─ /rtabmap/map ──► Nav2 global costmap
        │
        └─ obstacles ──► Nav2 local + global costmap obstacle layers
              camera + LiDAR script: /scan
              camera-only script:    /camera/obstacle_cloud (depth image → point cloud)
```

| | `run_visual_localization_pipeline.sh` | `run_camera_only_localization_pipeline.sh` |
|---|---|---|
| RTAB-Map localization | Camera finds the place, LiDAR refines it (`Reg/Strategy 2`, `subscribe_scan:=true`) | Camera only (`Reg/Strategy 0`, `subscribe_scan:=false`) |
| LiDAR merger | Running | Not started |
| Nav2 obstacle layers | LiDAR `/scan` | Depth-camera cloud `/camera/obstacle_cloud` |
| Odometry | Wheels + IMU gyro (EKF) | Wheels + IMU gyro (EKF) |
| Map | `maze_rtab_full_fusion.db` | `maze_rtab_full_fusion.db` |

**Temporary Nav2 params.** At start-up each script copies
`yahboom_M3Pro.yaml` to `/tmp/nav2_params_<mode>_<time>.yaml` and changes:

- global costmap `static_layer.map_topic` → `/rtabmap/map` (both scripts);
- camera only: both costmaps' `obstacle_layer` source `scan` replaced by a
  `PointCloud2` source on `/camera/obstacle_cloud`, with
  `min_obstacle_height 0.08` (the floor is ignored), `max_obstacle_height 0.6`,
  `obstacle_max_range 3.0`, `raytrace_max_range 3.5`.

**Camera obstacle cloud (camera only).** `rtabmap_util point_cloud_xyz`
converts `/camera/depth/image_raw` into `/camera/obstacle_cloud`
(`decimation 4`, `voxel_size 0.05`, depth 0.1–3.5 m). The depth image has no
camera_info of its own in the bridge; colour and depth come from the same
Gazebo RGB-D sensor (same resolution and intrinsics), so
`/camera/color/camera_info` is used for both.

**Options (both scripts):**

| Option | Effect |
|---|---|
| `--db <path>` | Use another RTAB-Map database |
| `--unknown-start` | Don't assume the spawn pose (`RGBD/StartAtOrigin false`); the robot must re-localize from the camera |
| `--eval` | Also run `localization_error_logger.py` → `/tmp/loc_error_rtabmap_<mode>_<time>.csv` |
| `--viz` (camera-only script) | Open `rqt_image_view` on the camera and `rtabmap_viz`, which shows detected features and the map image each localization match was made against |

## Simulation speed

Gazebo runs at about **0.3× real time** on the development laptop. All
sensor rates are reduced by the same factor (measured in wall-clock time:
`/odom_raw` ~16 Hz of 50 Hz, camera ~4.6 Hz of 15 Hz, LiDARs ~3.3 Hz of
10 Hz), so they are correct in simulation time. All nodes use
`use_sim_time:=true`, so RTAB-Map and Nav2 are unaffected; runs simply take
about three times longer in wall-clock time. The scripts' start-up delays
were increased accordingly (15 s for Gazebo, 15 s for loading the database).

## Known issues

### Loop closures rejected (`Not enough inliers 0/15`)

Most camera features in the maze come from the repeating checkerboard floor;
the walls are plain colours with no texture. Visual matches therefore often
fail RTAB-Map's geometric check and are rejected — correctly, since accepting
them would warp the map. This limits loop closure in full fusion and will
limit visual-only mapping and camera-only localization more. Adding textured
walls or posters to the world would help.

### Residual rotation in the top-left of the map

In the current full-fusion map, the top-left room and the corridor below it
are rotated by roughly 5–8° relative to the rest of the maze. This is
residual heading drift that no loop closure corrected. Mitigations: revisit
that area from a different direction before ending a mapping run, or add
LiDAR ICP odometry (seeded by the EKF) to the full-fusion pipeline.

### Camera field of view (camera-only navigation)

The camera only sees in front of the robot, while the LiDARs covered 360°.
With `run_camera_only_localization_pipeline.sh`, Nav2 cannot detect obstacles
beside or behind the robot, e.g. while turning or backing up. This is a
property of the sensor setup, not a bug.

### Database size

The full-fusion database is ~1.3 GB because a node is added every 5 cm and
each node stores the full RGB-D images. `RGBD/LinearUpdate 0.1` roughly
halves the size with little quality loss.

## Current status

- Full-fusion mapping works: walls are single and straight, no self-hit
  artefacts, 2D grid and database saved
  (`saved_maps/rtab_full_fusion/maze_rtab_full_fusion.*`).
- EKF verified against ground truth with `odom_vs_groundtruth.py`.
- Camera-only localization and navigation (`run_camera_only_localization_pipeline.sh`)
  running on the full-fusion map.
- Pending:
  - `--eval` runs for the three-way comparison (AMCL vs. RTAB-Map
    camera + LiDAR vs. RTAB-Map camera only) on the same map and goals;
  - `--unknown-start` re-localization test;
  - visual-only mapping (`run_rtab_visual_only_pipeline.sh`) not yet tested;
  - top-left map rotation (see *Known issues*).

## How to test

### One-time setup

```bash
sudo apt install ros-jazzy-rtabmap-ros ros-jazzy-robot-localization
cd digitaltwin_ws
colcon build --symlink-install
source install/setup.bash
```

Check that `.env` in the repo root points to this checkout
(`REPO_ROOT=...`): every script reads `DIGITALTWIN_WS` from it to find
`install/`, `config/` and `saved_maps/`.

### Verify the EKF against ground truth

```bash
# T1
ros2 launch yahboom_M3Pro_description gazebo_display.launch.py bridge_tf:=false
# T2
ros2 run robot_localization ekf_node --ros-args -r __node:=ekf_filter_node \
    --params-file config/ekf_sim.yaml -r odometry/filtered:=/odom
# T3
python3 odom_vs_groundtruth.py --ros-args -p use_sim_time:=true -p odom_topic:=/odom
# T4: rotate a full turn in place, drive an arc, drive 2 m straight
ros2 run teleop_twist_keyboard teleop_twist_keyboard
```

Pass: `total turning` ratio within ~1 % of 1.000, position error under ~0.1 m,
and `ros2 run tf2_ros tf2_monitor odom base_footprint` lists only
`ekf_filter_node`.

### Build a map

```bash
./run_rtab_full_fusion_pipeline.sh
ros2 run teleop_twist_keyboard teleop_twist_keyboard   # second terminal
```

Drive slowly through the whole maze and finish where you started. In RViz,
untick MapCloud / Camera Cloud and judge the 2D **Map**. Press **Ctrl+C once**
and wait for `Database saved`.

### Localize and navigate

```bash
./run_visual_localization_pipeline.sh           # camera + LiDAR
./run_camera_only_localization_pipeline.sh      # camera only
./run_camera_only_localization_pipeline.sh --viz   # + camera view and rtabmap_viz
```

| Check | Command | Expected |
|---|---|---|
| Map loaded | `ros2 topic echo /rtabmap/map --once --field info.width` | Grid width (non-zero) |
| Localization running | `ros2 run tf2_ros tf2_echo map odom` | A transform, no error |
| EKF only odometry source | `ros2 run tf2_ros tf2_monitor odom base_footprint` | Only `ekf_filter_node` |
| Camera matching the map | `ros2 topic echo /rtabmap/info --field loop_closure_id` | Non-zero now and then |
| Camera only: no LiDAR | `ros2 topic list \| grep "^/scan$"` | No output |
| Camera only: obstacle cloud | `ros2 topic hz /camera/obstacle_cloud` | A few Hz |
| Camera only: Nav2 source | `ros2 param get /local_costmap/local_costmap obstacle_layer.observation_sources` | `camera` |

In RViz set the Map display topic to `/rtabmap/map`, then send **Nav2 Goal**s.

### Evaluate (thesis comparison)

```bash
./run_visual_localization_pipeline.sh --eval
./run_camera_only_localization_pipeline.sh --eval
# AMCL on the same map:
MAP_PATH=$PWD/src/slam/saved_maps/rtab_full_fusion/maze_rtab_full_fusion.yaml ./run_navigation_pipeline.sh
python3 localization_error_logger.py --ros-args -p use_sim_time:=true \
    -p csv_path:=/tmp/loc_error_amcl.csv -p label:=amcl
```

Send the same goals in each run and compare the CSVs. Leave `--viz` off for
measurement runs: `rtabmap_viz` adds load to an already slower-than-real-time
simulation.

### View the saved 3D map

```bash
# interactive: Edit → View 3D map
rtabmap-databaseViewer src/slam/saved_maps/rtab_full_fusion/maze_rtab_full_fusion.db

# export a coloured point cloud (.ply) for CloudCompare / MeshLab
rtabmap-export --cloud --voxel 0.02 \
  --output_dir src/slam/saved_maps/rtab_full_fusion \
  src/slam/saved_maps/rtab_full_fusion/maze_rtab_full_fusion.db
```

While a localization script runs, the 3D map can also be shown in RViz:
**Add → By topic → `/rtabmap/mapData` → MapCloud**.
