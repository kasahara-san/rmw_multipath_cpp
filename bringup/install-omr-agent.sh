#!/usr/bin/env bash
set -euo pipefail
[[ $(id -u) -eq 0 && $# -eq 1 ]] || { echo 'usage: sudo install-omr-agent.sh ROOT_REVIEWED_ENROLLMENT.json' >&2; exit 2; }
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
install -d -o root -g root -m 0755 /usr/local/lib/rmw-multipath /usr/local/libexec /etc/rmw-multipath
install -o root -g root -m 0644 "$project/control/multipath/omr_agent.py" /usr/local/lib/rmw-multipath/omr_agent.py
cat > /usr/local/libexec/rmw-multipath-omr <<'PY'
#!/usr/bin/python3
import importlib.util,sys
spec=importlib.util.spec_from_file_location('omr_agent','/usr/local/lib/rmw-multipath/omr_agent.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);module.main()
PY
chmod 0755 /usr/local/libexec/rmw-multipath-omr
install -o root -g root -m 0600 "$1" /etc/rmw-multipath/omr-agent.json
install -o root -g root -m 0644 "$project/bringup/rmw-multipath-omr.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable rmw-multipath-omr.service
# The service reads the enrollment only at start.  `enable --now` would keep an
# already running agent on the previous file, which then rejects every newly
# enrolled interface ("requested interface is not root-enrolled").
systemctl restart rmw-multipath-omr.service
