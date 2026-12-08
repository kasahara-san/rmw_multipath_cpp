#!/usr/bin/env python3
"""Fetch an official pinned release and verify its pinned SHA256 before extraction."""
import argparse,hashlib,json,pathlib,platform,subprocess,urllib.request
PIN='0.19.2'
SHA={'amd64':'96f922b31772378c6a1df962ca5243997aa7f8cf061304247b3ebb8f1a7a5447',
     'arm64':'c061e5c194b16c2f24e9c840e36a591bcf613d34497a98c150263278b1194648'}
p=argparse.ArgumentParser();p.add_argument('--directory',type=pathlib.Path,default=pathlib.Path(__file__).resolve().parents[1]/'.deps/mqvpn-release');p.add_argument('--architecture',choices=SHA,default={'x86_64':'amd64','aarch64':'arm64'}.get(platform.machine()));a=p.parse_args()
if a.architecture not in SHA:raise SystemExit('Unsupported architecture')
a.directory.mkdir(parents=True,exist_ok=True);name=f'mqvpn_{PIN}_{a.architecture}.deb';package=a.directory/name
if not package.exists():
    with urllib.request.urlopen(f'https://github.com/mp0rta/mqvpn/releases/download/v{PIN}/{name}',timeout=60) as source:package.write_bytes(source.read())
actual=hashlib.sha256(package.read_bytes()).hexdigest()
if actual!=SHA[a.architecture]:raise SystemExit('Package checksum does not match pinned official SHA256SUMS')
subprocess.run(['dpkg-deb','--extract',str(package),str(a.directory/'root')],check=True)
(a.directory/'PROVENANCE.json').write_text(json.dumps(dict(repository='https://github.com/mp0rta/mqvpn',version=PIN,commit='74e2cd09b1cc811902e795a597390ceef503ad7e',architecture=a.architecture,package=name,sha256=actual),indent=2)+'\n')
print(a.directory/'root/usr/bin/mqvpn')
