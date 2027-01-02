#!/bin/bash
# run_rtab_full_fusion_pipeline.sh
# Sim counterpart of realworld_ws/custom_scripts/mapper_rtab_full_fusion.sh
#
# RTAB-Map with FULL SENSOR FUSION:
#   RGB-D camera      /camera/color + /camera/depth   -> loop closure (visual)
#   merged LiDAR      /scan                            -> loop refinement (ICP) + 2D grid
#   odometry          EKF (robot_localization): wheel speed /odom_raw + IMU gyro
#                     /imu/data_raw -> /odom and TF odom->base_footprint
#   IMU               /imu/data_raw (Gazebo IMU, includes orientation) -> gravity constraint
#
# Differences from the real-robot script, and why:
#   - Like the real robot, /odom comes from an EKF (src/M3Pro_navigation/param/ekf_sim.yaml). Gazebo's
#     raw wheel odometry miscounts turns (4 wheels skid when turning), so the EKF
#     takes the rotation rate from the IMU gyro instead. Gazebo's own odom TF is
#     disabled (bridge_tf:=false) so the EKF is the only odom->base_footprint source.
#   - The real robot filters the IMU with imu_filter_madgwick; here /imu/data_raw
#     is used directly (Gazebo's IMU already reports orientation).
#   - Reg/Strategy is 2 (Visual+ICP). Valid values are 0=Vis, 1=Icp, 2=VisIcp;
#     the "3" in the realworld script is not a valid value.
#   - No separate visual/ICP odometry node: the robot already has wheel odometry,
#     and two odometry nodes would both try to publish odom->base_footprint.
#
# Output (written when you press Ctrl+C):
#   src/slam/saved_maps/rtabmap_camera_lidar/maze.db
#   src/slam/saved_maps/rtabmap_camera_lidar/maze.pgm/.yaml
#
# Drive the robot in a second terminal:
#   ros2 run teleop_twist_keyboard teleop_twist_keyboard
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

MAP_DIR="$DIGITALTWIN_WS/src/slam/saved_maps/rtabmap_camera_lidar"
DB_PATH="$MAP_DIR/maze.db"
GRID_PREFIX="$MAP_DIR/maze"
RTAB_LOG="/tmp/rtab_full_fusion_$(date +%s).log"
EKF_PARAMS="$DIGITALTWIN_WS/src/M3Pro_navigation/param/ekf_sim.yaml"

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

if [ ! -f "$EKF_PARAMS" ]; then
    echo -e "${RED}ERROR: EKF config not found at $EKF_PARAMS${NC}"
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
pkill -9 -f "rtabmap_(slam|odom|util|viz|launch)" 2>/dev/null || true
pkill -9 -f "rviz2" 2>/dev/null || true
pkill -9 -f "ros_gz" 2>/dev/null || true
pkill -9 -f "robot_state_publisher" 2>/dev/null || true
pkill -9 -f "slam_toolbox" 2>/dev/null || true
pkill -9 -f "ekf_node" 2>/dev/null || true
sleep 1

#################
#### Cleanup ####
#################

CLEANED_UP=false
cleanup() {
    $CLEANED_UP && return
    CLEANED_UP=true
    echo ""

    if [ -n "$RTABMAP_PID" ]; then
        echo -e "${YELLOW}Saving 2D grid map to $GRID_PREFIX.pgm/.yaml ...${NC}"
        # 60 s: the sim runs slower than real time, 15 s was not enough
        timeout 60 ros2 run nav2_map_server map_saver_cli -f "$GRID_PREFIX" \
            --ros-args -p use_sim_time:=true 2>/dev/null \
            || echo -e "${YELLOW}  (2D grid export skipped - the .db is still saved)${NC}"
    fi

    if [ -n "$RTABMAP_PID" ]; then
        echo -e "${YELLOW}Stopping RTAB-Map and writing database (can take ~10 s)...${NC}"
        kill -INT "-$RTABMAP_PID" 2>/dev/null || true
        for _ in $(seq 1 30); do
            pgrep -f "rtabmap_slam/rtabmap" >/dev/null || break
            sleep 1
        done
    fi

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
    pkill -9 -f "rtabmap_(slam|odom|util|viz|launch)" 2>/dev/null || true
    pkill -9 -f "ekf_node" 2>/dev/null || true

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

echo -e "${GREEN}=== Starting RTAB-Map Full Fusion Pipeline ===${NC}"
echo ""

echo -e "${GREEN}[1/4] Starting Gazebo + robot + maze (Gazebo odom TF disabled)...${NC}"
setsid ros2 launch yahboom_M3Pro_description gazebo_display.launch.py bridge_tf:=false &
PIDS+=($!)
sleep 15  # sim runs slower than real time; let the robot spawn before the merger starts

# EKF: wheel speed + IMU gyro -> /odom and TF odom->base_footprint
echo -e "${GREEN}[2/4] Starting EKF (wheel odometry + IMU gyro -> /odom)...${NC}"
setsid ros2 run robot_localization ekf_node --ros-args \
    -r __node:=ekf_filter_node \
    --params-file "$EKF_PARAMS" \
    -r odometry/filtered:=/odom &
PIDS+=($!)
sleep 3

echo -e "${GREEN}[3/4] Starting lidar scan merger (/scan0 + /scan1 -> /scan)...${NC}"
setsid ros2 run ira_laser_tools laserscan_multi_merger --ros-args --params-file \
    "$DIGITALTWIN_WS/install/ira_laser_tools/share/ira_laser_tools/config/laserscan_merge.yaml" &
PIDS+=($!)
sleep 3

# Key choices:
#   visual_odometry/icp_odometry:=false + odom_frame_id:=odom
#        -> odometry from the EKF's TF; RTAB-Map does SLAM only
#   imu_topic:=/imu/data_raw -> gravity constraint in graph optimisation
#   Reg/Strategy 2   -> loop closures found visually, refined with LiDAR ICP
#   Grid/Sensor 0    -> 2D occupancy grid from the LiDAR, not the depth camera
#   Reg/Force3DoF    -> planar robot: x, y, yaw only
#   Parameters below that are not listed here are copied from the realworld script.
echo -e "${GREEN}[4/4] Starting RTAB-Map (camera + LiDAR + wheel odom + IMU)...${NC}"
setsid bash -c "ros2 launch rtabmap_launch rtabmap.launch.py \
    use_sim_time:=true \
    frame_id:=base_link \
    odom_frame_id:=odom \
    visual_odometry:=false \
    icp_odometry:=false \
    rgb_topic:=/camera/color/image_raw \
    depth_topic:=/camera/depth/image_raw \
    camera_info_topic:=/camera/color/camera_info \
    subscribe_scan:=true \
    scan_topic:=/scan \
    imu_topic:=/imu/data_raw \
    approx_sync:=true \
    approx_sync_max_interval:=0.1 \
    sync_queue_size:=50 \
    topic_queue_size:=50 \
    database_path:='$DB_PATH' \
    rtabmap_viz:=false \
    rviz:=true \
    rtabmap_args:='--delete_db_on_start \
        --Reg/Strategy 2 \
        --Reg/Force3DoF true \
        --Grid/Sensor 0 \
        --Grid/RangeMin 0.35 \
        --Grid/3D false \
        --Grid/RayTracing true \
        --Vis/FeatureType 8 \
        --Vis/MaxFeatures 1000 \
        --Vis/MinInliers 15 \
        --Icp/VoxelSize 0.05 \
        --Icp/MaxCorrespondenceDistance 0.1 \
        --RGBD/ProximityBySpace true \
        --RGBD/ProximityMaxGraphDepth 0 \
        --RGBD/LinearUpdate 0.05 \
        --RGBD/AngularUpdate 0.05 \
        --Mem/STMSize 30 \
        --Rtabmap/DetectionRate 1.0' 2>&1 | tee -i '$RTAB_LOG'" &
RTABMAP_PID=$!

echo ""
echo -e "${GREEN}Full fusion mapping running. Drive the robot in another terminal:${NC}"
echo -e "    ros2 run teleop_twist_keyboard teleop_twist_keyboard"
echo -e "${GREEN}Press Ctrl+C here when done - the map is saved on exit.${NC}"
echo -e "RTAB-Map log: $RTAB_LOG"
wait
