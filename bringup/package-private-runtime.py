#!/usr/bin/env python3
"""Package a native built ELF and its glibc dependencies into a private prefix.

Used on a matching CPU host before copying into musl-based OMR. No target
system library or executable is replaced. The result is an installation input,
not an assertion that its functionality has been verified inside OMR.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--program',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--source',type=Path)
    args=parser.parse_args()
    program=args.program.resolve();output=args.output.resolve()
    if output.exists():raise FileExistsError('refusing to replace an existing runtime directory')
    elf=subprocess.check_output(['readelf','-lW',str(program)],text=True)
    match=re.search(r'Requesting program interpreter:\s*([^\]]+)\]',elf)
    if not match:raise ValueError('program must be a native dynamically linked ELF')
    loader=Path(match.group(1))
    libraries={}
    deps=subprocess.check_output(['ldd',str(program)],text=True)
    if 'not found' in deps:raise RuntimeError('an ELF dependency is missing')
    for line in deps.splitlines():
        match=re.search(r'(?:=>\s*)?(/[^\s]+)\s+\(',line)
        if match:
            path=Path(match.group(1))
            if path.resolve()!=loader.resolve():libraries[path.name]=path
    # glibc can dlopen libgcc for cancellation/unwinding even when it is not
    # a direct ELF dependency. Never fall back to the guest's musl build.
    gcc=subprocess.check_output(['gcc','-print-file-name=libgcc_s.so.1'],text=True).strip()
    if not Path(gcc).is_absolute():raise RuntimeError('native libgcc runtime was not resolved')
    libraries['libgcc_s.so.1']=Path(gcc)
    output.mkdir(parents=True,mode=0o755);(output/'lib').mkdir()
    shutil.copyfile(program,output/'program');(output/'program').chmod(0o755)
    shutil.copyfile(loader,output/'ld.so');(output/'ld.so').chmod(0o755)
    manifest={'program_sha256':hashlib.sha256(program.read_bytes()).hexdigest(),'libraries':{}}
    for name,path in libraries.items():
        shutil.copyfile(path,output/'lib'/name)
        manifest['libraries'][name]=hashlib.sha256(path.read_bytes()).hexdigest()
    (output/'launch').write_text('''#!/bin/sh
set -eu
prefix=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
# procd's optional musl libsetlbf must never enter this glibc process.
unset LD_PRELOAD LD_AUDIT LD_LIBRARY_PATH
exec "$prefix/ld.so" --library-path "$prefix/lib" "$prefix/program" "$@"
''')
    (output/'launch').chmod(0o755)
    notices=output/'licenses';notices.mkdir()
    for package in ('libc6','libgcc-s1','libstdc++6','libevent-2.1-7',
                    'libevent-core-2.1-7','libdaemon0','avahi-autoipd'):
        path=Path('/usr/share/doc')/package/'copyright'
        if path.exists():shutil.copyfile(path,notices/(package+'.copyright'))
    if args.source:
        for component,relative in [('mqvpn','.'),('xquic','third_party/xquic'),
                ('boringssl','third_party/xquic/third_party/boringssl'),
                ('lwip','third_party/lwip'),('yyjson','third_party/yyjson')]:
            directory=args.source/relative
            for path in directory.glob('*'):
                if path.is_file() and path.name in ('LICENSE','LICENSE.txt','COPYING','NOTICE'):
                    shutil.copyfile(path,notices/(component+'-'+path.name))
    (output/'RUNTIME.json').write_text(json.dumps(manifest,indent=2)+'\n')
    print(output)


if __name__=='__main__':main()
