#!/usr/bin/env bash
set -euo pipefail

project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
# Without an argument the Router finds <repository>/config/node.json5,
# ~/.config/rmw_multipath/node.json5 or
# /etc/rmw-multipath/node.json5 itself, so later `multipath pair` edits only
# need a service restart.
config=${1:-}
[[ -z $config ]] || config=$(realpath -- "$config")
prefix=${RMW_MULTIPATH_INSTALL_PREFIX:-$project/install}
launcher=$prefix/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd
core=$prefix/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd_core
setup=$prefix/setup.bash
[[ ( -z $config || -r $config ) && -x $launcher && -x $core && -r $setup ]] || {
  echo 'build rmw_multipath_cpp and provide a readable JSON5 configuration first' >&2
  exit 2
}

unit_dir=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
mkdir -p -- "$unit_dir"
python3 - "$unit_dir/rmw-multipath-router.service" "$config" "$launcher" "$core" "$setup" <<'PY'
from pathlib import Path
import shlex
import sys

target, config, launcher, core, setup = map(str, sys.argv[1:])

def quote(value):
    # systemd quoted strings use C-style backslash escaping.  A percent is a
    # specifier even inside quotes, so preserve literal percent characters.
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'

text = f'''[Unit]
Description=rmw_multipath single Zenoh Router
After=default.target

[Service]
Type=simple
{('Environment=' + quote('RMW_MULTIPATH_CONFIG_FILE=' + config) + chr(10)) if config else ''}Environment=RMW_IMPLEMENTATION=rmw_multipath_cpp
Environment={quote('RMW_MULTIPATH_ROUTER_CORE=' + core)}
ExecStart=/bin/bash -lc {quote('source /opt/ros/humble/setup.bash; source ' + shlex.quote(setup) + '; exec ' + shlex.quote(launcher))}
Restart=on-failure
RestartSec=3
TimeoutStopSec=15

[Install]
WantedBy=default.target
'''
path = Path(target)
temporary = path.with_suffix('.tmp')
temporary.write_text(text)
temporary.chmod(0o644)
temporary.replace(path)
PY

systemctl --user daemon-reload
systemctl --user enable rmw-multipath-router.service
echo "installed $unit_dir/rmw-multipath-router.service"
echo 'start it with: systemctl --user start rmw-multipath-router.service'
