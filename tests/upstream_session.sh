#!/usr/bin/env bash
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
output="$project/evidence/upstream-session"
mkdir -p "$output/source"
python3 - "$project" "$output" <<'PY'
import pathlib,sys
project,out=map(pathlib.Path,sys.argv[1:])
source=project/'.deps/rmw_zenoh/test_rmw_zenoh_cpp/test/test_rmw_zenoh_session.cpp'
# The two upstream tests are unchanged apart from the isolated package include.
(out/'source/test_session.cpp').write_text(source.read_text().replace('rmw_zenoh_cpp/rmw_zenoh.hpp','rmw_multipath_cpp/rmw_zenoh.hpp'))
PY
cat > "$output/source/CMakeLists.txt" <<'CMAKE'
cmake_minimum_required(VERSION 3.20)
project(multipath_upstream_session_test)
set(CMAKE_CXX_STANDARD 17)
find_package(ament_cmake REQUIRED)
find_package(ament_cmake_gtest REQUIRED)
find_package(rclcpp REQUIRED)
find_package(rmw_multipath_cpp REQUIRED)
find_package(zenoh_cpp_vendor REQUIRED)
ament_add_gtest(upstream_session test_session.cpp)
target_link_libraries(upstream_session rclcpp::rclcpp rmw_multipath_cpp::rmw_multipath_cpp zenohcxx::zenohc)
CMAKE
set +u
source /opt/ros/humble/setup.bash
source "$project/install/setup.bash"
source "${MULTIPATH_TEST_ENV:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/rmw_multipath/current/env.bash}"
set -u
cmake -S "$output/source" -B "$output/build" > "$output/build.log" 2>&1
cmake --build "$output/build" -j2 >> "$output/build.log" 2>&1
"$output/build/upstream_session" --gtest_output="xml:$output/results.xml" | tee "$output/results.txt"
