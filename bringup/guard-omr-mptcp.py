#!/usr/bin/env python3
"""Let the existing OMR VPS reconciler retain explicitly delegated L2 children.

This changes no MPTCP protocol or default-interface configuration. Without
the guard, stock omr-service removes every non-default interface endpoint
every ten seconds, including newly authenticated multipath endpoints.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
TAG='# rmw_multipath: preserve root-delegated endpoint interfaces'
NEEDLE='\tfor intf in `ls -1 /sys/class/net`; do\n'
GUARD='''\t\t# rmw_multipath: preserve root-delegated endpoint interfaces
\t\tlocal owned=/run/rmw-multipath/mptcp-owned-interfaces
\t\tif [ -f "$owned" ] && [ ! -L "$owned" ] &&
\t\t   [ "$(stat -c '%u:%a' "$owned" 2>/dev/null)" = 0:600 ] &&
\t\t   grep -Fxq -- "$intf" "$owned"; then
\t\t\tcontinue
\t\tfi
'''


def patch(text):
    if TAG in text:return text
    if text.count(NEEDLE)!=1:raise ValueError('unknown OMR VPS loop; refusing a speculative patch')
    return text.replace(NEEDLE,NEEDLE+GUARD)


def main():
    p=argparse.ArgumentParser();p.add_argument('--l2-profile',required=True);a=p.parse_args()
    if os.geteuid():raise PermissionError('OMR endpoint enrollment requires root')
    sys.path.insert(0,str(ROOT/'control'))
    from multipath.server_l2 import ServerLinks
    w=ServerLinks(a.l2_profile);leader,_=w.leader()
    if not w.settings.get('stock_omr_reconciler', True):
        raise ValueError('the enrolled server namespace has no stock OMR reconciler to patch')
    source=w.namespace_file(leader,'/usr/local/bin/omr-service')
    before=source.read_text();after=patch(before)
    directory=Path('/var/lib/multipath-server-l2/omr-interoperability-backups')
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    journal=directory/'guard-runtime.json'
    digest=hashlib.sha256(after.encode()).hexdigest()
    previous=json.loads(journal.read_text()) if journal.exists() else None
    needs_reload=previous!=dict(sha256=digest,phase='COMMITTED') or before!=after
    journal.write_text(json.dumps(dict(sha256=digest,phase='APPLYING'))+'\n');journal.chmod(0o600)
    if before!=after:
        backup=directory/('omr-service-'+str(time.time_ns()))
        backup.write_text(before);backup.chmod(0o600)
        pending=source.with_name('.omr-service.multipath.pending')
        pending.write_text(after);pending.chmod(source.stat().st_mode&0o777)
        subprocess.run(['/bin/bash','-n',str(pending)],check=True)
        pending.replace(source)
    # Publish only after the file contains the ownership guard. A failed
    # install leaves APPLYING, so a retry also reloads an older live loop.
    w.delegate_mptcp()
    command=['nsenter','-t',str(leader),'-n','-m','-p','-r','--','systemctl']
    active=subprocess.run(command+['is-active','--quiet','omr.service']).returncode==0
    if active and needs_reload:subprocess.run(command+['restart','omr.service'],check=True)
    journal.write_text(json.dumps(dict(sha256=digest,phase='COMMITTED'))+'\n')
    print('OMR endpoint ownership guard installed; loop reloaded:',active and needs_reload)
    print('Guarded source SHA256:',digest)


if __name__=='__main__':main()
