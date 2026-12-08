#!/usr/bin/env bash
# Root step of `multipath setup`: render and install the network-service
# enrollment for every peer in the node configuration.
#
#   sudo ./multipath enroll [CONFIG.json5]
#
# It automates render-root-v3.py, install-backend-instance.sh and
# install-omr-agent.sh.  OpenMPTCProuter itself must already be provisioned;
# its delegation is read from /etc/rmw-multipath/omr-delegation.json.
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
[[ $(id -u) -eq 0 ]] || { echo 'run with sudo: sudo ./multipath enroll' >&2; exit 2; }
user_uid=${SUDO_UID:-}
user_gid=${SUDO_GID:-}
[[ -n $user_uid && -n $user_gid ]] || {
  echo 'run through sudo from the ROS user account so the user can reach the service' >&2
  exit 2
}
user_home=$(getent passwd "$user_uid" | cut -d: -f6)
config=${1:-}
if [[ -z $config ]]; then
  for candidate in "$project/config/node.json5" "$user_home/.config/rmw_multipath/node.json5" \
      /etc/rmw-multipath/node.json5; do
    [[ -f $candidate ]] && { config=$candidate; break; }
  done
fi
[[ -n $config && -r $config ]] || {
  echo 'no node configuration; run `multipath init` and `multipath pair` first' >&2
  exit 2
}
delegation=${RMW_MULTIPATH_OMR_DELEGATION:-/etc/rmw-multipath/omr-delegation.json}
[[ -r $delegation ]] || {
  cat >&2 <<EOF
$delegation is missing.
OpenMPTCProuter has not been provisioned on this PC yet.  On the control PC
(role "server") run first:
  sudo ./multipath omr-server --peer-id ROBOT_CERTIFICATE_PEER_ID
It writes this delegation file (see docs/OMR_VERIFICATION_20261208.md).
EOF
  exit 2
}

output=$(mktemp -d /run/rmw-multipath-enroll.XXXXXX)
trap 'rm -rf -- "$output"' EXIT
python3 "$project/bringup/render-root-v3.py" --config "$config" --output "$output" \
  --uid "$user_uid" --gid "$user_gid" --omr-delegation "$delegation" > "$output/plan.json"
echo "enrollment plan for $config:"
cat "$output/plan.json"

python3 - "$output/plan.json" <<'PY' | while read -r instance profile; do
import json, sys
for row in json.load(open(sys.argv[1]))["backends"]:
    print(row["instance"], row["backend"])
PY
  bash "$project/bringup/install-backend-instance.sh" "$instance" "$profile"
done
bash "$project/bringup/install-omr-agent.sh" "$output/omr-agent.json"
echo 'network service enrolled; restart the Router: systemctl --user restart rmw-multipath-router'
