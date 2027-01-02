#!/bin/bash
# run_camera_only_localization_pipeline.sh
# CAMERA-ONLY RTAB-Map localization + autonomous navigation with Nav2.
# No LiDAR is used anywhere (the LiDAR sensors still exist in Gazebo but
# nothing reads them). Camera + LiDAR version: run_visual_localization_pipeline.sh
#
# Launches Gazebo + robot, an EKF (wheel speed + IMU gyro -> /odom), RTAB-Map in
# LOCALIZATION mode (loads a saved .db map), Nav2 WITHOUT AMCL / map_server, and RViz2.
#
#   RTAB-Map publishes:  map -> odom  (TF)   and   /rtabmap/map  (2D grid from the .db)
#   EKF publishes:       odom -> base_footprint (TF) and /odom
#
#   Localization : camera only (visual registration, Reg/Strategy 0, no scan input)
#   Obstacles    : depth-camera point cloud /camera/obstacle_cloud (both costmaps)
#   Odometry     : wheels + IMU gyro (EKF)
#   Map          : the full-fusion .db (stores camera images + features)
#
# Limitation: the camera only sees the front of the robot, so obstacles beside
# or behind it are not detected (the LiDAR saw 360 degrees).
#
# Usage:
#   ./run_camera_only_localization_pipeline.sh
#   Options (combine freely):
#     --db <path/to/map.db>  use another RTAB-Map database (default: saved_maps/rtabmap_camera_only/maze.db)
#     --unknown-start        don't assume the spawn pose; re-localize from the camera
#     --eval                 also log localization error vs Gazebo ground truth (CSV)
#     --viz                  open the camera view + RTAB-Map's viewer (rtabmap_viz),
#                            which shows the live image, detected features and the
#                            map image each localization match was made against
#
# No "2D Pose Estimate" click is needed (unlike the AMCL pipeline).
# In RViz, set the Map display topic to /rtabmap/map if the map is not shown.

set -e

########################################
#### Locate root & setup enviroment ####
########################################

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

REPO_ROOT="$SCRIPT_DIR"
while [ ! -f "$REPO_ROOT/.env" ]; do
    if [ "$REPO_ROOT" = "/" ]; then
        echo "Error: could not find .env file in any parent directory of $SCRIPT_DIR" >&2
        exit 1
    fi
    REPO_ROOT="$(dirname "$REPO_ROOT")"
done

set -a
source "$REPO_ROOT/.env"
set +a

source "$DIGITALTWIN_WS/install/setup.bash"

PIDS=()

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

###############
#### Flags ####
###############

START_AT_ORIGIN=true
RUN_EVAL=false
RUN_VIZ=false
DB_ARG=""
while [ $# -gt 0 ]; do
    case "$1" in
        --unknown-start) START_AT_ORIGIN=false ;;
        --eval)          RUN_EVAL=true ;;
        --viz)           RUN_VIZ=true ;;
        --db)            DB_ARG="$2"; shift ;;
        *) echo -e "${RED}Unknown option: $1${NC}"; exit 1 ;;
    esac
    shift
done

MODE="camera_only"

################################
#### Script specific Config ####
################################

DB_PATH="${DB_ARG:-$DIGITALTWIN_WS/src/slam/saved_maps/rtabmap_camera_only/maze.db}"
NAV2_PARAMS_SRC="$(ros2 pkg prefix M3Pro_navigation)/share/M3Pro_navigation/param/yahboom_M3Pro.yaml"
# Nav2 params are written to a temporary copy, so the shared yahboom_M3Pro.yaml
# (used by the AMCL pipeline) is never modified.
NAV2_PARAMS="/tmp/nav2_params_${MODE}_$(date +%s).yaml"
EKF_PARAMS="$DIGITALTWIN_WS/src/M3Pro_navigation/param/ekf_sim.yaml"
OBSTACLE_CLOUD="/camera/obstacle_cloud"
RTAB_LOG="/tmp/rtabmap_localization_${MODE}_$(date +%s).log"
NAV2_LOG="/tmp/nav2_visual_${MODE}_$(date +%s).log"
EVAL_CSV="/tmp/loc_error_rtabmap_${MODE}_$(date +%Y%m%d_%H%M%S).csv"

#############################
#### Pre-flight checks   ####
#############################

if ! ros2 pkg prefix rtabmap_launch >/dev/null 2>&1; then
    echo -e "${RED}ERROR: rtabmap_launch not found.${NC}"
    echo -e "${YELLOW}Install it with: sudo apt install ros-\$ROS_DISTRO-rtabmap-ros${NC}"
    exit 1
fi

if ! ros2 pkg prefix robot_localization >/dev/null 2>&1; then
    echo -e "${RED}ERROR: robot_localization not found.${NC}"
    echo -e "${YELLOW}Install it with: sudo apt install ros-\$ROS_DISTRO-robot-localization${NC}"
    exit 1
fi

if [ ! -f "$DB_PATH" ]; then
    echo -e "${RED}ERROR: no RTAB-Map database at $DB_PATH${NC}"
    echo -e "${YELLOW}Build one first: ./pipelines/mapping_rtabmap_camera_only.sh --explore${NC}"
    exit 1
fi

if [ ! -f "$EKF_PARAMS" ]; then
    echo -e "${RED}ERROR: EKF config not found at $EKF_PARAMS${NC}"
    exit 1
fi

if [ ! -f "$NAV2_PARAMS_SRC" ]; then
    echo -e "${RED}ERROR: Nav2 params not found at $NAV2_PARAMS_SRC${NC}"
    echo -e "${YELLOW}Build the workspace first: colcon build --packages-select M3Pro_navigation${NC}"
    exit 1
fi

##########################################
#### Temporary Nav2 params for this run ##
##########################################
# - global costmap static layer reads /rtabmap/map (RTAB-Map's topic)
# - both costmaps' obstacle layers read the depth-camera cloud instead of /scan.
#   Points below 8 cm (the floor) and above 0.6 m are ignored.

python3 - "$NAV2_PARAMS_SRC" "$NAV2_PARAMS" "$OBSTACLE_CLOUD" <<'PYEOF'
import sys, yaml
src, dst, cloud_topic = sys.argv[1], sys.argv[2], sys.argv[3]
with open(src) as f:
    p = yaml.safe_load(f)

g = p["global_costmap"]["global_costmap"]["ros__parameters"]
g["static_layer"]["map_topic"] = "/rtabmap/map"

camera_source = {
    "topic": cloud_topic,
    "data_type": "PointCloud2",
    "marking": True,
    "clearing": True,
    "min_obstacle_height": 0.08,
    "max_obstacle_height": 0.6,
    "obstacle_min_range": 0.0,
    "obstacle_max_range": 3.0,
    "raytrace_min_range": 0.0,
    "raytrace_max_range": 3.5,
}
for costmap in ("local_costmap", "global_costmap"):
    layer = p[costmap][costmap]["ros__parameters"]["obstacle_layer"]
    layer.pop("scan", None)
    layer["observation_sources"] = "camera"
    layer["camera"] = dict(camera_source)

with open(dst, "w") as f:
    yaml.safe_dump(p, f, default_flow_style=False, sort_keys=False)
PYEOF

if ! grep -q "map_topic: /rtabmap/map" "$NAV2_PARAMS"; then
    echo -e "${RED}ERROR: could not write temporary Nav2 params to $NAV2_PARAMS${NC}"
    exit 1
fi

echo -e "${GREEN}Mode:          $MODE${NC}"
echo -e "${GREEN}Map database:  $DB_PATH${NC}"
echo -e "${GREEN}Nav2 params:   $NAV2_PARAMS${NC}"

#############################
#### Pre-flight cleanup  ####
#############################

echo -e "${YELLOW}Cleaning up any leftover processes from a previous run...${NC}"
pkill -9 -f "gz sim" 2>/dev/null || true
pkill -9 -f "laserscan_multi_merger" 2>/dev/null || true
pkill -9 -f "component_container_isolated" 2>/dev/null || true
pkill -9 -f "rtabmap_(slam|odom|util|viz|launch)" 2>/dev/null || true
pkill -9 -f "point_cloud_xyz" 2>/dev/null || true
pkill -9 -f "ekf_node" 2>/dev/null || true
pkill -9 -f "rviz2" 2>/dev/null || true
pkill -9 -f "rqt_image_view" 2>/dev/null || true
pkill -9 -f "ros_gz" 2>/dev/null || true
pkill -9 -f "robot_state_publisher" 2>/dev/null || true
pkill -9 -f "slam_toolbox" 2>/dev/null || true
pkill -9 -f "amcl" 2>/dev/null || true
sleep 1

#################
#### Cleanup ####
#################

CLEANED_UP=false
cleanup() {
    $CLEANED_UP && return
    CLEANED_UP=true
    echo ""
    echo -e "${YELLOW}Shutting down all nodes...${NC}"
    # SIGINT first so the error logger can print its summary and
    # RTAB-Map closes the (read-only) database cleanly.
    for pid in "${PIDS[@]}"; do
        kill -INT "-$pid" 2>/dev/null || true
    done
    sleep 3
    for pid in "${PIDS[@]}"; do
        kill -TERM "-$pid" 2>/dev/null || true
    done
    sleep 1
    pkill -9 -f "gz sim" 2>/dev/null || true
    pkill -9 -f "laserscan_multi_merger" 2>/dev/null || true
    pkill -9 -f "component_container_isolated" 2>/dev/null || true
    pkill -9 -f "rtabmap_(slam|odom|util|viz|launch)" 2>/dev/null || true
    pkill -9 -f "point_cloud_xyz" 2>/dev/null || true
    pkill -9 -f "ekf_node" 2>/dev/null || true
    pkill -9 -f "rviz2" 2>/dev/null || true
    pkill -9 -f "rqt_image_view" 2>/dev/null || true
    pkill -9 -f "ros_gz" 2>/dev/null || true
    pkill -9 -f "robot_state_publisher" 2>/dev/null || true

    wait 2>/dev/null || true
    $RUN_EVAL && echo -e "${GREEN}Localization error log: $EVAL_CSV${NC}"
    echo -e "${GREEN}Done.${NC}"
}
trap cleanup SIGINT SIGTERM SIGHUP EXIT

##############################
#### Starting ROS2 Nodes  ####
##############################

echo -e "${GREEN}=== Starting RTAB-Map Localization + Navigation ($MODE) ===${NC}"
echo ""

echo -e "${GREEN}[1/6] Starting Gazebo + robot + maze (Gazebo odom TF disabled)...${NC}"
setsid ros2 launch yahboom_M3Pro_description gazebo_display.launch.py bridge_tf:=false &
PIDS+=($!)
sleep 15  # sim runs slower than real time; let the robot spawn first

echo -e "${GREEN}[2/6] Starting EKF (wheel odometry + IMU gyro -> /odom)...${NC}"
setsid ros2 run robot_localization ekf_node --ros-args \
    -r __node:=ekf_filter_node \
    --params-file "$EKF_PARAMS" \
    -r odometry/filtered:=/odom &
PIDS+=($!)
sleep 3

# Depth image -> point cloud for Nav2 obstacle avoidance.
# Colour and depth come from the same Gazebo RGB-D sensor (same resolution
# and intrinsics), so the colour camera_info is valid for the depth image.
# decimation 4 + 5 cm voxels keep the cloud small enough for the costmaps.
echo -e "${GREEN}[3/6] Starting depth-camera obstacle cloud -> $OBSTACLE_CLOUD ...${NC}"
setsid ros2 run rtabmap_util point_cloud_xyz --ros-args \
    -p use_sim_time:=true \
    -p approx_sync:=true \
    -p decimation:=4 \
    -p voxel_size:=0.05 \
    -p min_depth:=0.1 \
    -p max_depth:=3.5 \
    -r depth/image:=/camera/depth/image_raw \
    -r depth/camera_info:=/camera/color/camera_info \
    -r cloud:=$OBSTACLE_CLOUD &
PIDS+=($!)
sleep 2

# Camera only: visual registration, no scan input.
RTAB_SCAN_ARGS="subscribe_scan:=false"
RTAB_REG_ARGS="--Reg/Strategy 0"

# localization:=true  -> Mem/IncrementalMemory=false (map is read-only)
#                        Mem/InitWMWithAllNodes=true (whole map searchable for place recognition)
# RGBD/StartAtOrigin  -> true: robot is at the map origin at start (Gazebo spawn pose)
#                        false: start from last saved pose, camera must re-localize
# Rtabmap/DetectionRate 2 -> try to match the camera image against the map twice per second
# Vis/FeatureType 8   -> ORB, the same features the map was built with
echo -e "${GREEN}[4/6] Starting RTAB-Map (localization, $MODE, start_at_origin=$START_AT_ORIGIN)...${NC}"
setsid bash -c "ros2 launch rtabmap_launch rtabmap.launch.py \
    use_sim_time:=true \
    frame_id:=base_link \
    odom_frame_id:=odom \
    visual_odometry:=false \
    icp_odometry:=false \
    rgb_topic:=/camera/color/image_raw \
    depth_topic:=/camera/depth/image_raw \
    camera_info_topic:=/camera/color/camera_info \
    approx_sync:=true \
    approx_sync_max_interval:=0.05 \
    $RTAB_SCAN_ARGS \
    localization:=true \
    database_path:='$DB_PATH' \
    rtabmap_viz:=$RUN_VIZ \
    rviz:=false \
    rtabmap_args:='$RTAB_REG_ARGS \
        --Reg/Force3DoF true \
        --Grid/Sensor 0 \
        --Vis/FeatureType 8 \
        --Vis/MinInliers 15 \
        --RGBD/StartAtOrigin $START_AT_ORIGIN \
        --Rtabmap/DetectionRate 2.0' 2>&1 | tee -i '$RTAB_LOG'" &
PIDS+=($!)
sleep 15  # let RTAB-Map load the (large) database and publish /rtabmap/map

# mapping_bringup_launch.py = Nav2 navigation servers only (no amcl, no map_server).
echo -e "${GREEN}[5/6] Starting Nav2 (planner + controller, no AMCL)...${NC}"
setsid bash -c "ros2 launch M3Pro_navigation mapping_bringup_launch.py \
    use_sim_time:=true \
    params_file:='$NAV2_PARAMS' 2>&1 | tee -i '$NAV2_LOG'" &
PIDS+=($!)
sleep 8

echo -e "${GREEN}[6/6] Starting RViz2...${NC}"
setsid ros2 launch nav2_bringup rviz_launch.py use_sim_time:=true &
PIDS+=($!)

if $RUN_VIZ; then
    echo -e "${GREEN}[viz] Opening camera view (/camera/color/image_raw)...${NC}"
    setsid ros2 run rqt_image_view rqt_image_view /camera/color/image_raw &
    PIDS+=($!)
fi

if $RUN_EVAL; then
    echo -e "${GREEN}[eval] Starting localization error logger -> $EVAL_CSV${NC}"
    setsid python3 "$DIGITALTWIN_WS/tools/localization_error_logger.py" \
        --ros-args -p use_sim_time:=true -p csv_path:="$EVAL_CSV" -p label:="rtabmap_$MODE" &
    PIDS+=($!)
fi

echo ""
echo -e "${GREEN}Ready ($MODE). Send goals with \"Nav2 Goal\" in RViz2 (no 2D Pose Estimate needed).${NC}"
echo -e "${YELLOW}RViz: set the Map display topic to /rtabmap/map if the map is not shown.${NC}"
echo -e "${YELLOW}Camera only: add a PointCloud2 display on $OBSTACLE_CLOUD to see what Nav2 sees.${NC}"
$START_AT_ORIGIN || echo -e "${YELLOW}--unknown-start: turn the robot towards a landmark until it re-localizes.${NC}"
echo -e "Logs: $RTAB_LOG | $NAV2_LOG"
echo -e "${GREEN}Press Ctrl+C in this terminal to stop everything.${NC}"
wait
