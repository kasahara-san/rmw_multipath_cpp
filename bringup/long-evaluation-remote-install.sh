#!/usr/bin/env bash
set -euo pipefail
[[ $EUID -eq 0 && $# -eq 3 ]] || { echo 'root usage: remote-install PUBKEY GATE REPOSITORY' >&2; exit 2; }
pub=$1 gate=$2 repository=$3 runtime=/run/rmw-long-evaluation tag=rmw-long-evaluation-ephemeral
install -d -m 700 "$runtime" /root/.ssh
[[ -f $repository/bringup/network-impair.py ]] || { echo "not a rmw_multipath_cpp checkout: $repository" >&2; exit 2; }
sed "s|__RMW_MULTIPATH_ROOT__|$repository|" "$gate" > "$runtime/gate.py"; chmod 700 "$runtime/gate.py"
touch /root/.ssh/authorized_keys; chmod 600 /root/.ssh/authorized_keys
python3 - "$tag" <<'PY'
from pathlib import Path
import sys
p=Path('/root/.ssh/authorized_keys');tag=sys.argv[1]
p.write_text(''.join(line for line in p.read_text().splitlines(True) if tag not in line))
PY
key=$(cat "$pub")
printf '%s %s %s\n' 'restrict,from="192.168.50.20,192.168.51.20,192.168.62.20",command="/usr/bin/python3 /run/rmw-long-evaluation/gate.py"' "$key" "$tag" >> /root/.ssh/authorized_keys
cat > "$runtime/cleanup.sh" <<SH
#!/usr/bin/env bash
set +e
python3 $repository/bringup/network-impair.py \
  --config $repository/tests/fixtures/performance-evaluation-paths.json \
  --state /run/rmw-long-evaluation-robot-netem/state.json restore >/dev/null 2>&1
python3 - <<'PY'
from pathlib import Path
p=Path('/root/.ssh/authorized_keys')
if p.exists(): p.write_text(''.join(x for x in p.read_text().splitlines(True) if 'rmw-long-evaluation-ephemeral' not in x))
PY
SH
chmod 700 "$runtime/cleanup.sh"
systemctl stop rmw-long-evaluation-remote-guard.service 2>/dev/null || true
systemctl reset-failed rmw-long-evaluation-remote-guard.service 2>/dev/null || true
systemd-run --unit=rmw-long-evaluation-remote-guard.service \
  --property=RuntimeMaxSec=10h --property=TimeoutStopSec=30 \
  --property=ExecStopPost="$runtime/cleanup.sh" /usr/bin/sleep infinity >/dev/null
echo remote_guard=active
