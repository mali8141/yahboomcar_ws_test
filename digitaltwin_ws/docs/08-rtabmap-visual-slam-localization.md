# RTAB-Map Visual SLAM, Localization & Camera-Based Navigation

This document covers how the RTAB-Map approach from `realworld_ws`
(`custom_scripts/mapper_rtab_visual_only.sh` and
`custom_scripts/mapper_rtab_full_fusion.sh`) was brought into the digital
twin: mapping with camera + LiDAR and with the camera only, autonomous
exploration, localization and Nav2 navigation on the resulting maps, and the
simulation problems that had to be fixed on the way.

## Files added

| File | Purpose |
|---|---|
| `pipelines/mapping_rtabmap_camera_lidar.sh` | Mapping: RGB-D camera + merged LiDAR + EKF odometry + IMU |
| `pipelines/mapping_rtabmap_camera_only.sh` | Mapping without LiDAR: RGB-D camera + EKF odometry (default) or visual odometry; `--explore` for autonomous exploration |
| `pipelines/navigation_rtabmap_camera_lidar.sh` | Localization + Nav2 on a saved RTAB-Map database, camera + LiDAR |
| `pipelines/navigation_rtabmap_camera_only.sh` | Localization + Nav2 on a saved RTAB-Map database, camera only (no LiDAR anywhere) |
| `src/M3Pro_navigation/param/ekf_sim.yaml` | `robot_localization` EKF: wheel speed (`/odom_raw`) + IMU gyro (`/imu/data_raw`) → `/odom` |
| `tools/frontier_explorer.py` | Autonomous frontier exploration, started by `mapping_rtabmap_camera_only.sh --explore` |
| `tools/odom_vs_groundtruth.py` | Diagnostic: compares an odometry topic with Gazebo ground truth |
| `tools/localization_error_logger.py` | Localization error vs. ground truth → CSV (`--eval`) |
| `src/slam/saved_maps/rtabmap_camera_lidar/maze.pgm` / `.yaml` | 2D grid of the camera + LiDAR map |
| `src/slam/saved_maps/rtabmap_camera_only/maze.pgm` / `.yaml` | 2D grid of the camera-only map |

The RTAB-Map databases (`maze.db`, up to ~1.3 GB) are **not** in git: they are
over GitHub's 100 MB file limit (`*.db` is in `.gitignore`). They are kept
locally next to their `.pgm`/`.yaml` and backed up separately.

## Files modified

| File | Change |
|---|---|
| `src/yahboom_M3Pro_description/urdf/M3Pro.camera_links.xacro` | Camera image orientation fix (see `04-depth-camera-integration.md`) |
| `src/slam/saved_maps/CMakeLists.txt` | Installs the map folders (see *Saved maps*) |
| `src/M3Pro_navigation/launch/localization_bringup_launch.py` | Default map path `slamtoolbox_lidar/map_maze.yaml` |

Nav2's shared parameter file (`src/M3Pro_navigation/param/yahboom_M3Pro.yaml`)
is **not** modified. Every RTAB-Map script that starts Nav2 writes a temporary,
adjusted copy to `/tmp`, so the AMCL pipeline is unaffected.

## Existing pipeline reused as input

- `gazebo_display.launch.py` camera topics: `/camera/color/image_raw`,
  `/camera/depth/image_raw` (32FC1, metres), `/camera/color/camera_info`
  (see `04-depth-camera-integration.md`)
- `ira_laser_tools` merger: `/scan0` + `/scan1` → `/scan` (see `03-lidar-integration.md`)
- Gazebo IMU on `/imu/data_raw` and DiffDrive wheel odometry on `/odom_raw`
- Nav2 navigation servers via `M3Pro_navigation/launch/mapping_bringup_launch.py`
  (planner, controller, behaviours, BT navigator; no AMCL, no map_server)
- `ground_truth_publisher` (`/ground_truth/M3Pro/odom`) for evaluation

## Pipelines at a glance

| Task | Command | Sensors | Map folder |
|---|---|---|---|
| Map, camera + LiDAR | `./pipelines/mapping_rtabmap_camera_lidar.sh` | camera, LiDAR, wheels + IMU | `rtabmap_camera_lidar/` |
| Map, camera only, robot explores | `./pipelines/mapping_rtabmap_camera_only.sh --explore` | camera, wheels + IMU | `rtabmap_camera_only/` |
| Map, camera only, you drive | `./pipelines/mapping_rtabmap_camera_only.sh` | camera, wheels + IMU | `rtabmap_camera_only/` |
| Navigate, camera + LiDAR | `./pipelines/navigation_rtabmap_camera_lidar.sh` | camera, LiDAR, wheels + IMU | `rtabmap_camera_lidar/` |
| Navigate, camera only | `./pipelines/navigation_rtabmap_camera_only.sh` | camera, wheels + IMU | `rtabmap_camera_only/` |

Run all commands from `digitaltwin_ws/`.

## Why these changes were necessary

### Mapping with the camera, as on the real robot

The real robot's RTAB-Map scripts build a 3D map from the RGB-D camera
(optionally fused with LiDAR and odometry). The digital twin previously only
had LiDAR SLAM (slam_toolbox, `05-slam-mapping.md`). Bringing the same
approach into simulation allows camera-based mapping and localization to be
developed and evaluated before deployment, and compared with LiDAR-only AMCL.

Differences from the real-robot scripts, and why:

| Real robot (`realworld_ws`) | Digital twin | Reason |
|---|---|---|
| `/odom` from the bringup EKF, `/imu/data` from `imu_filter_madgwick` | `/odom` from `src/M3Pro_navigation/param/ekf_sim.yaml`; IMU read raw from `/imu/data_raw` | Neither node runs in `digitaltwin_ws`; Gazebo's IMU already reports orientation |
| `Reg/Strategy 3` | `Reg/Strategy 2` (visual + ICP) | RTAB-Map only accepts 0 (visual), 1 (ICP), 2 (visual + ICP) |
| `visual_odometry:=true` **and** `icp_odometry:=true` in full fusion | Both off; odometry comes from the EKF | `rtabmap.launch.py` would start its own odometry node, competing with the EKF for `/odom` and `odom → base_footprint` |
| Visual only: `frame_id:=base_link` | `frame_id:=base_footprint` | `base_link` already has `base_footprint` as parent in the URDF |
| `Vis/FeatureType 6` (GFTT/BRIEF) | `Vis/FeatureType 8` (ORB) | The installed OpenCV has no `xfeatures2d`; RTAB-Map fell back to ORB anyway |

### Wheel odometry miscounts turns → EKF

The first camera + LiDAR map was unusable: the same walls appeared several
times at different angles, in the LiDAR grid as well as the camera cloud.
Because every sensor was misplaced the same way, the cause was the pose
estimate, not a sensor transform.

Gazebo's `DiffDrive` plugin computes odometry from wheel rotation and assumes
no slip. A four-wheel base can only turn by skidding its wheels sideways, so
every turn is counted wrong. Measured with `tools/odom_vs_groundtruth.py`:

| Manoeuvre | Wheel odometry (`/odom_raw`) | Ground truth | Error |
|---|---|---|---|
| Rotate in place | 373.2° | 361.4° | +3.3 % |
| Turning arc | 71.9° | 59.5° | +21 % |
| Straight, first 1.5 m | 1.57 m | 1.54 m | 2 % |
| Position error after one turn + 1.5 m straight | | | 0.32 m (= 1.5 m × sin 12°) |

Fix: a `robot_localization` EKF (`src/M3Pro_navigation/param/ekf_sim.yaml`) takes **forward and
sideways speed from the wheels** and **rotation rate from the IMU gyro**.
Only the gyro *rate* is used, not the IMU's absolute yaw: Gazebo's IMU
orientation never drifts, which would make the result unrealistically good
compared with the real robot. The EKF publishes `/odom` and
`odom → base_footprint`, so Gazebo's own odometry TF is disabled
(`gazebo_display.launch.py bridge_tf:=false`) in every RTAB-Map pipeline.

The AMCL / slam_toolbox pipelines keep using Gazebo's odometry and are not
affected: they correct heading continuously by scan matching.

### LiDAR hits on the robot itself

The camera + LiDAR grid then showed rows of dots along every path the robot
drove: both LiDARs scan 360° from opposite corners of the chassis and measure
from 5 cm, so part of every scan hits the robot's own body and the other LiDAR
(~0.29 m away). slam_toolbox drops readings under 0.5 m; RTAB-Map's grid uses
everything by default. Fix: `--Grid/RangeMin 0.35` wherever the grid is built
from the LiDAR. Not needed for camera-only mapping, whose grid comes from the
forward-looking depth camera.

### Camera-only mapping: visual odometry is not enough in this maze

With **visual odometry** (motion estimated from the camera alone), the
camera-only map broke up: visual odometry repeatedly lost track along the
plain-coloured walls, and each recovery drew the walls again in a different
place. Camera-only mapping therefore uses **EKF odometry by default** (wheels +
IMU), which is also exactly the sensor set of
`navigation_rtabmap_camera_only.sh`, so map and navigation match. Visual
odometry remains available with `--odom visual`.

### Camera-only mapping: false loop closures

Without LiDAR, RTAB-Map accepts a loop closure ("this place was visited
before") on visual feature matches alone. The maze's repeating checkerboard
floor makes different places look alike: with the original threshold of 10
matching features, a wrong loop closure was accepted, and the graph
optimisation then bent everything mapped so far. In the camera + LiDAR
pipeline the ICP check rejects such matches; camera-only needs stricter
visual verification instead:

| Parameter | Before | Now | Effect |
|---|---|---|---|
| `Vis/MinInliers` | 10 | 25 | 25 geometrically consistent feature matches needed |
| `RGBD/OptimizeMaxError` | 3.0 (default) | 1.0 | Reject a closure that would bend the map too far from the odometry |
| `RGBD/ProximityBySpace` | true | false | No extra links just because two poses are close |

`--no-loop-closure` disables loop-closure detection entirely (`Kp/MaxFeatures -1`),
which was used to confirm the cause: without loop closures the map stayed
intact. With the strict settings the camera-only map of the maze is complete,
with straight, single walls.

### RTAB-Map topics are namespaced

`rtabmap.launch.py` publishes under `/rtabmap/...`; the 2D grid is
`/rtabmap/map`, not `/map`. The map saver needs `-t /rtabmap/map`, Nav2's global
costmap static layer is pointed at `/rtabmap/map` (temporary params), and RViz's
Map display must be set to `/rtabmap/map`.

### `pkill -f` and script names

Every pipeline first kills leftovers of earlier runs with `pkill -f <pattern>`,
which matches the **whole command line**, including the script's own name.
After the scripts were renamed to `*_rtabmap_*.sh`, the pattern `"rtabmap"`
killed the script itself. All scripts now use
`"rtabmap_(slam|odom|util|viz|launch)"`, which only matches RTAB-Map's own
programs. Keep this in mind when renaming scripts.

## How it works

### Mapping — `mapping_rtabmap_camera_lidar.sh`

```
Gazebo (bridge_tf:=false)
   ├─ /odom_raw (wheels) ─┐
   ├─ /imu/data_raw ──────┼──► EKF (src/M3Pro_navigation/param/ekf_sim.yaml) ──► /odom, TF odom→base_footprint
   ├─ /scan0, /scan1 ──► merger ──► /scan ──────────────────────────────┐
   ├─ /camera/color/image_raw ──────────────────────────────────────────┤
   ├─ /camera/depth/image_raw ──────────────────────────────────────────┤
   └─ /camera/color/camera_info ────────────────────────────────────────┤
                                                                        ▼
                                RTAB-Map (SLAM, odometry from TF odom→base_footprint)
                                  camera: place recognition / loop closures
                                  LiDAR:  ICP refinement + 2D grid (Grid/Sensor 0)
                                  IMU:    gravity constraint
                                                                        │
                                   TF map→odom, /rtabmap/map, rtabmap_camera_lidar/maze.db
```

| Parameter | Value | Meaning |
|---|---|---|
| `Reg/Strategy` | 2 | Loop closures found visually, refined with LiDAR ICP |
| `Reg/Force3DoF` | true | Planar robot: x, y, yaw only |
| `Grid/Sensor` | 0 | 2D grid from LiDAR |
| `Grid/RangeMin` | 0.35 | Ignore LiDAR hits on the robot itself |
| `Vis/FeatureType` | 8 | ORB features |
| `RGBD/LinearUpdate` / `AngularUpdate` | 0.05 | New map node every 5 cm / 0.05 rad |

### Mapping — `mapping_rtabmap_camera_only.sh`

| Option | Effect |
|---|---|
| *(none)* | EKF odometry, you drive with teleop |
| `--explore` | EKF odometry; Nav2 + `tools/frontier_explorer.py` drive the robot until the maze is mapped |
| `--odom visual` | Visual odometry (`rgbd_odometry`), no wheels/IMU; map saved to `rtabmap_camera_only_visual_odom/` |
| `--no-loop-closure` | Loop-closure detection off (diagnostic) |

The 2D grid is projected from the depth image (`Grid/Sensor 1`,
`Grid/RangeMax 4.0`), loop closures are camera-only (`Reg/Strategy 0`) with the
strict settings above, and a node is added every 10 cm.

### Autonomous exploration — `--explore`

`--explore` additionally starts the depth-camera obstacle cloud, Nav2 (camera
obstacles, see *Localization + navigation*) and `tools/frontier_explorer.py`.
Every 2 seconds the explorer:

1. reads the 2D grid from `/rtabmap/map` (0 free, 100 occupied, −1 unknown);
2. marks **frontier** cells: free cells with at least one unknown neighbour;
3. groups touching frontier cells into clusters and ignores clusters smaller
   than 10 cells (0.5 m: noise, gaps between depth rays);
4. sends the nearest cluster as a Nav2 goal, **facing away from the robot**, so
   the forward-looking camera sees the unexplored area;
5. blacklists goals that fail, take longer than 120 s, or make no progress for
   30 s, so the robot never retries the same spot;
6. when no usable frontier is found three checks in a row, stops the robot and
   prints `EXPLORATION COMPLETE`.

Two limits make sure exploration ends: frontiers farther than **12 m** from the
start point are ignored (gaps in walls let the map "leak" into the empty world
around the maze), and an optional time limit (`max_duration`). All values are
ROS parameters at the top of `tools/frontier_explorer.py`.

The explorer subscribes to `/rtabmap/map` both as *transient local* and as
*volatile*: RTAB-Map publishes the grid latched, so a subscriber that starts
after the map was sent (the explorer starts last) only receives the stored copy
if it subscribes as transient local. While the robot stands still the map does
not change, so a volatile-only subscriber would wait forever.

### Saving a map (manual)

RTAB-Map writes the `.db` continuously while mapping; at start an existing
`.db` is renamed to `maze.db.bak_<date_time>`. The 2D grid is **not** saved
automatically, so a failed run never overwrites a good `.pgm`. When the map
looks good, while mapping is still running:

```bash
ros2 run nav2_map_server map_saver_cli \
  -f src/slam/saved_maps/rtabmap_camera_only/maze \
  -t /rtabmap/map --ros-args -p use_sim_time:=true
```

(the script prints this command with the right folder), then press **Ctrl+C
once** and wait for `Database saved`. If the saver times out, ask RTAB-Map to
publish the map again and repeat:

```bash
ros2 service call /rtabmap/publish_map rtabmap_msgs/srv/PublishMap \
  "{global_map: true, optimized: true, graph_only: false}"
```

### Localization + navigation

Both navigation scripts load the saved database read-only
(`localization:=true`), start the same EKF used during mapping, and start Nav2's
navigation servers without AMCL or map_server. RTAB-Map publishes `map → odom`
and `/rtabmap/map`; no "2D Pose Estimate" click is needed.

| | `navigation_rtabmap_camera_lidar.sh` | `navigation_rtabmap_camera_only.sh` |
|---|---|---|
| Default map | `rtabmap_camera_lidar/maze.db` | `rtabmap_camera_only/maze.db` |
| RTAB-Map localization | Camera finds the place, LiDAR refines it (`Reg/Strategy 2`) | Camera only (`Reg/Strategy 0`, no scan input) |
| LiDAR merger | Running | Not started |
| Nav2 obstacle layers | LiDAR `/scan` | Depth-camera cloud `/camera/obstacle_cloud` |
| Odometry | Wheels + IMU gyro (EKF) | Wheels + IMU gyro (EKF) |

**Temporary Nav2 params.** Each script copies `yahboom_M3Pro.yaml` to `/tmp`
and sets the global costmap's static layer to `/rtabmap/map`; camera-only also
replaces both obstacle layers' `scan` source with a `PointCloud2` source on
`/camera/obstacle_cloud` (`min_obstacle_height 0.08` so the floor is ignored,
`max_obstacle_height 0.6`, `obstacle_max_range 3.0`).

**Camera obstacle cloud.** `rtabmap_util point_cloud_xyz` converts
`/camera/depth/image_raw` into `/camera/obstacle_cloud` (decimation 4, 5 cm
voxels, depth 0.1–3.5 m), using `/camera/color/camera_info`: colour and depth
come from the same Gazebo sensor with identical intrinsics.

**Options:**

| Option | Effect |
|---|---|
| `--db <path>` | Use another RTAB-Map database |
| `--unknown-start` | Don't assume the spawn pose; re-localize from the camera |
| `--eval` | Also run `tools/localization_error_logger.py` → `/tmp/loc_error_rtabmap_<mode>_<time>.csv` |
| `--viz` (camera only) | Open the camera view and `rtabmap_viz` (features and matched map images) |

## Saved maps

```
src/slam/saved_maps/
├── slamtoolbox_lidar/      map_maze.pgm / .yaml          (slam_toolbox, used by AMCL)
├── rtabmap_camera_lidar/   maze.pgm / .yaml + maze.db    (camera + LiDAR)
└── rtabmap_camera_only/    maze.pgm / .yaml + maze.db    (camera only)
```

One folder per mapping method, named like the pipeline that builds it. Only
`slamtoolbox_lidar/` must be installed by the `saved_maps` package (AMCL loads
it through the package path); the RTAB-Map scripts read their maps from `src/`
directly. Without `colcon build --symlink-install`, installing the RTAB-Map
folders copies the `.db` files into `install/`.

## Simulation speed

Gazebo runs at about **0.3× real time** on the development laptop; all sensor
rates are reduced by the same factor in wall-clock time (`/odom_raw` ~16 of
50 Hz, camera ~4.6 of 15 Hz, LiDARs ~3.3 of 10 Hz). All nodes use
`use_sim_time:=true`, so RTAB-Map and Nav2 are unaffected; runs simply take
longer. Start-up delays in the scripts account for this.

## Known issues

- **Repetitive, low-texture world.** Most visual features come from the
  checkerboard floor; the walls are plain colours. This is the root cause of
  visual-odometry failure and false loop closures in camera-only mode. Textured
  walls or posters would help.
- **Residual rotation in the camera + LiDAR map.** The top-left room of
  `rtabmap_camera_lidar/` is rotated by roughly 5–8°. The camera-only map does
  not show this.
- **Camera field of view.** Camera-only navigation cannot see obstacles beside
  or behind the robot (the LiDARs covered 360°). Exploration and navigation
  can therefore bump into walls while turning.
- **Database size.** A camera + LiDAR database is ~1.3 GB (a node every 5 cm
  with full RGB-D images); `RGBD/LinearUpdate 0.1` roughly halves it.

## Current status

- Camera + LiDAR mapping works (EKF odometry, self-hit filtering).
- Camera-only mapping works with EKF odometry and strict loop closures; the
  robot maps the maze autonomously with `--explore`
  (`rtabmap_camera_only/maze.*`).
- Navigation runs on all three maps: AMCL (LiDAR), RTAB-Map camera + LiDAR,
  RTAB-Map camera only.
- Pending: `--eval` runs for the three-way comparison on identical goals, and
  the `--unknown-start` re-localization test.

## How to test

### One-time setup

```bash
sudo apt install ros-jazzy-rtabmap-ros ros-jazzy-robot-localization
cd digitaltwin_ws
colcon build --symlink-install
source install/setup.bash
```

`.env` in the repo root must point to this checkout (`REPO_ROOT=...`).

### Verify the EKF against ground truth

```bash
ros2 launch yahboom_M3Pro_description gazebo_display.launch.py bridge_tf:=false   # T1
ros2 run robot_localization ekf_node --ros-args -r __node:=ekf_filter_node \
    --params-file src/M3Pro_navigation/param/ekf_sim.yaml -r odometry/filtered:=/odom                  # T2
python3 tools/odom_vs_groundtruth.py --ros-args -p use_sim_time:=true -p odom_topic:=/odom  # T3
ros2 run teleop_twist_keyboard teleop_twist_keyboard                               # T4
```

Rotate a full turn, drive an arc and 2 m straight. Pass: total-turning ratio
within ~1 % of 1.000, position error under ~0.1 m.

### Build a camera-only map automatically

```bash
./pipelines/mapping_rtabmap_camera_only.sh --explore
```

Wait for `EXPLORATION COMPLETE`, check the map in RViz (Map display on
`/rtabmap/map`), save it with the printed command, then Ctrl+C once.

### Navigate

```bash
./pipelines/navigation_rtabmap_camera_only.sh          # camera only
./pipelines/navigation_rtabmap_camera_lidar.sh         # camera + LiDAR
./pipelines/navigation_amcl_lidar.sh                   # LiDAR only (needs 2D Pose Estimate)
```

| Check | Command | Expected |
|---|---|---|
| Map loaded | `ros2 topic echo /rtabmap/map --once --field info.width` | Non-zero |
| Localization running | `ros2 run tf2_ros tf2_echo map odom` | A transform |
| EKF only odometry source | `ros2 run tf2_ros tf2_monitor odom base_footprint` | Only `ekf_filter_node` |
| Camera matching the map | `ros2 topic echo /rtabmap/info --field loop_closure_id` | Non-zero now and then |
| Camera only: no LiDAR | `ros2 topic list \| grep "^/scan$"` | No output |
| Camera only: obstacle cloud | `ros2 topic hz /camera/obstacle_cloud` | A few Hz |

### Evaluate (thesis comparison)

```bash
./pipelines/navigation_rtabmap_camera_only.sh --eval
./pipelines/navigation_rtabmap_camera_lidar.sh --eval
python3 tools/localization_error_logger.py --ros-args -p use_sim_time:=true \
    -p csv_path:=/tmp/loc_error_amcl.csv -p label:=amcl    # next to the AMCL pipeline
```

Send the same goals in each run and compare the CSVs. Leave `--viz` off for
measurement runs.

### View a saved 3D map

```bash
rtabmap-databaseViewer src/slam/saved_maps/rtabmap_camera_only/maze.db   # Edit → View 3D map
rtabmap-export --cloud --voxel 0.02 --output_dir /tmp \
  src/slam/saved_maps/rtabmap_camera_only/maze.db                         # .ply for CloudCompare
```
