#!/usr/bin/env bash
set -euo pipefail
[[ $(id -u) -eq 0 && ( $# -eq 2 || $# -eq 3 ) ]] || {
  echo 'usage: sudo install-backend-instance.sh INSTANCE ROOT_PROFILE.json [VERIFIED_MQVPN_BINARY]' >&2
  exit 2
}
instance=$1 profile=$2 binary=${3:-}
[[ $instance =~ ^[a-z][a-z0-9_-]{0,63}$ ]] || { echo 'invalid instance name' >&2; exit 2; }
# Keep the resulting Unix socket below Linux sun_path (108 bytes).
(( ${#instance} <= 63 )) || { echo 'instance name makes backend socket too long' >&2; exit 2; }
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
profile_driver=$(python3 - "$profile" "$binary" <<'PY'
import json,pathlib,sys
p=json.load(open(sys.argv[1]))
state=pathlib.Path(p['state_directory'])
assert state.is_absolute() and str(state).startswith('/var/lib/') and '..' not in state.parts
drivers=set(p)&{'managed','omr_shared','legacy_config','driver_mux'}
assert drivers==({'managed'} if 'managed' in drivers else {'omr_shared'}), drivers
if 'managed' in p:
    assert len(sys.argv)>2 and sys.argv[2]
    assert p['managed']['mqvpn_binary']=='/usr/local/libexec/multipath-mqvpn'
    for key in ('psk_file','ca_file') if p['managed']['role']=='client' else ('psk_file','certificate_file','private_key_file'):
        path=pathlib.Path(p['managed'][key]);st=path.stat()
        assert path.is_absolute() and st.st_uid==0 and not st.st_mode&0o077
    print('managed')
else:
    assert len(sys.argv)<3 or not sys.argv[2], 'OMR-owned profile must not install a host-managed MQVPN binary'
    required={'l2_profile','peer_status','destination','local_address','ports','uplink_interface','gateway','route_table','rule_priority'}
    assert required<=set(p['omr_shared'])
    assert p['omr_shared'].get('role','router') in ('server','router')
    print('omr_shared')
PY
)
install -d -o root -g root -m 0755 /usr/local/lib/multipath-manager /usr/local/libexec "/etc/rmw-multipath/$instance"
cp -L "$project"/control/multipath/*.py /usr/local/lib/multipath-manager/
cp -r "$project/control/multipath/defaults" /usr/local/lib/multipath-manager/
chown -R root:root /usr/local/lib/multipath-manager
chmod -R go-w /usr/local/lib/multipath-manager
if [[ $profile_driver == managed ]]; then
  install -o root -g root -m 0755 "$binary" /usr/local/libexec/multipath-mqvpn
fi
install -o root -g root -m 0600 "$profile" "/etc/rmw-multipath/$instance/backend.json"
cat > /usr/local/libexec/multipath-backend <<'PY'
#!/usr/bin/python3
import importlib.util,sys
spec=importlib.util.spec_from_file_location('multipath','/usr/local/lib/multipath-manager/__init__.py',submodule_search_locations=['/usr/local/lib/multipath-manager'])
module=importlib.util.module_from_spec(spec);sys.modules['multipath']=module;spec.loader.exec_module(module)
from multipath.backend_cli import main
main()
PY
chmod 0755 /usr/local/libexec/multipath-backend
unit="/etc/systemd/system/multipath-backend-$instance.service"
cat > "$unit" <<EOF
[Unit]
Description=ROS 2 multipath privileged network helper ($instance)
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 -I /usr/local/libexec/multipath-backend --profile /etc/rmw-multipath/$instance/backend.json --socket /run/rmw-multipath-backend-$instance/backend.sock
Restart=on-failure
RestartSec=2
RuntimeDirectory=rmw-multipath-backend-$instance
StateDirectory=rmw-multipath-backend-$instance
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/run/rmw-multipath-backend-$instance /var/lib/rmw-multipath-backend-$instance
RestrictAddressFamilies=AF_UNIX AF_NETLINK AF_INET AF_INET6

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "$unit"
systemctl daemon-reload
systemctl enable --now "multipath-backend-$instance.service"
