#!/usr/bin/env bash
# Foreground Router; the same as `ros2 run rmw_multipath_cpp rmw_zenohd`.
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
config=${1:-${RMW_MULTIPATH_CONFIG_FILE:-}}
set +u
source /opt/ros/humble/setup.bash
source "${RMW_MULTIPATH_INSTALL_PREFIX:-$project/install}/setup.bash"
set -u
if [[ -n $config ]]; then
  export RMW_MULTIPATH_CONFIG_FILE=$(realpath "$config")
fi
export RMW_IMPLEMENTATION=rmw_multipath_cpp
exec ros2 run rmw_multipath_cpp rmw_zenohd
