#!/usr/bin/env bash
# Optional helper: source this file in a terminal that runs ROS applications
# through rmw_multipath_cpp.  It is equivalent to
#
#   source /opt/ros/humble/setup.bash
#   source install/setup.bash
#   export RMW_IMPLEMENTATION=rmw_multipath_cpp
#
# The configuration is found automatically (<repository>/config/node.json5, ~/.config/rmw_multipath/node.json5
# or /etc/rmw-multipath/node.json5).  Pass a path only to use another file.
if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  echo "source bringup/activate-rmw.sh [/absolute/path/to/node.json5]" >&2
  exit 2
fi

_rmw_multipath_project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
_rmw_multipath_config=${1:-}
if [[ -n $_rmw_multipath_config && ! -f $_rmw_multipath_config ]]; then
  echo "rmw_multipath_cpp: cannot read $_rmw_multipath_config" >&2
  unset _rmw_multipath_project _rmw_multipath_config
  return 2
fi

# Generated Zenoh files come from the node configuration; inherited raw Zenoh
# or Cyclone DDS settings would bypass it.  ROS_DOMAIN_ID is kept, as in every
# other RMW.
unset ZENOH_SESSION_CONFIG_URI ZENOH_ROUTER_CONFIG_URI
# A plain rmw_zenoh_cpp setup (e.g. connect/endpoints=tcp/127.0.0.1:7447)
# would point the session at a Router that this RMW does not run.
unset ZENOH_CONFIG_OVERRIDE ZENOH_ROUTER_CHECK_ATTEMPTS
unset RMW_MULTIPATH_POLICY_FILE RUST_LOG CYCLONEDDS_URI
source /opt/ros/humble/setup.bash
source "$_rmw_multipath_project/install/setup.bash"
export RMW_IMPLEMENTATION=rmw_multipath_cpp
if [[ -n $_rmw_multipath_config ]]; then
  export RMW_MULTIPATH_CONFIG_FILE
  RMW_MULTIPATH_CONFIG_FILE=$(realpath -- "$_rmw_multipath_config")
fi
unset _rmw_multipath_project _rmw_multipath_config
