#!/bin/bash
# run_visual_localization_pipeline.sh
# Camera-based localization + autonomous navigation (replaces AMCL).
#
# Launches Gazebo + robot, the dual-lidar scan merger, RTAB-Map in
# LOCALIZATION mode (loads the map built by run_visual_mapping_pipeline.sh),
# Nav2 WITHOUT AMCL / map_server, and RViz2.
#
#   RTAB-Map publishes:  map -> odom  (TF)   and   /map  (2D grid from the .db)
#   Nav2 consumes both exactly as it did with AMCL + map_server.
#
# Odometry: EKF (wheel speed + IMU gyro -> /odom, src/M3Pro_navigation/param/ekf_sim.yaml), the same
# odometry the map was built with in run_rtab_full_fusion_pipeline.sh.
#
# Usage:
#   ./run_visual_localization_pipeline.sh            # robot assumed at map origin (spawn pose)
#   ./run_visual_localization_pipeline.sh --db <path/to/map.db>
#        use another RTAB-Map database (default: the full-fusion map)
#   ./run_visual_localization_pipeline.sh --unknown-start
#        RTAB-Map does NOT assume the spawn pose; it starts from the last
#        saved pose and must re-localize from what the camera sees
#        (use this to demonstrate global localization).
#   ./run_visual_localization_pipeline.sh --eval
#        also start localization_error_logger.py (ground-truth error CSV)
#
# No "2D Pose Estimate" click is needed (unlike the AMCL pipeline).
# See scripts/08-visual-localization.md for the full guide.

set -e

########################################
#### Locate root & setup enviroment ####
########################################

## Locate repository root and load environment
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

REPO_ROOT="$SCRIPT_DIR"
while [ ! -f "$REPO_ROOT/.env" ]; do
    if [ "$REPO_ROOT" = "/" ]; then
        echo "Error: could not find .env file in any parent directory of $SCRIPT_DIR" >&2
        exit 1
    fi
    REPO_ROOT="$(dirname "$REPO_ROOT")"
done

ENV_FILE="$REPO_ROOT/.env"

# Read .env and export variables (handles VAR=value and VAR=${OTHER_VAR})
set -a  # Automatically export all variables
source "$ENV_FILE"
set +a

source "$DIGITALTWIN_WS/install/setup.bash"

PIDS=()

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

###############
#### Flags ####
###############

START_AT_ORIGIN=true
RUN_EVAL=false
DB_ARG=""
while [ $# -gt 0 ]; do
    case "$1" in
        --unknown-start) START_AT_ORIGIN=false ;;
        --eval)          RUN_EVAL=true ;;
        --db)            DB_ARG="$2"; shift ;;
    esac
    shift
done

################################
#### Script specific Config ####
################################

DB_PATH="${DB_ARG:-$DIGITALTWIN_WS/src/slam/saved_maps/rtabmap_camera_lidar/maze.db}"
NAV2_PARAMS_SRC="$(ros2 pkg prefix M3Pro_navigation)/share/M3Pro_navigation/param/yahboom_M3Pro.yaml"
# RTAB-Map publishes its grid on /rtabmap/map, not /map. A temporary copy of the
# Nav2 params points the global costmap's static layer there, so the shared
# yahboom_M3Pro.yaml (used by the AMCL pipeline) stays untouched.
NAV2_PARAMS="/tmp/nav2_params_rtabmap_$(date +%s).yaml"
EKF_PARAMS="$DIGITALTWIN_WS/src/M3Pro_navigation/param/ekf_sim.yaml"
RTAB_LOG="/tmp/rtabmap_localization_$(date +%s).log"
NAV2_LOG="/tmp/nav2_visual_$(date +%s).log"
EVAL_CSV="/tmp/loc_error_rtabmap_camera_lidar_$(date +%Y%m%d_%H%M%S).csv"

#############################
#### Pre-flight checks   ####
#############################

if ! ros2 pkg prefix rtabmap_launch >/dev/null 2>&1; then
    echo -e "${RED}ERROR: rtabmap_launch not found.${NC}"
    echo -e "${YELLOW}Install it with: sudo apt install ros-\$ROS_DISTRO-rtabmap-ros${NC}"
    exit 1
fi

if [ ! -f "$DB_PATH" ]; then
    echo -e "${RED}ERROR: no RTAB-Map database at $DB_PATH${NC}"
    echo -e "${YELLOW}Build one first: ./run_rtab_full_fusion_pipeline.sh${NC}"
    exit 1
fi

if [ ! -f "$NAV2_PARAMS_SRC" ]; then
    echo -e "${RED}ERROR: Nav2 params not found at $NAV2_PARAMS_SRC${NC}"
    echo -e "${YELLOW}Build the workspace first: colcon build --packages-select M3Pro_navigation${NC}"
    exit 1
fi

if ! ros2 pkg prefix robot_localization >/dev/null 2>&1; then
    echo -e "${RED}ERROR: robot_localization not found.${NC}"
    echo -e "${YELLOW}Install it with: sudo apt install ros-\$ROS_DISTRO-robot-localization${NC}"
    exit 1
fi

if [ ! -f "$EKF_PARAMS" ]; then
    echo -e "${RED}ERROR: EKF config not found at $EKF_PARAMS${NC}"
    exit 1
fi

# Temp Nav2 params: static layer reads /rtabmap/map
sed 's|^\( *\)plugin: "nav2_costmap_2d::StaticLayer"|&\n\1map_topic: /rtabmap/map|' \
    "$NAV2_PARAMS_SRC" > "$NAV2_PARAMS"
if ! grep -q "map_topic: /rtabmap/map" "$NAV2_PARAMS"; then
    echo -e "${RED}ERROR: could not set the static layer map_topic in $NAV2_PARAMS${NC}"
    exit 1
fi

echo -e "${GREEN}Using map database: $DB_PATH${NC}"

#############################
#### Pre-flight cleanup  ####
#############################

echo -e "${YELLOW}Cleaning up any leftover processes from a previous run...${NC}"
pkill -9 -f "gz sim" 2>/dev/null || true
pkill -9 -f "laserscan_multi_merger" 2>/dev/null || true
pkill -9 -f "component_container_isolated" 2>/dev/null || true
pkill -9 -f "rtabmap_(slam|odom|util|viz|launch)" 2>/dev/null || true
pkill -9 -f "rviz2" 2>/dev/null || true
pkill -9 -f "ros_gz" 2>/dev/null || true
pkill -9 -f "robot_state_publisher" 2>/dev/null || true
pkill -9 -f "slam_toolbox" 2>/dev/null || true
pkill -9 -f "amcl" 2>/dev/null || true
pkill -9 -f "ekf_node" 2>/dev/null || true
sleep 1

#################
#### Cleanup ####
#################

cleanup() {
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
    pkill -9 -f "rviz2" 2>/dev/null || true
    pkill -9 -f "ros_gz" 2>/dev/null || true
    pkill -9 -f "robot_state_publisher" 2>/dev/null || true
    pkill -9 -f "ekf_node" 2>/dev/null || true

    wait 2>/dev/null || true
    $RUN_EVAL && echo -e "${GREEN}Localization error log: $EVAL_CSV${NC}"
    echo -e "${GREEN}Done.${NC}"
}
trap cleanup SIGINT SIGTERM SIGHUP EXIT

##############################
#### Starting ROS2 Nodes  ####
##############################

echo -e "${GREEN}=== Starting Visual Localization + Navigation Pipeline ===${NC}"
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

echo -e "${GREEN}[3/6] Starting lidar scan merger...${NC}"
setsid ros2 run ira_laser_tools laserscan_multi_merger --ros-args --params-file \
    "$DIGITALTWIN_WS/install/ira_laser_tools/share/ira_laser_tools/config/laserscan_merge.yaml" &
PIDS+=($!)
sleep 3

# localization:=true  -> Mem/IncrementalMemory=false (map is read-only)
#                        Mem/InitWMWithAllNodes=true (whole map searchable for place recognition)
# RGBD/StartAtOrigin  -> true: robot is at the map origin at start (Gazebo spawn pose)
#                        false: start from last saved pose, camera must re-localize
# Rtabmap/DetectionRate 2 -> try to match the camera image against the map twice per second
echo -e "${GREEN}[4/6] Starting RTAB-Map (localization mode, start_at_origin=$START_AT_ORIGIN)...${NC}"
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
    subscribe_scan:=true \
    scan_topic:=/scan \
    localization:=true \
    database_path:='$DB_PATH' \
    rtabmap_viz:=false \
    rviz:=false \
    rtabmap_args:='--Reg/Strategy 2 \
        --Reg/Force3DoF true \
        --Grid/Sensor 0 \
        --Grid/RangeMin 0.35 \
        --Vis/FeatureType 8 \
        --Vis/MinInliers 15 \
        --RGBD/StartAtOrigin $START_AT_ORIGIN \
        --Rtabmap/DetectionRate 2.0' 2>&1 | tee -i '$RTAB_LOG'" &
PIDS+=($!)
sleep 15  # let RTAB-Map load the (large) database and publish /map before Nav2's static layer subscribes

# mapping_bringup_launch.py = Nav2 navigation servers only (no amcl, no map_server).
# The amcl/map_server sections in yahboom_M3Pro.yaml are simply ignored.
echo -e "${GREEN}[5/6] Starting Nav2 (planner + controller, no AMCL)...${NC}"
setsid bash -c "ros2 launch M3Pro_navigation mapping_bringup_launch.py \
    use_sim_time:=true \
    params_file:='$NAV2_PARAMS' 2>&1 | tee -i '$NAV2_LOG'" &
PIDS+=($!)
sleep 8

echo -e "${GREEN}[6/6] Starting RViz2...${NC}"
setsid ros2 launch nav2_bringup rviz_launch.py use_sim_time:=true &
PIDS+=($!)

if $RUN_EVAL; then
    echo -e "${GREEN}[eval] Starting localization error logger -> $EVAL_CSV${NC}"
    setsid python3 "$DIGITALTWIN_WS/tools/localization_error_logger.py" \
        --ros-args -p use_sim_time:=true -p csv_path:="$EVAL_CSV" -p label:=rtabmap_camera_lidar &
    PIDS+=($!)
fi

echo ""
echo -e "${GREEN}Ready. Send goals with \"Nav2 Goal\" in RViz2 (no 2D Pose Estimate needed).${NC}"
$START_AT_ORIGIN || echo -e "${YELLOW}--unknown-start: turn the robot towards a landmark until it re-localizes.${NC}"
echo -e "Logs: $RTAB_LOG | $NAV2_LOG"
echo -e "${GREEN}Press Ctrl+C in this terminal to stop everything.${NC}"
wait