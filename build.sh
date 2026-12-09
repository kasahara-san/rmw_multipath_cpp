#!/usr/bin/env bash
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
upstream="$project/.deps/rmw_zenoh"
if [[ ! -d "$upstream/.git" ]]; then
  mkdir -p "$project/.deps"
  git clone --depth 1 --branch 0.1.11 https://github.com/ros2/rmw_zenoh.git "$upstream"
fi
set +u
source /opt/ros/humble/setup.bash
set -u
export CMAKE_BUILD_PARALLEL_LEVEL=${CMAKE_BUILD_PARALLEL_LEVEL:-2}
export MAKEFLAGS="-j${CMAKE_BUILD_PARALLEL_LEVEL}"
# Build a private, pinned SDK with generated ABI headers. The installed system
# Zenoh SDK stays available for the original rmw_zenoh_cpp and bridge fallback.
bash "$project/bringup/build-zenoh-guard.sh"
cd "$project"
colcon --log-base "${RMW_MULTIPATH_LOG_BASE:-log}" build --base-paths ros2_ws/src \
  --build-base "${RMW_MULTIPATH_BUILD_BASE:-build}" --install-base "${RMW_MULTIPATH_INSTALL_BASE:-install}" \
  --executor sequential --cmake-force-configure --cmake-args -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=RelWithDebInfo \
  -DRMW_MULTIPATH_UPSTREAM="$upstream" "$@"
touch "${RMW_MULTIPATH_INSTALL_BASE:-install}/.built"  # multipath setup/omr compare sources with it
