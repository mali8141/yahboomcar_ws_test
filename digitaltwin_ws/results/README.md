# Evaluation results

Raw data and outputs behind the evaluation in the thesis (Chapters 5 and 7).
All values are measured in the digital twin against Gazebo ground truth.

```
results/
├── odometry/     Wheel odometry vs. EKF vs. ground truth   (thesis Sec. 5.2.2, Fig. 5.1, Tab. 5.2)
├── maps/         Saved maps vs. reference grid             (thesis Sec. 7.2, Fig. 7.2, Tab. 7.1)
└── navigation/   Localization and navigation on the route  (thesis Sec. 7.3-7.4, Figs. 7.3-7.4, Tabs. 7.2-7.3)
    ├── raw/      CSV logs, one localization + one navigation file per configuration
    └── report/   Tables and plots generated from raw/
```

## odometry/

| File | Content |
|---|---|
| `odom_comparison.png` | Path and heading error of wheel odometry and EKF against ground truth |
| `summary.csv` | Position and heading errors of both sources |

Produced from a teleoperated drive (122 s, 6.1 m, about 700° of turning), recorded with
`ros2 bag record /odom_raw /odom /ground_truth/M3Pro/odom`, and analysed with
`python3 tools/odom_comparison.py <bag>`. The bag itself is not in the repository (size).

## maps/

| File | Content |
|---|---|
| `metrics.json` | Accuracy, coverage, occupied precision/recall and ADNN for each map, raw and after ICP alignment, plus the alignment offset |
| `gt.png` | Reference grid rasterized from `maze_visualFeatures.world` |
| `overlay_<map>.png` | Each map over the reference after alignment (`overlay_raw_*`: before alignment) |

Reproduce:
```bash
python3 tools/eval_maps.py src/yahboom_M3Pro_description/worlds/maze_visualFeatures.world <out_dir> \
  slamtoolbox=src/slam/saved_maps/slamtoolbox_lidar/map_maze.yaml \
  rtab_cam_lidar=src/slam/saved_maps/rtabmap_camera_lidar/maze.yaml \
  rtab_cam_only=src/slam/saved_maps/rtabmap_camera_only/maze.yaml
```

## navigation/

Each configuration drove the same 45 m route (`tools/run_waypoints.py`: start → (4.2, 5.0) →
(5.0, −3.2) → (−5.0, −5.0) → (−4.2, 4.6) → start), with the localization error logged by
`tools/localization_error_logger.py` (started by the navigation scripts with `--eval`).

| File | Content |
|---|---|
| `raw/loc_error_<config>_<time>.csv` | Estimated and true pose every 0.2 s, position and heading error, distance travelled |
| `raw/nav_<config>_<time>.csv` | Per leg: result, time, recoveries, path length, final distance to the goal |
| `report/summary.txt` | All numbers as text |
| `report/loc_table.tex`, `report/nav_table.tex` | Table rows for the thesis |
| `report/map_corrected_error.csv` | Localization error after removing the rigid offset of each map (from `maps/metrics.json`) |
| `report/loc_error.png`, `report/trajectories.png` | Error over distance; estimated vs. true path |

Reproduce the report:
```bash
python3 tools/loc_error_report.py --loc results/navigation/raw/loc_error_*.csv \
  --nav results/navigation/raw/nav_*.csv \
  --map src/slam/saved_maps/slamtoolbox_lidar/map_maze.yaml --out results/navigation/report
```

Run again (one configuration, two terminals):
```bash
./pipelines/navigation_amcl_lidar.sh --eval
python3 tools/run_waypoints.py --ros-args -p use_sim_time:=true -p label:=amcl -p set_initial_pose:=true
```
For RTAB-Map use `navigation_rtabmap_camera_lidar.sh` / `navigation_rtabmap_camera_only.sh` with
`label:=rtabmap_camera_lidar` / `rtabmap_camera_only` and without `set_initial_pose`.
Logs are written to `/tmp/`; copy them to `results/navigation/raw/` afterwards.
