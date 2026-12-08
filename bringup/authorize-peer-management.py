#!/usr/bin/env python3
"""Add an address range to one already-restricted authorized_keys entry.

Run as the target ordinary SSH user during initial enrollment.  The key blob
is never accepted on argv and is not printed; the operator selects it by its
SHA256 fingerprint.  Existing unrestricted or forced-command entries are not
modified.
"""
import argparse
import base64
import hashlib
import ipaddress
import os
from pathlib import Path
import tempfile


def fingerprint(blob):
    return 'SHA256:'+base64.b64encode(hashlib.sha256(base64.b64decode(blob)).digest()).decode().rstrip('=')


def update(path, wanted, sources):
    path=Path(path).resolve();st=path.stat()
    if st.st_uid!=os.getuid() or st.st_mode&0o022:
        raise PermissionError('authorized_keys must belong to the invoking user and not be group/world writable')
    requested=[str(ipaddress.ip_network(value,strict=False)) for value in sources]
    lines=path.read_text().splitlines();matches=[]
    for index,line in enumerate(lines):
        parts=line.split();key_index=next((n for n,value in enumerate(parts) if value.startswith(('ssh-','ecdsa-','sk-'))),None)
        if key_index is None or key_index+1>=len(parts):continue
        try:actual=fingerprint(parts[key_index+1])
        except Exception:continue
        options=' '.join(parts[:key_index])
        if actual==wanted and 'restrict' in options and 'from=' in options and 'command=' not in options:
            matches.append((index,key_index,parts))
    if len(matches)!=1:
        raise ValueError('expected exactly one restricted non-command key for the requested fingerprint')
    index,key_index,parts=matches[0]
    options=' '.join(parts[:key_index])
    import re
    source_match=re.search(r'(^|,)from="([^"]+)"(?=,|$)',options)
    if source_match is None:raise ValueError('selected key has no quoted source restriction')
    existing=source_match.group(2).split(',')
    for value in existing:ipaddress.ip_network(value,strict=False)
    added=[]
    for value in requested:
        if value not in existing:existing.append(value);added.append(value)
    replacement=source_match.group(1)+'from="'+','.join(existing)+'"'
    options=options[:source_match.start()]+replacement+options[source_match.end():]
    lines[index]=options+' '+' '.join(parts[key_index:])
    if not added:return []
    backup=path.with_name(path.name+'.before-multipath-management')
    if not backup.exists():
        backup.write_bytes(path.read_bytes());os.chmod(backup,st.st_mode&0o777)
    fd,name=tempfile.mkstemp(prefix='.authorized_keys.',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as stream:stream.write('\n'.join(lines)+'\n')
        os.chmod(name,st.st_mode&0o777);os.replace(name,path)
    finally:
        try:os.unlink(name)
        except FileNotFoundError:pass
    return added


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--authorized-keys',type=Path,default=Path.home()/'.ssh/authorized_keys')
    parser.add_argument('--fingerprint',required=True)
    parser.add_argument('--allow-source',action='append',required=True)
    args=parser.parse_args()
    added=update(args.authorized_keys,args.fingerprint,args.allow_source)
    print('fingerprint',args.fingerprint,'added',','.join(added) if added else 'none')


if __name__=='__main__':main()
