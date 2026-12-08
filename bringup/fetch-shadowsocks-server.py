#!/usr/bin/env python3
"""Fetch a pinned upstream static server without replacing installed OMR OSS."""
import argparse
import hashlib
import json
from pathlib import Path
import tarfile
import urllib.request

VERSION='1.25.0'
ARCHIVES={
    'aarch64':'2c24915b56a05effdab5898848bacfbcb625bc277b18febafc7a3aa45f87f3b0',
    'x86_64':'8439bf43c324b0fc273e663d0b1f8926fd8f666cbd1e0fd59b35096f0e778e92'}
LICENSE_HASH='b453481258ecf6dbe1ec0fb2efa621de6035fcddbee0868cb71b8ffc4c0c4782'


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--architecture',choices=list(ARCHIVES),required=True)
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();a.output.mkdir(parents=True,exist_ok=True)
    name=f'shadowsocks-v{VERSION}.{a.architecture}-unknown-linux-musl.tar.xz'
    url=f'https://github.com/shadowsocks/shadowsocks-rust/releases/download/v{VERSION}/{name}'
    archive=a.output/name
    if not archive.exists():
        with urllib.request.urlopen(url,timeout=30) as response:
            archive.write_bytes(response.read(32*1024*1024))
    digest=hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest!=ARCHIVES[a.architecture]:
        raise ValueError('upstream archive SHA256 mismatch')
    with tarfile.open(archive) as t:
        # Extract the one regular binary; never extract archive paths/symlinks.
        member=next(m for m in t if m.name=='ssserver' and m.isfile())
        binary=t.extractfile(member).read()
    license_url=f'https://raw.githubusercontent.com/shadowsocks/shadowsocks-rust/v{VERSION}/LICENSE'
    with urllib.request.urlopen(license_url,timeout=15) as response:
        license_text=response.read(65536)
    if hashlib.sha256(license_text).hexdigest()!=LICENSE_HASH:
        raise ValueError('pinned upstream license hash mismatch')
    target=a.output/'ssserver';target.write_bytes(binary);target.chmod(0o755)
    (a.output/'LICENSE').write_bytes(license_text)
    metadata=dict(version=VERSION,source=url,archive_sha256=digest,architecture=a.architecture,
        binary_sha256=hashlib.sha256(binary).hexdigest(),license='MIT',license_source=license_url,
        purpose='Dedicated encrypted MPTCP server; legacy ss-server is retained')
    (a.output/'BUILD.json').write_text(json.dumps(metadata,indent=2)+'\n')
    print('Verified upstream server and MIT license:',target)


if __name__=='__main__':main()
