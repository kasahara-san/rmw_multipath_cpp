#!/usr/bin/env bash
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
[[ $(id -u) -ne 0 ]] || { echo 'Run as the ROS user; root enrollment is a separate reviewed step.' >&2; exit 1; }
# Check prerequisites before the long private Zenoh SDK build.
missing=()
# Checked with the system interpreter without the user site: the root
# enrollment (sudo ./multipath enroll) cannot see a pip --user install.
/usr/bin/python3 -s -c 'import json5' 2>/dev/null || missing+=("sudo apt install python3-json5")
# install-ros-prefix.py registers the RMW for root services (peer discovery).
command -v patchelf >/dev/null || missing+=("sudo apt install patchelf")
[[ -f /opt/ros/humble/share/zenoh_cpp_vendor/cmake/zenoh_cpp_vendorConfig.cmake ||
   -f /opt/ros/humble/share/zenoh_cpp_vendor/cmake/zenoh_cpp_vendor-config.cmake ]] ||
  missing+=("sudo apt install ros-humble-zenoh-cpp-vendor")
command -v colcon >/dev/null || missing+=("sudo apt install python3-colcon-common-extensions")
if (( ${#missing[@]} )); then
  echo 'Missing prerequisites. Install them first:' >&2
  printf '  %s\n' "${missing[@]}" >&2
  exit 2
fi
bash "$project/build.sh" "$@"
cat <<EOF
Built rmw_multipath_cpp without changing the system default RMW.

Single PC (no configuration needed):
  source $project/install/setup.bash
  export RMW_IMPLEMENTATION=rmw_multipath_cpp
  ros2 run rmw_multipath_cpp rmw_zenohd

Two PCs: ./multipath setup, then ./multipath pair code / pair add on both PCs,
then sudo ./multipath omr on the control PC.
EOF
