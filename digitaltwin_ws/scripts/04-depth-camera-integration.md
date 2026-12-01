# Depth Camera Integration

This document covers how the M3Pro's RGB-D camera was added to the
digital twin, matching the topic layout the real hardware's depth-camera
driver already publishes.

## Files added

| File | Purpose |
|---|---|
| `digitaltwin_ws/src/yahboom_M3Pro_description/urdf/M3Pro.camera_links.xacro` | Adds the optical frames and the Gazebo Harmonic `rgbd_camera` sensor; data bridged to ROS via `ros_gz_bridge` and `ros_gz_image` in `gazebo_display.launch.py` |

## Files modified

| File | Change |
|---|---|
| `digitaltwin_ws/src/yahboom_M3Pro_description/urdf/M3Pro.urdf.xacro` | Added the `xacro:include` for the camera xacro and an instantiation of the `M3Pro_camera_links` macro |
| `digitaltwin_ws/src/yahboom_M3Pro_description/urdf/M3Pro.camera_links.xacro` | Image orientation fix: sensor `<pose>0 0 0 -1.5708 0 0</pose>` added, optical joints changed to `rpy="3.14159 -1.5708 0"` (see *Image orientation fix*) |

## Existing hardware-side node referenced

- `realworld_ws/src/ros_robot_app/laserscan_to_point_publisher/laserscan_to_point_publisher/pub_rgb_image.py`
  — subscribes to the camera's RGB topic on the real robot. The simulated
  camera now publishes on the same `/camera/color/image_raw` topic.

## Why these changes were necessary

The imported SolidWorks URDF already contained a `Camera` link (mesh +
inertial only, attached to `base_link` via a `revolute` joint with
`lower=upper=0`, i.e. effectively fixed) but no sensor behavior — it was
purely visual/geometric. Gazebo Harmonic needs an explicit sensor block
attached to that link (`type="rgbd_camera"`) to actually generate image and
depth data; unlike Gazebo Classic, there is no `libgazebo_ros_camera.so`
plugin — the sensor is declared natively in the URDF/SDF and its output is
bridged to ROS via `ros_gz_bridge` (for topic types parameter_bridge handles)
and `ros_gz_image` (for raw `Image` messages).

To keep the simulated stream consumable by the same nodes the real
hardware feeds, the sensor's output is remapped to the `/camera/...`
topic names of the real depth-camera driver (`color/image_raw`,
`depth/image_raw`, `color/camera_info`), and a dedicated
`camera_color_optical_frame` is added so image axes follow the ROS REP-103
optical convention (`+z` forward, `+x` right, `+y` down) rather than the
URDF's default `+x` forward convention — without this, RViz2 and any
image-based perception node would receive correctly-shaped data with an
incorrectly-oriented frame.

## How it works

```
Gazebo Harmonic rgbd_camera sensor (on Camera link, <topic>camera</topic>)
        │
        ├─ /camera/image        ──ros_gz_image──►  /camera/color/image_raw   (sensor_msgs/Image, RGB8)
        ├─ /camera/depth_image  ──ros_gz_image──►  /camera/depth/image_raw   (sensor_msgs/Image, 32FC1, metres)
        └─ /camera/camera_info  ──ros_gz_bridge─►  /camera/color/camera_info (sensor_msgs/CameraInfo)
```

The remappings are done in `gazebo_display.launch.py`. There is no separate
depth `camera_info` or point-cloud topic in the bridge: colour and depth
come from the same sensor with identical resolution and intrinsics, so
`/camera/color/camera_info` is valid for the depth image too. Consumers that
need a point cloud (e.g. the camera-only Nav2 pipeline in
`08-rtabmap-visual-slam-localization.md`) build it from the depth image.

Sensor configuration (`M3Pro.camera_links.xacro`):

| Parameter | Value |
|---|---|
| Sensor type | `rgbd_camera` (Gazebo Harmonic built-in) |
| Resolution | 640 × 480, `R8G8B8` |
| `horizontal_fov` | 1.047 rad (~60°) |
| Clip near/far | 0.1 m / 10.0 m |
| `update_rate` | 15 Hz (simulation time) |
| Sensor `<pose>` | `0 0 0 -1.5708 0 0` relative to the `Camera` link |
| Message frame | `M3Pro/Camera/camera_rgbd`, aliased to `camera_color_optical_frame` via `static_transform_publisher` (identity) |

TF chain:
`base_link → Camera → camera_color_optical_frame → M3Pro/Camera/camera_rgbd`
(and `Camera → camera_depth_optical_frame`).

## Image orientation fix

The `Camera` link inherits `Camera_Joint rpy="1.5708 0 0"` (a 90° roll) from
the SolidWorks export. Gazebo renders a camera along its link's `+x` axis
with the image "up" along the link's `+z` axis, so the raw image came out
**rotated by 90°**: in `rqt_image_view` it only looked upright with the
viewer's rotation set to 90°, and the displayed image was portrait instead of
640 × 480 landscape.

The original optical joint (`rpy="-1.5708 0 -1.5708"`, the standard REP-103
rotation) did **not** cancel the roll: composing it with the link's roll gives
an optical frame whose `x` points down and `y` points left instead of right
and down. Image and TF were rolled the same way, so geometry-based consumers
(RTAB-Map) were still self-consistent, but the image did not look like the
real camera's.

Fix (both verified numerically):

1. `<pose>0 0 0 -1.5708 0 0</pose>` inside the `<sensor>` block undoes the
   link's roll, so Gazebo renders the image upright.
2. Both optical joints use `rpy="3.14159 -1.5708 0"`, which together with
   the link's roll gives exactly `x` right, `y` down, `z` forward.

Result: `/camera/color/image_raw` is upright, 640 × 480 landscape, with the
viewer's rotation at 0°.

## Resolved: topic namespace doubling

An earlier Gazebo Classic setup (`libgazebo_ros_camera` with both
`camera_name` and `<namespace>` set) published under
`/camera/camera/...`. With the Gazebo Harmonic sensor and the explicit
remappings in `gazebo_display.launch.py`, the topics are now
`/camera/color/image_raw`, `/camera/depth/image_raw` and
`/camera/color/camera_info`, matching the real driver. Verified with
`ros2 topic list` and
`ros2 topic echo /camera/color/camera_info --once --field header.frame_id`
(→ `M3Pro/Camera/camera_rgbd`).

## Current status

- Camera visuals render correctly in Gazebo Harmonic; the include and
  instantiation in `M3Pro.urdf.xacro` are active:

  ```xml
  <xacro:include filename="$(find yahboom_M3Pro_description)/urdf/M3Pro.camera_links.xacro"/>
  ...
  <xacro:M3Pro_camera_links/>
  ```
- Image upright after the orientation fix.
- All three topics publish. Measured in wall-clock time they arrive at
  ~4.6–5.4 Hz, because Gazebo runs at ~0.3× real time on the development
  laptop; in simulation time this is the configured 15 Hz.
- Used by RTAB-Map mapping and localization, including camera-only
  navigation (`08-rtabmap-visual-slam-localization.md`).

## How to test

```bash
source digitaltwin_ws/install/setup.bash
ros2 launch yahboom_M3Pro_description gazebo_display.launch.py
# in a second terminal:
ros2 topic list | grep camera
ros2 topic hz /camera/color/image_raw        # one topic per command
ros2 topic echo /camera/color/camera_info --once --field header.frame_id
ros2 run rqt_image_view rqt_image_view /camera/color/image_raw
```

Expected: image upright and landscape with the viewer's rotation at 0°,
frame id `M3Pro/Camera/camera_rgbd`.
