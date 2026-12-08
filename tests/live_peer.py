"""Resolve the live peer management path used by destructive-free tests.

The configured SSH address is only a bootstrap fallback.  USB Ethernet names
and addresses can change after a Parallels hot-plug, while the authenticated
peer inventory already contains fresh, interface-bound alternatives.
"""
import subprocess
import time


def _base(ssh, address, binding=None):
    argv = ['ssh', '-i', ssh['identity_file'], '-o', 'BatchMode=yes',
            '-o', 'IdentitiesOnly=yes', '-o', 'ConnectTimeout=4',
            '-o', 'StrictHostKeyChecking=yes',
            '-o', 'UserKnownHostsFile='+ssh['known_hosts_file'],
            '-o', 'HostKeyAlias='+ssh.get('host_key_alias', ssh['address'])]
    if binding:
        argv += ['-B', binding['local_interface'], '-b', binding['local_address']]
    return argv + [ssh['user']+'@'+address]


def ssh_argv(policy, status, probe=True):
    """Return SSH argv for the first currently reachable authenticated path."""
    ssh = policy['deployment']['ssh']
    backend = ((status or {}).get('backend') or {}).get('value') or {}
    now = time.time()
    candidates = []
    seen = set()
    for row in backend.get('peer_management_paths', []):
        key = (row.get('address'), row.get('local_interface'), row.get('local_address'))
        if (row.get('expires_at', 0) <= now or not all(key) or key in seen):
            continue
        seen.add(key); candidates.append((row['address'], row))
    if ssh['address'] not in {address for address, _ in candidates}:
        candidates.append((ssh['address'], None))
    errors = []
    for address, binding in candidates:
        argv = _base(ssh, address, binding)
        if not probe:
            return argv
        result = subprocess.run(argv+['true'], text=True, capture_output=True, timeout=8)
        if result.returncode == 0:
            return argv
        errors.append(address+': '+result.stderr.strip()[-240:])
    raise RuntimeError('No reachable authenticated peer SSH path: '+'; '.join(errors))


def source_remote_install(root):
    """Prefer the currently deployed build, with the preserved build fallback."""
    automatic = str(root/'install-autoconnect/setup.bash')
    preserved = str(root/'install/setup.bash')
    return ('if [ -f '+repr(automatic)+' ]; then source '+repr(automatic)+
            '; else source '+repr(preserved)+'; fi; ')
