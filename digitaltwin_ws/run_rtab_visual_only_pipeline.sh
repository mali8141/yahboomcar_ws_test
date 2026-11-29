#!/bin/bash
# run_rtab_visual_only_pipeline.sh
# Sim counterpart of realworld_ws/custom_scripts/mapper_rtab_visual_only.sh
#
# RTAB-Map with VISUAL ODOMETRY ONLY: the simulated RGB-D camera is the only
# sensor. No LiDAR, no wheel odometry, no IMU.
#
#   rgbd_odometry  : /camera/color + /camera/depth  -> odom -> base_footprint (TF)
#   rtabmap        : loop closure + map             -> map  -> odom           (TF)
#
# IMPORTANT: Gazebo's own odom TF (DiffDrive plugin, odom -> base_footprint) is
# turned off with bridge_tf:=false. Otherwise two nodes would publish the same
# transform and the pose would jump between them.
#
# Output (written when you press Ctrl+C):
#   src/slam/saved_maps/rtab_visual_only/maze_rtab_visual_only.db
#   src/slam/saved_maps/rtab_visual_only/maze_rtab_visual_only.pgm/.yaml
#
# Drive slowly in a second terminal (fast turns make visual odometry lose track):
#   ros2 run teleop_twist_keyboard teleop_twist_keyboard
# Keep the camera pointed at textured walls / landmarks. Plain walls give no
# features. If odometry is lost, RViz shows the pose freeze; back up towards
# something textured and it resets after one frame (Odom/ResetCountdown 1).
#
# UNTESTED - written from the realworld_ws script and the existing
# run_visual_mapping_pipeline.sh.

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

################################
#### Script specific Config ####
################################

MAP_DIR="$DIGITALTWIN_WS/src/slam/saved_maps/rtab_visual_only"
DB_PATH="$MAP_DIR/maze_rtab_visual_only.db"
GRID_PREFIX="$MAP_DIR/maze_rtab_visual_only"
RTAB_LOG="/tmp/rtab_visual_only_$(date +%s).log"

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
pkill -9 -f "rgbd_odometry" 2>/dev/null || true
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

    # 2) Stop RTAB-Map gracefully so the database is written completely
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
    pkill -9 -f "rviz2" 2>/dev/null || true
    pkill -9 -f "ros_gz" 2>/dev/null || true
    pkill -9 -f "robot_state_publisher" 2>/dev/null || true
    pkill -9 -f "rgbd_odometry" 2>/dev/null || true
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

echo -e "${GREEN}=== Starting RTAB-Map Visual-Only Pipeline ===${NC}"
echo ""

# bridge_tf:=false -> Gazebo's odom->base_footprint is NOT bridged;
# rgbd_odometry becomes the only odometry source.
echo -e "${GREEN}[1/2] Starting Gazebo + robot + maze (Gazebo odom TF disabled)...${NC}"
setsid ros2 launch yahboom_M3Pro_description gazebo_display.launch.py bridge_tf:=false &
PIDS+=($!)
sleep 8

# Key choices:
#   visual_odometry:=true, icp_odometry:=false -> rgbd_odometry node is started
#   frame_id:=base_footprint -> VO publishes odom->base_footprint, the same
#                               link Gazebo's DiffDrive uses, so the URDF tree
#                               (base_footprint->base_link->Camera) stays intact
#   subscribe_scan:=false    -> LiDAR not used
#   Grid/Sensor 1            -> 2D grid projected from the depth camera
#   Grid/RangeMax 4.0        -> ignore far, noisy depth for the grid
#   Reg/Force3DoF true       -> planar robot: x, y, yaw only
#   Odom/ResetCountdown 1    -> recover automatically after VO is lost
#   approx_sync_max_interval -> Gazebo stamps RGB and depth identically,
#                               so a tight tolerance is enough
echo -e "${GREEN}[2/2] Starting RTAB-Map (visual odometry, camera only)...${NC}"
setsid bash -c "ros2 launch rtabmap_launch rtabmap.launch.py \
    use_sim_time:=true \
    frame_id:=base_footprint \
    odom_frame_id:=odom \
    visual_odometry:=true \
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
    odom_args:='--Odom/Strategy 0 \
        --Odom/ResetCountdown 1 \
        --Vis/FeatureType 8 \
        --Vis/MaxFeatures 1000 \
        --Vis/MinInliers 10 \
        --OdomF2M/MaxSize 1500 \
        --OdomF2M/BundleAdjustment 0 \
        --Reg/Force3DoF true' \
    rtabmap_args:='--delete_db_on_start \
        --Reg/Strategy 0 \
        --Reg/Force3DoF true \
        --Vis/FeatureType 8 \
        --Vis/MaxFeatures 1000 \
        --Vis/MinInliers 10 \
        --Grid/Sensor 1 \
        --Grid/RangeMax 4.0 \
        --Grid/RayTracing true \
        --Grid/3D false \
        --RGBD/LinearUpdate 0.1 \
        --RGBD/AngularUpdate 0.1 \
        --Mem/STMSize 30 \
        --Rtabmap/DetectionRate 1.0' 2>&1 | tee -i '$RTAB_LOG'" &
RTABMAP_PID=$!

echo ""
echo -e "${GREEN}Visual-only mapping running. Drive the robot SLOWLY in another terminal:${NC}"
echo -e "    ros2 run teleop_twist_keyboard teleop_twist_keyboard"
echo -e "${GREEN}Press Ctrl+C here when done - the map is saved on exit.${NC}"
echo -e "RTAB-Map log: $RTAB_LOG"
wait
