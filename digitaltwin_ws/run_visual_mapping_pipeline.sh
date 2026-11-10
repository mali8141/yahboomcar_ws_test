#!/bin/bash
# run_visual_mapping_pipeline.sh
# Builds a camera + LiDAR map of the maze with RTAB-Map (SLAM mode).
#
# Launches Gazebo + robot, the dual-lidar scan merger and RTAB-Map, which
# fuses the simulated RGB-D camera (/camera/color + /camera/depth) with the
# merged scan (/scan) and Gazebo wheel odometry (TF odom->base_link).
#
# Output (written when you press Ctrl+C):
#   src/slam/saved_maps/rtabmap/maze_rtabmap.db   images + features + 3D + 2D grid
#   src/slam/saved_maps/rtabmap/maze_rtabmap.pgm/.yaml   2D grid (for figures / comparison)
#
# Drive the robot yourself in a second terminal:
#   ros2 run teleop_twist_keyboard teleop_twist_keyboard
# Cover the whole maze, pass the coloured landmarks, and drive key areas in
# both directions - the camera can only re-recognise views it has seen.
#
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
RTABMAP_PID=""

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

################################
#### Script specific Config ####
################################

# Stored in the source tree (not install/) so no rebuild is needed after mapping.
MAP_DIR="$DIGITALTWIN_WS/src/slam/saved_maps/rtabmap"
DB_PATH="$MAP_DIR/maze_rtabmap.db"
GRID_PREFIX="$MAP_DIR/maze_rtabmap"
RTAB_LOG="/tmp/rtabmap_mapping_$(date +%s).log"

#############################
#### Pre-flight checks   ####
#############################

if ! ros2 pkg prefix rtabmap_launch >/dev/null 2>&1; then
    echo -e "${RED}ERROR: rtabmap_launch not found.${NC}"
    echo -e "${YELLOW}Install it with: sudo apt install ros-\$ROS_DISTRO-rtabmap-ros${NC}"
    exit 1
fi

mkdir -p "$MAP_DIR"

if [ -f "$DB_PATH" ]; then
    BACKUP="$DB_PATH.bak_$(date +%Y%m%d_%H%M%S)"
    echo -e "${YELLOW}Existing database found - backing it up to $(basename "$BACKUP")${NC}"
    mv "$DB_PATH" "$BACKUP"
fi

#############################
#### Pre-flight cleanup  ####
#############################

echo -e "${YELLOW}Cleaning up any leftover processes from a previous run...${NC}"
pkill -9 -f "gz sim" 2>/dev/null || true
pkill -9 -f "laserscan_multi_merger" 2>/dev/null || true
pkill -9 -f "rtabmap" 2>/dev/null || true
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

    # 1) Export the 2D grid while RTAB-Map is still publishing /map
    if [ -n "$RTABMAP_PID" ]; then
        echo -e "${YELLOW}Saving 2D grid map to $GRID_PREFIX.pgm/.yaml ...${NC}"
        timeout 15 ros2 run nav2_map_server map_saver_cli -f "$GRID_PREFIX" \
            --ros-args -p use_sim_time:=true 2>/dev/null \
            || echo -e "${YELLOW}  (2D grid export skipped - the .db is still saved)${NC}"
    fi

    # 2) Stop RTAB-Map GRACEFULLY so it finishes writing the database.
    #    A SIGKILL here leaves a corrupted / empty .db.
    if [ -n "$RTABMAP_PID" ]; then
        echo -e "${YELLOW}Stopping RTAB-Map and writing database (can take ~10 s)...${NC}"
        kill -INT "-$RTABMAP_PID" 2>/dev/null || true
        for _ in $(seq 1 30); do
            pgrep -f "rtabmap_slam/rtabmap" >/dev/null || break
            sleep 1
        done
    fi

    # 3) Everything else
    echo -e "${YELLOW}Shutting down remaining nodes...${NC}"
    for pid in "${PIDS[@]}"; do
        kill -TERM "-$pid" 2>/dev/null || true
    done
    sleep 1
    pkill -9 -f "gz sim" 2>/dev/null || true
    pkill -9 -f "laserscan_multi_merger" 2>/dev/null || true
    pkill -9 -f "rviz2" 2>/dev/null || true
    pkill -9 -f "ros_gz" 2>/dev/null || true
    pkill -9 -f "robot_state_publisher" 2>/dev/null || true
    pkill -9 -f "rtabmap" 2>/dev/null || true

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

echo -e "${GREEN}=== Starting Visual Mapping Pipeline (RTAB-Map SLAM) ===${NC}"
echo ""

echo -e "${GREEN}[1/3] Starting Gazebo + robot + maze...${NC}"
setsid ros2 launch yahboom_M3Pro_description gazebo_display.launch.py &
PIDS+=($!)
sleep 8   # give Gazebo time to spawn the robot before the merger looks for /scan0,/scan1

echo -e "${GREEN}[2/3] Starting lidar scan merger...${NC}"
setsid ros2 run ira_laser_tools laserscan_multi_merger --ros-args --params-file \
    "$DIGITALTWIN_WS/install/ira_laser_tools/share/ira_laser_tools/config/laserscan_merge.yaml" &
PIDS+=($!)
sleep 3

# Key choices:
#   visual_odometry/icp_odometry:=false + odom_frame_id:=odom
#       -> odometry comes from Gazebo via TF (odom->base_link); RTAB-Map only does SLAM
#   Reg/Strategy 2   -> loop closures found with the camera, refined with lidar ICP
#                       (valid values: 0=Vis, 1=Icp, 2=VisIcp)
#   Grid/Sensor 0    -> 2D occupancy grid from the lidar (same source as the AMCL map)
#   Reg/Force3DoF    -> planar robot: x, y, yaw only
echo -e "${GREEN}[3/3] Starting RTAB-Map (SLAM mode, camera + lidar)...${NC}"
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
    database_path:='$DB_PATH' \
    rtabmap_viz:=false \
    rviz:=true \
    rtabmap_args:='--delete_db_on_start \
        --Reg/Strategy 2 \
        --Reg/Force3DoF true \
        --Grid/Sensor 0 \
        --Grid/RayTracing true \
        --Vis/MaxFeatures 1000 \
        --Vis/MinInliers 15 \
        --RGBD/LinearUpdate 0.1 \
        --RGBD/AngularUpdate 0.1 \
        --Rtabmap/DetectionRate 1.0' 2>&1 | tee -i '$RTAB_LOG'" &
RTABMAP_PID=$!

echo ""
echo -e "${GREEN}Mapping running. Drive the robot in another terminal:${NC}"
echo -e "    ros2 run teleop_twist_keyboard teleop_twist_keyboard"
echo -e "${GREEN}Press Ctrl+C here when the maze is covered - the map is saved on exit.${NC}"
echo -e "RTAB-Map log: $RTAB_LOG"
wait
