#!/usr/bin/env bash
set +e
root=$(cd "$(dirname "$0")/.." && pwd)
out=$root/evidence/long-performance-evaluation-20261207
python3 "$root/bringup/network-impair.py" --config "$root/tests/fixtures/performance-evaluation-paths.json" \
  --state /run/rmw-long-evaluation-control-netem/state.json restore >>"$out/cleanup.log" 2>&1
if [[ -f /run/rmw-long-evaluation/remote-root-key ]]; then
  for peer in 192.168.50.10 192.168.51.10 192.168.62.10; do
    ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes \
      -o UserKnownHostsFile=/home/common/.ssh/known_hosts \
      -i /run/rmw-long-evaluation/remote-root-key root@"$peer" finalize >>"$out/cleanup.log" 2>&1 && break
  done
fi
python3 - <<'PY'
from pathlib import Path
Path('/home/common/.config/systemd/user/rmw-multipath-router.service.d/90-long-evaluation.conf').unlink(missing_ok=True)
PY
runuser -u common -- env HOME=/home/common XDG_RUNTIME_DIR=/run/user/1000 \
  DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus systemctl --user daemon-reload >>"$out/cleanup.log" 2>&1
runuser -u common -- env HOME=/home/common XDG_RUNTIME_DIR=/run/user/1000 \
  DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus systemctl --user restart rmw-multipath-router.service >>"$out/cleanup.log" 2>&1
chown -R common:common "$out" 2>/dev/null
