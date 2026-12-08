#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
out=$root/evidence/long-performance-evaluation-20261207
peer=192.168.50.10
common_key=$root/state/secrets/letnote_ed25519
known=/home/common/.ssh/known_hosts
mode=${1:-start}
# Path of this repository on the robot PC (default: the same path as here).
remote_root=${RMW_MULTIPATH_REMOTE_ROOT:-$root}
[[ $mode == start || $mode == smoke ]] || { echo 'usage: start-long-performance-evaluation.sh [start|smoke]' >&2; exit 2; }
mkdir -p "$out"; sudo -v
PYTHONPATH="$root/control${PYTHONPATH:+:$PYTHONPATH}" python3 \
  "$root/tests/generate_long_evaluation_configs.py" --output "$out/configs" >/dev/null
if systemctl is-active --quiet rmw-long-evaluation.service 2>/dev/null; then
  echo 'rmw-long-evaluation.service is already active' >&2; exit 1
fi
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
umask 077
ssh-keygen -q -t ed25519 -N '' -C rmw-long-evaluation-ephemeral -f "$tmp/remote-root-key"
sudo install -d -m 700 /run/rmw-long-evaluation
sudo install -m 600 "$tmp/remote-root-key" /run/rmw-long-evaluation/remote-root-key
sudo install -m 644 "$tmp/remote-root-key.pub" /run/rmw-long-evaluation/remote-root-key.pub
scp -q -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$known" -i "$common_key" \
  "$tmp/remote-root-key.pub" "$root/bringup/long-evaluation-remote-gate.py" \
  "$root/bringup/long-evaluation-remote-install.sh" common@"$peer":/tmp/
read -rsp 'Remote sudo password: ' remote_password; echo
printf '%s\n' "$remote_password" | ssh -o BatchMode=yes -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile="$known" -i "$common_key" common@"$peer" \
  "sudo -S -p '' bash /tmp/long-evaluation-remote-install.sh /tmp/remote-root-key.pub /tmp/long-evaluation-remote-gate.py $remote_root"
unset remote_password
sudo ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$known" \
  -i /run/rmw-long-evaluation/remote-root-key root@"$peer" list >/dev/null
if [[ $mode == smoke ]]; then
  sudo python3 "$root/tests/run_long_performance_evaluation.py" --smoke --max-hours .25
  exit $?
fi
unit=$tmp/rmw-long-evaluation.service
cat > "$unit" <<EOF
[Unit]
Description=rmw_multipath unattended publication performance evaluation
After=network-online.target multipath-peer-network.service
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$root
ExecStart=/usr/bin/python3 $root/tests/run_long_performance_evaluation.py --warmup 10 --measure 60 --cooldown 10 --max-hours 9.5
ExecStopPost=$root/bringup/long-evaluation-local-cleanup.sh
RuntimeMaxSec=9h45m
TimeoutStopSec=180
KillMode=mixed
StandardOutput=append:$out/runner.log
StandardError=append:$out/runner.log

[Install]
WantedBy=multi-user.target
EOF
sudo install -m 644 "$unit" /run/systemd/system/rmw-long-evaluation.service
sudo systemctl daemon-reload
sudo systemctl start rmw-long-evaluation.service
sudo systemctl --no-pager --full status rmw-long-evaluation.service | sed -n '1,12p'
