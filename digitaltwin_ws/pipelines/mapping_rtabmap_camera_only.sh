#!/bin/bash
# mapping_rtabmap_camera_only.sh
# Sim counterpart of realworld_ws/custom_scripts/mapper_rtab_visual_only.sh
#
# RTAB-Map mapping WITHOUT LiDAR: the RGB-D camera is the only exteroceptive
# sensor. The 2D grid is projected from the depth image (Grid/Sensor 1).
#
# Two odometry modes (--odom):
#   ekf (default)  wheel speed + IMU gyro -> EKF (src/M3Pro_navigation/param/ekf_sim.yaml)
#                  -> /odom and TF odom -> base_footprint.
#                  Same sensors as navigation_rtabmap_camera_only.sh
#                  (camera + wheels/IMU, no LiDAR), so map and navigation match.
#   visual         RTAB-Map's rgbd_odometry: motion estimated from the camera
#                  alone (no wheels, no IMU). Strictest setup, but it loses
#                  track along the maze's plain walls and the map breaks up.
#
# In both modes Gazebo's own odom TF (DiffDrive plugin) is turned off with
# bridge_tf:=false, so exactly one node publishes odom -> base_footprint.
#
# Usage:
#   ./pipelines/mapping_rtabmap_camera_only.sh                 # EKF odometry, you drive
#   ./pipelines/mapping_rtabmap_camera_only.sh --explore       # EKF odometry, robot explores by itself
#   ./pipelines/mapping_rtabmap_camera_only.sh --odom visual   # visual odometry, you drive
#   ./pipelines/mapping_rtabmap_camera_only.sh --no-loop-closure   # diagnostic, see below
#
# Loop closures (camera only):
#   Without LiDAR, a loop closure is accepted on visual feature matches alone.
#   The maze's repeating checkerboard floor makes different places look alike,
#   and a single wrong closure bends the whole map. Loop closures are therefore
#   strict here: >= 25 consistent feature matches (Vis/MinInliers), rejected if
#   the corrected map would disagree too much with the odometry
#   (RGBD/OptimizeMaxError 1.0), and no proximity links by distance alone.
#   --no-loop-closure turns loop-closure detection off completely (map = EKF
#   odometry + camera). Use it to check whether wrong closures break the map.
#
# --explore (autonomous exploration, EKF mode only):
#   Also starts Nav2 (obstacles from the depth camera, no LiDAR) and
#   frontier_explorer.py. The robot repeatedly drives to the nearest border
#   between mapped and unexplored space until none is left, then STOPS and
#   prints "EXPLORATION COMPLETE". Nothing is saved automatically: check the map
#   and save it yourself (command printed below), then press Ctrl+C.
#   Exploration ends after 3 checks in a row with no reachable frontier, and
#   never targets anything farther than 12 m from the start point.
#
# Output (separate folder per odometry mode, so maps never overwrite each other):
#   ekf:    src/slam/saved_maps/rtabmap_camera_only/maze.db
#   visual: src/slam/saved_maps/rtabmap_camera_only_visual_odom/maze.db
#   The .db is written by RTAB-Map while mapping; an existing .db is renamed to
#   .db.bak_<date_time> at start.
#   The 2D grid (.pgm/.yaml) is NOT saved automatically - save it yourself,
#   while mapping is still running, once the map looks good (command printed below).
#
# Navigate on the result:
#   ./pipelines/navigation_rtabmap_camera_only.sh --db <path printed at start>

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
RTABMAP_PID=""

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

###############
#### Flags ####
###############

ODOM_MODE="ekf"
EXPLORE=false
LOOP_CLOSURE=true
while [ $# -gt 0 ]; do
    case "$1" in
        --odom)    ODOM_MODE="$2"; shift ;;
        --explore) EXPLORE=true ;;
        --no-loop-closure) LOOP_CLOSURE=false ;;
        *) echo -e "${RED}Unknown option: $1${NC}"; exit 1 ;;
    esac
    shift
done
if [ "$ODOM_MODE" != "ekf" ] && [ "$ODOM_MODE" != "visual" ]; then
    echo -e "${RED}--odom must be 'ekf' or 'visual' (got '$ODOM_MODE')${NC}"
    exit 1
fi
if $EXPLORE && [ "$ODOM_MODE" != "ekf" ]; then
    # Nav2 needs steady odometry on /odom; visual odometry loses track in the maze.
    echo -e "${RED}--explore needs EKF odometry (leave out --odom visual)${NC}"
    exit 1
fi

################################
#### Script specific Config ####
################################

if [ "$ODOM_MODE" = "ekf" ]; then
    MAP_NAME="maze"
    MAP_DIR="$DIGITALTWIN_WS/src/slam/saved_maps/rtabmap_camera_only"
else
    MAP_NAME="maze"
    MAP_DIR="$DIGITALTWIN_WS/src/slam/saved_maps/rtabmap_camera_only_visual_odom"
fi
DB_PATH="$MAP_DIR/$MAP_NAME.db"
GRID_PREFIX="$MAP_DIR/$MAP_NAME"
EKF_PARAMS="$DIGITALTWIN_WS/src/M3Pro_navigation/param/ekf_sim.yaml"
EXPLORER="$DIGITALTWIN_WS/frontier_explorer.py"
OBSTACLE_CLOUD="/camera/obstacle_cloud"
STAMP="$(date +%s)"
NAV2_PARAMS="/tmp/nav2_params_explore_$STAMP.yaml"
NAV2_LOG="/tmp/nav2_explore_$STAMP.log"
EXPLORE_LOG="/tmp/frontier_explorer_$STAMP.log"
RTAB_LOG="/tmp/rtab_camera_only_${ODOM_MODE}_$STAMP.log"

#############################
#### Pre-flight checks   ####
#############################

if ! ros2 pkg prefix rtabmap_launch >/dev/null 2>&1; then
    echo -e "${RED}ERROR: rtabmap_launch not found.${NC}"
    echo -e "${YELLOW}Install it with: sudo apt install ros-\$ROS_DISTRO-rtabmap-ros${NC}"
    exit 1
fi

if [ "$ODOM_MODE" = "ekf" ]; then
    if ! ros2 pkg prefix robot_localization >/dev/null 2>&1; then
        echo -e "${RED}ERROR: robot_localization not found.${NC}"
        echo -e "${YELLOW}Install it with: sudo apt install ros-\$ROS_DISTRO-robot-localization${NC}"
        exit 1
    fi
    if [ ! -f "$EKF_PARAMS" ]; then
        echo -e "${RED}ERROR: EKF config not found at $EKF_PARAMS${NC}"
        exit 1
    fi
fi

if $EXPLORE; then
    NAV2_PARAMS_SRC="$(ros2 pkg prefix M3Pro_navigation)/share/M3Pro_navigation/param/yahboom_M3Pro.yaml"
    if [ ! -f "$NAV2_PARAMS_SRC" ]; then
        echo -e "${RED}ERROR: Nav2 params not found at $NAV2_PARAMS_SRC${NC}"
        echo -e "${YELLOW}Build the workspace first: colcon build --packages-select M3Pro_navigation${NC}"
        exit 1
    fi
    if [ ! -f "$EXPLORER" ]; then
        echo -e "${RED}ERROR: explorer not found at $EXPLORER${NC}"
        exit 1
    fi
    # Temporary Nav2 params (the shared yahboom_M3Pro.yaml is not modified):
    #  - global costmap map from RTAB-Map's /rtabmap/map
    #  - obstacles from the depth-camera cloud instead of the LiDAR /scan
    #    (floor below 8 cm and anything above 0.6 m ignored)
    python3 - "$NAV2_PARAMS_SRC" "$NAV2_PARAMS" "$OBSTACLE_CLOUD" <<'PYEOF'
import sys, yaml
src, dst, cloud_topic = sys.argv[1], sys.argv[2], sys.argv[3]
with open(src) as f:
    p = yaml.safe_load(f)
p["global_costmap"]["global_costmap"]["ros__parameters"]["static_layer"]["map_topic"] = "/rtabmap/map"
camera_source = {
    "topic": cloud_topic, "data_type": "PointCloud2", "marking": True, "clearing": True,
    "min_obstacle_height": 0.08, "max_obstacle_height": 0.6,
    "obstacle_min_range": 0.0, "obstacle_max_range": 3.0,
    "raytrace_min_range": 0.0, "raytrace_max_range": 3.5,
}
for costmap in ("local_costmap", "global_costmap"):
    layer = p[costmap][costmap]["ros__parameters"]["obstacle_layer"]
    layer.pop("scan", None)
    layer["observation_sources"] = "camera"
    layer["camera"] = dict(camera_source)
with open(dst, "w") as f:
    yaml.safe_dump(p, f, default_flow_style=False, sort_keys=False)
PYEOF
fi

mkdir -p "$MAP_DIR"

if [ -f "$DB_PATH" ]; then
    BACKUP="$DB_PATH.bak_$(date +%Y%m%d_%H%M%S)"
    echo -e "${YELLOW}Existing database found - backing it up to $(basename "$BACKUP")${NC}"
    mv "$DB_PATH" "$BACKUP"
fi

echo -e "${GREEN}Odometry:      $ODOM_MODE${NC}"
echo -e "${GREEN}Exploration:   $($EXPLORE && echo 'autonomous (--explore)' || echo 'manual (teleop)')${NC}"
echo -e "${GREEN}Loop closure:  $($LOOP_CLOSURE && echo 'on (strict)' || echo 'OFF (--no-loop-closure)')${NC}"
echo -e "${GREEN}Map database:  $DB_PATH${NC}"

#############################
#### Pre-flight cleanup  ####
#############################

# Patterns must not match this script's own name (pkill -f checks the whole
# command line), hence "rtabmap_(...)" instead of plain "rtabmap".
echo -e "${YELLOW}Cleaning up any leftover processes from a previous run...${NC}"
pkill -9 -f "gz sim" 2>/dev/null || true
pkill -9 -f "laserscan_multi_merger" 2>/dev/null || true
pkill -9 -f "rtabmap_(slam|odom|util|viz|launch)" 2>/dev/null || true
pkill -9 -f "rgbd_odometry" 2>/dev/null || true
pkill -9 -f "ekf_node" 2>/dev/null || true
pkill -9 -f "component_container_isolated" 2>/dev/null || true
pkill -9 -f "frontier_explorer" 2>/dev/null || true
pkill -9 -f "rviz2" 2>/dev/null || true
pkill -9 -f "ros_gz" 2>/dev/null || true
pkill -9 -f "robot_state_publisher" 2>/dev/null || true
pkill -9 -f "slam_toolbox" 2>/dev/null || true
sleep 1

#################
#### Cleanup ####
#################

CLEANED_UP=false
cleanup() {
    $CLEANED_UP && return
    CLEANED_UP=true
    echo ""

    # Stop RTAB-Map gracefully so the database is written completely
    if [ -n "$RTABMAP_PID" ]; then
        echo -e "${YELLOW}Stopping RTAB-Map and writing database (can take ~10 s)...${NC}"
        kill -INT "-$RTABMAP_PID" 2>/dev/null || true
        for _ in $(seq 1 30); do
            pgrep -f "rtabmap_slam/rtabmap" >/dev/null || break
            sleep 1
        done
    fi

    # Everything else
    echo -e "${YELLOW}Shutting down remaining nodes...${NC}"
    for pid in "${PIDS[@]}"; do
        kill -TERM "-$pid" 2>/dev/null || true
    done
    sleep 1
    pkill -9 -f "gz sim" 2>/dev/null || true
    pkill -9 -f "rviz2" 2>/dev/null || true
    pkill -9 -f "ros_gz" 2>/dev/null || true
    pkill -9 -f "robot_state_publisher" 2>/dev/null || true
    pkill -9 -f "rgbd_odometry" 2>/dev/null || true
    pkill -9 -f "ekf_node" 2>/dev/null || true
    pkill -9 -f "component_container_isolated" 2>/dev/null || true
    pkill -9 -f "frontier_explorer" 2>/dev/null || true
    pkill -9 -f "rtabmap_(slam|odom|util|viz|launch)" 2>/dev/null || true

    wait 2>/dev/null || true

    if [ -f "$DB_PATH" ]; then
        echo -e "${GREEN}Database saved: $DB_PATH ($(du -h "$DB_PATH" | cut -f1))${NC}"
    else
        echo -e "${RED}No database written - check $RTAB_LOG${NC}"
    fi
    echo -e "${GREEN}Done.${NC}"
}
trap cleanup SIGINT SIGTERM SIGHUP EXIT

##############################
#### Starting ROS2 Nodes  ####
##############################

echo -e "${GREEN}=== Starting RTAB-Map Camera-Only Mapping (odometry: $ODOM_MODE) ===${NC}"
echo ""

# bridge_tf:=false -> Gazebo's odom->base_footprint is NOT bridged; the EKF
# (or rgbd_odometry) becomes the only odometry source.
echo -e "${GREEN}[1/3] Starting Gazebo + robot + maze (Gazebo odom TF disabled)...${NC}"
setsid ros2 launch yahboom_M3Pro_description gazebo_display.launch.py bridge_tf:=false &
PIDS+=($!)
sleep 15  # sim runs slower than real time; let the robot spawn first

if [ "$ODOM_MODE" = "ekf" ]; then
    echo -e "${GREEN}[2/3] Starting EKF (wheel odometry + IMU gyro -> /odom)...${NC}"
    setsid ros2 run robot_localization ekf_node --ros-args \
        -r __node:=ekf_filter_node \
        --params-file "$EKF_PARAMS" \
        -r odometry/filtered:=/odom &
    PIDS+=($!)
    sleep 3

    # RTAB-Map takes the robot's motion from the EKF's TF (odom -> base_footprint)
    RTAB_ODOM_ARGS="visual_odometry:=false"
    RTAB_ODOM_PARAMS=""
else
    echo -e "${GREEN}[2/3] Visual odometry: started by RTAB-Map (rgbd_odometry)${NC}"
    # rgbd_odometry publishes odom -> base_footprint itself
    RTAB_ODOM_ARGS="visual_odometry:=true"
    RTAB_ODOM_PARAMS="odom_args:='--Odom/Strategy 0 \
        --Odom/ResetCountdown 1 \
        --Vis/FeatureType 8 \
        --Vis/MaxFeatures 1000 \
        --Vis/MinInliers 10 \
        --OdomF2M/MaxSize 1500 \
        --OdomF2M/BundleAdjustment 0 \
        --Reg/Force3DoF true'"
fi

# Loop-closure strictness (see header). Kp/MaxFeatures -1 disables detection.
if $LOOP_CLOSURE; then
    LOOP_ARGS="--Vis/MinInliers 25 --RGBD/OptimizeMaxError 1.0 --RGBD/ProximityBySpace false"
else
    LOOP_ARGS="--Kp/MaxFeatures -1 --RGBD/ProximityBySpace false"
fi

# Key choices:
#   frame_id:=base_footprint -> odometry child frame, the same link Gazebo's
#                               DiffDrive uses, so the URDF tree
#                               (base_footprint->base_link->Camera) stays intact
#   subscribe_scan:=false    -> LiDAR not used
#   Reg/Strategy 0           -> loop closures from the camera only
#   Grid/Sensor 1            -> 2D grid projected from the depth camera
#   Grid/RangeMax 4.0        -> ignore far, noisy depth for the grid
#   Reg/Force3DoF true       -> planar robot: x, y, yaw only
#   approx_sync_max_interval -> Gazebo stamps RGB and depth identically,
#                               so a tight tolerance is enough
echo -e "${GREEN}[3/3] Starting RTAB-Map (camera only, odometry: $ODOM_MODE)...${NC}"
setsid bash -c "ros2 launch rtabmap_launch rtabmap.launch.py \
    use_sim_time:=true \
    frame_id:=base_footprint \
    odom_frame_id:=odom \
    $RTAB_ODOM_ARGS \
    icp_odometry:=false \
    subscribe_scan:=false \
    subscribe_scan_cloud:=false \
    rgb_topic:=/camera/color/image_raw \
    depth_topic:=/camera/depth/image_raw \
    camera_info_topic:=/camera/color/camera_info \
    approx_sync:=true \
    approx_sync_max_interval:=0.05 \
    database_path:='$DB_PATH' \
    rtabmap_viz:=false \
    rviz:=true \
    $RTAB_ODOM_PARAMS \
    rtabmap_args:='--delete_db_on_start \
        --Reg/Strategy 0 \
        --Reg/Force3DoF true \
        --Vis/FeatureType 8 \
        --Vis/MaxFeatures 1000 \
        $LOOP_ARGS \
        --Grid/Sensor 1 \
        --Grid/RangeMax 4.0 \
        --Grid/RayTracing true \
        --Grid/3D false \
        --RGBD/LinearUpdate 0.1 \
        --RGBD/AngularUpdate 0.1 \
        --Mem/STMSize 30 \
        --Rtabmap/DetectionRate 1.0' 2>&1 | tee -i '$RTAB_LOG'" &
RTABMAP_PID=$!

if $EXPLORE; then
    sleep 15  # let RTAB-Map publish the first map before Nav2 and the explorer need it

    # Depth image -> point cloud for Nav2 obstacle avoidance (no LiDAR).
    # Colour and depth come from the same Gazebo sensor, so the colour
    # camera_info is valid for the depth image.
    echo -e "${GREEN}[explore 1/3] Starting depth-camera obstacle cloud -> $OBSTACLE_CLOUD ...${NC}"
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

    # Nav2 navigation servers only (no AMCL, no map_server): RTAB-Map provides
    # the map and map -> odom, the EKF provides /odom.
    echo -e "${GREEN}[explore 2/3] Starting Nav2 (planner + controller, camera obstacles)...${NC}"
    setsid bash -c "ros2 launch M3Pro_navigation mapping_bringup_launch.py \
        use_sim_time:=true \
        params_file:='$NAV2_PARAMS' 2>&1 | tee -i '$NAV2_LOG'" &
    PIDS+=($!)
    sleep 10

    echo -e "${GREEN}[explore 3/3] Starting frontier explorer...${NC}"
    setsid bash -c "python3 '$EXPLORER' --ros-args -p use_sim_time:=true 2>&1 | tee -i '$EXPLORE_LOG'" &
    PIDS+=($!)

    echo ""
    echo -e "${GREEN}Autonomous exploration running - do NOT drive with teleop now.${NC}"
    echo -e "${GREEN}Wait for \"EXPLORATION COMPLETE\" (the robot stops by itself).${NC}"
    echo -e "Explorer log: $EXPLORE_LOG | Nav2 log: $NAV2_LOG"
else
    echo ""
    echo -e "${GREEN}Camera-only mapping running (odometry: $ODOM_MODE). Drive the robot SLOWLY in another terminal:${NC}"
    echo -e "    ros2 run teleop_twist_keyboard teleop_twist_keyboard"
fi
echo ""
echo -e "${GREEN}When the map looks good, save the 2D grid in another terminal (BEFORE Ctrl+C):${NC}"
echo -e "    ros2 run nav2_map_server map_saver_cli -f $GRID_PREFIX -t /rtabmap/map --ros-args -p use_sim_time:=true"
echo -e "${GREEN}Then press Ctrl+C here once and wait for \"Database saved\".${NC}"
echo -e "${GREEN}Navigate on this map:${NC}"
echo -e "    ./pipelines/navigation_rtabmap_camera_only.sh --db $DB_PATH"
echo -e "RTAB-Map log: $RTAB_LOG"
wait
