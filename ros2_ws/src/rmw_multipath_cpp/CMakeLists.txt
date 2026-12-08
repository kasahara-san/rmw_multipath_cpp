cmake_minimum_required(VERSION 3.16)
project(rmw_multipath_cpp)
find_package(ament_cmake REQUIRED)
find_package(ament_cmake_python REQUIRED)
find_package(Python3 REQUIRED COMPONENTS Interpreter)
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
  "${CMAKE_CURRENT_SOURCE_DIR}/prepare_upstream.py" "${CMAKE_CURRENT_SOURCE_DIR}/upstream_fixes.py" "${CMAKE_CURRENT_SOURCE_DIR}/qos_fixes.py" "${CMAKE_CURRENT_SOURCE_DIR}/package.xml")
set(RMW_MULTIPATH_UPSTREAM "${CMAKE_CURRENT_SOURCE_DIR}/../../../.deps/rmw_zenoh"
  CACHE PATH "Official rmw_zenoh checkout pinned by prepare_upstream.py")
execute_process(
  COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/prepare_upstream.py"
    "${RMW_MULTIPATH_UPSTREAM}" "${CMAKE_CURRENT_BINARY_DIR}/upstream" "${CMAKE_CURRENT_SOURCE_DIR}"
  RESULT_VARIABLE prepare_result)
if(NOT prepare_result EQUAL 0)
  message(FATAL_ERROR "Upstream preparation failed; run rmw_multipath/build.sh first")
endif()
# Install the configuration, policy and Router launcher package alongside the
# RMW.  `ros2 run rmw_multipath_cpp rmw_zenohd` must work from an installed
# workspace without a source-tree PYTHONPATH.
ament_python_install_package(multipath
  PACKAGE_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../../../control/multipath")
add_subdirectory("${CMAKE_CURRENT_BINARY_DIR}/upstream" "${CMAKE_CURRENT_BINARY_DIR}/native")
# Keep the upstream target and its link dependencies, but reserve the public
# `rmw_zenohd` executable name for the configuration-aware launcher.  The
# launcher execs this binary after generating the single-Router runtime.
set_target_properties(rmw_zenohd PROPERTIES OUTPUT_NAME rmw_zenohd_core)
# The default node file lives in this checkout: <repository>/config/node.json5.
# Record the checkout for the C++ RMW and the installed Python package, so a
# copy registered in another ROS prefix still finds the same file.
get_filename_component(RMW_MULTIPATH_SOURCE_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/../../.." ABSOLUTE)
foreach(config_target rmw_multipath_cpp rmw_zenohd)
  target_compile_definitions(${config_target} PRIVATE
    RMW_MULTIPATH_REPOSITORY_CONFIG="${RMW_MULTIPATH_SOURCE_ROOT}/config/node.json5")
endforeach()
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/_source.py"
  "\"\"\"Generated at build time: the rmw_multipath_cpp checkout.\"\"\"\nSOURCE_ROOT = \"${RMW_MULTIPATH_SOURCE_ROOT}\"\n")
ament_get_python_install_dir(rmw_multipath_python_install_dir)
install(FILES "${CMAKE_CURRENT_BINARY_DIR}/_source.py"
  DESTINATION "${rmw_multipath_python_install_dir}/multipath")
install(PROGRAMS "${CMAKE_CURRENT_SOURCE_DIR}/router_launcher.py"
  DESTINATION lib/${PROJECT_NAME} RENAME rmw_zenohd)
set(RMW_MULTIPATH_ZENOH_GUARD_LIBRARY "${CMAKE_CURRENT_SOURCE_DIR}/../../../.deps/zenoh-guard/zenoh-c/target/release/libzenohc.so" CACHE FILEPATH "Private opt-in Zenoh link priority guard SDK")
if(EXISTS "${RMW_MULTIPATH_ZENOH_GUARD_LIBRARY}")
  install(FILES "${RMW_MULTIPATH_ZENOH_GUARD_LIBRARY}" DESTINATION lib)
  set(guard_headers "${CMAKE_CURRENT_SOURCE_DIR}/../../../.deps/zenoh-guard/include")
  get_filename_component(guard_library_directory "${RMW_MULTIPATH_ZENOH_GUARD_LIBRARY}" DIRECTORY)
  foreach(guard_target rmw_multipath_cpp rmw_zenohd multipath_config_check multipath_key_probe multipath_scout)
    target_include_directories(${guard_target} BEFORE PRIVATE "${guard_headers}")
    # The guard headers extend the zenoh-c ABI.  Loading the system vendor
    # library with those headers corrupts z_owned_config_t before main can
    # start.  Keep the opt-in library private to this package and make every
    # target which uses the extended headers resolve the matching SONAME.
    set_target_properties(${guard_target} PROPERTIES
      BUILD_RPATH "${guard_library_directory}"
      INSTALL_RPATH "$ORIGIN;$ORIGIN/..")
    # ROS setup files prepend the system Zenoh vendor directory to
    # LD_LIBRARY_PATH.  DT_RPATH is required here so that environment cannot
    # silently replace the ABI-matched private library with the older system
    # ABI.  The scope is limited to this opt-in RMW's targets.
    target_link_options(${guard_target} PRIVATE "-Wl,--disable-new-dtags")
  endforeach()
  target_include_directories(rmw_multipath_cpp BEFORE INTERFACE "$<INSTALL_INTERFACE:include/zenohc_guard>")
  install(DIRECTORY "${guard_headers}/" DESTINATION include/zenohc_guard)
  install(FILES "${CMAKE_CURRENT_SOURCE_DIR}/../../../.deps/zenoh-guard/BUILD.json" DESTINATION share/${PROJECT_NAME}/vendor)
endif()
