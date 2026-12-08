#!/usr/bin/env bash
set -euo pipefail
runtime=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/rmw_multipath/default.json
[[ -r $runtime ]] || { echo 'rmw_multipath Router is not running' >&2; exit 1; }
pid=$(python3 - "$runtime" <<'PY'
import json,sys
value=json.load(open(sys.argv[1]));pid=value.get('router_pid')
if type(pid) is not int or pid < 2: raise SystemExit(2)
print(pid)
PY
)
[[ -r /proc/$pid/status ]] || { echo 'recorded Router process no longer exists' >&2; exit 1; }
owner=$(awk '/^Uid:/{print $2}' "/proc/$pid/status")
[[ $owner == $(id -u) ]] || { echo 'refusing to signal a process owned by another user' >&2; exit 1; }
cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline")
[[ $cmd == *rmw_zenohd_core* ]] || { echo 'recorded PID is not rmw_zenohd_core' >&2; exit 1; }
kill -TERM "$pid"
