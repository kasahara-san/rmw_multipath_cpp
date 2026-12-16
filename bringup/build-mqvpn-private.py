#!/usr/bin/env python3
"""Build the pinned private MQVPN/XQUIC pair; never replace system binaries.

The source directory is dedicated to this builder. Existing unrelated trees
are refused. Runtime installation into OMR is a separate privileged operation.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess

ROOT=Path(__file__).resolve().parents[1]
PIN='74e2cd09b1cc811902e795a597390ceef503ad7e'
XQUIC='1e117b540cd78914ea8216ebc7653bf04fc3f01f'
BORINGSSL='d3bf4795ad5b79d646cddf2fec687da5b9b502db'


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--directory',type=Path,default=ROOT/'.deps/mqvpn-private-build')
    p.add_argument('--jobs',type=int,default=2)
    p.add_argument('--source-cache',type=Path,help='optional complete pinned source cache; cloned read-only')
    p.add_argument('--sanitize',action='store_true')
    p.add_argument('--test',action='store_true')
    a=p.parse_args()
    if not 1<=a.jobs<=32:raise ValueError('jobs must be between 1 and 32')
    source=a.directory.resolve()
    def run(argv,cwd=None,env=None):
        subprocess.run([str(x) for x in argv],cwd=cwd,env=env,check=True)
    def commit(directory):
        return subprocess.check_output(['git','rev-parse','HEAD'],cwd=directory,text=True).strip()
    def clone_cache(cache,destination,revision):
        run(['git','clone','--shared',cache,destination])
        run(['git','checkout','--detach',revision],destination)
        entries=subprocess.check_output(['git','ls-tree','-rz','HEAD'],cwd=destination).split(b'\0')
        for entry in entries:
            if entry.startswith(b'160000 '):
                header,name=entry.split(b'\t',1);name=name.decode()
                clone_cache(cache/name,destination/name,header.split()[2].decode())
    stamp=source/'.multipath-source.json'
    patches={n:hashlib.sha256((ROOT/'patches'/n).read_bytes()).hexdigest()
             for n in ('mqvpn-omr-qos-paths.patch','mqvpn-linux-reconnect-recovery.patch','mqvpn-linux-dynamic-admission.patch','mqvpn-stream-unsent-bound.patch','mqvpn-lane-cc.patch','mqvpn-tcp-lane-window.patch','mqvpn-stream-linger-sched.patch','mqvpn-transport-class-dscp.patch','mqvpn-relay-budget-test-warmup.patch','xquic-omr-qos.patch','xquic-lane-cc.patch','xquic-class-loss-state.patch','xquic-stream-linger-sched.patch','xquic-lane-undo-scope.patch','xquic-rfc9002-min-window.patch','xquic-cubic-tcp-friendly-alpha.patch','xquic-stream-unsent-window.patch')}
    expected=dict(base=PIN,xquic=XQUIC,boringssl=BORINGSSL,patches=patches)
    if source.exists():
        if not stamp.exists() or json.loads(stamp.read_text())!=expected:
            raise FileExistsError('use a fresh dedicated source directory for this patch set')
    else:
        source.parent.mkdir(parents=True,exist_ok=True)
        if a.source_cache:clone_cache(a.source_cache.resolve(),source,PIN)
        else:
            run(['git','clone','https://github.com/mp0rta/mqvpn',source])
            run(['git','checkout','--detach',PIN],source)
            run(['git','submodule','update','--init','--recursive'],source)
        xqc=source/'third_party/xquic'
        if commit(source)!=PIN or commit(xqc)!=XQUIC or commit(xqc/'third_party/boringssl')!=BORINGSSL:
            raise RuntimeError('pinned dependency checkout does not match')
        run(['git','apply','--check',ROOT/'patches/mqvpn-omr-qos-paths.patch'],source)
        run(['git','apply',ROOT/'patches/mqvpn-omr-qos-paths.patch'],source)
        run(['git','apply','--check',ROOT/'patches/mqvpn-linux-reconnect-recovery.patch'],source)
        run(['git','apply',ROOT/'patches/mqvpn-linux-reconnect-recovery.patch'],source)
        run(['git','apply','--check',ROOT/'patches/mqvpn-linux-dynamic-admission.patch'],source)
        run(['git','apply',ROOT/'patches/mqvpn-linux-dynamic-admission.patch'],source)
        run(['git','apply','--check',ROOT/'patches/mqvpn-stream-unsent-bound.patch'],source)
        run(['git','apply',ROOT/'patches/mqvpn-stream-unsent-bound.patch'],source)
        run(['git','apply','--check',ROOT/'patches/mqvpn-lane-cc.patch'],source)
        run(['git','apply',ROOT/'patches/mqvpn-lane-cc.patch'],source)
        run(['git','apply','--check',ROOT/'patches/mqvpn-tcp-lane-window.patch'],source)
        run(['git','apply',ROOT/'patches/mqvpn-tcp-lane-window.patch'],source)
        run(['git','apply','--check',ROOT/'patches/mqvpn-stream-linger-sched.patch'],source)
        run(['git','apply',ROOT/'patches/mqvpn-stream-linger-sched.patch'],source)
        run(['git','apply','--check',ROOT/'patches/mqvpn-transport-class-dscp.patch'],source)
        run(['git','apply',ROOT/'patches/mqvpn-transport-class-dscp.patch'],source)
        run(['git','apply','--check',ROOT/'patches/mqvpn-relay-budget-test-warmup.patch'],source)
        run(['git','apply',ROOT/'patches/mqvpn-relay-budget-test-warmup.patch'],source)
        run(['git','apply','--check',ROOT/'patches/xquic-omr-qos.patch'],xqc)
        run(['git','apply',ROOT/'patches/xquic-omr-qos.patch'],xqc)
        run(['git','apply','--check',ROOT/'patches/xquic-lane-cc.patch'],xqc)
        run(['git','apply',ROOT/'patches/xquic-lane-cc.patch'],xqc)
        run(['git','apply','--check',ROOT/'patches/xquic-class-loss-state.patch'],xqc)
        run(['git','apply',ROOT/'patches/xquic-class-loss-state.patch'],xqc)
        run(['git','apply','--check',ROOT/'patches/xquic-stream-linger-sched.patch'],xqc)
        run(['git','apply',ROOT/'patches/xquic-stream-linger-sched.patch'],xqc)
        run(['git','apply','--check',ROOT/'patches/xquic-lane-undo-scope.patch'],xqc)
        run(['git','apply',ROOT/'patches/xquic-lane-undo-scope.patch'],xqc)
        run(['git','apply','--check',ROOT/'patches/xquic-rfc9002-min-window.patch'],xqc)
        run(['git','apply',ROOT/'patches/xquic-rfc9002-min-window.patch'],xqc)
        run(['git','apply','--check',ROOT/'patches/xquic-cubic-tcp-friendly-alpha.patch'],xqc)
        run(['git','apply',ROOT/'patches/xquic-cubic-tcp-friendly-alpha.patch'],xqc)
        run(['git','apply','--check',ROOT/'patches/xquic-stream-unsent-window.patch'],xqc)
        run(['git','apply',ROOT/'patches/xquic-stream-unsent-window.patch'],xqc)
        stamp.write_text(json.dumps(expected,indent=2)+'\n')
    xqc=source/'third_party/xquic';ssl=xqc/'third_party/boringssl'
    run(['cmake','-S',ssl,'-B',ssl/'build','-DCMAKE_BUILD_TYPE=Debug',
         '-DBUILD_SHARED_LIBS=OFF','-DCMAKE_POSITION_INDEPENDENT_CODE=ON'])
    run(['cmake','--build',ssl/'build','--target','ssl','crypto','-j',a.jobs])
    build=source/('build-multipath-asan' if a.sanitize else 'build-multipath')
    xbuild=xqc/('build/multipath-asan' if a.sanitize else 'build/multipath')
    flags=['-DGCOV=OFF','-DCMAKE_BUILD_TYPE=Debug','-DXQC_ENABLE_BBR2=ON',
           '-DXQC_ENABLE_COPA=ON','-DXQC_ENABLE_RENO=ON','-DXQC_ENABLE_UNLIMITED=ON',
           '-DXQC_ENABLE_FEC=ON','-DXQC_ENABLE_XOR=ON',
           '-DSSL_TYPE=boringssl','-DSSL_PATH='+str(ssl),
           '-DSSL_INC_PATH='+str(ssl/'include'),
           '-DSSL_LIB_PATH='+str(ssl/'build/libssl.a')+';'+str(ssl/'build/libcrypto.a')]
    # clang14 ASan on this Linux host needs non-PIE executables. This affects
    # only this isolated sanitizer build; ordinary runtime builds keep PIE.
    env=dict(os.environ)
    if a.sanitize:
        env.update(CC='clang',CXX='clang++')
        flags+=['-DCMAKE_C_FLAGS=-Wno-unknown-warning-option -fsanitize=address,undefined -fno-omit-frame-pointer',
                '-DCMAKE_SHARED_LINKER_FLAGS=-fsanitize=address,undefined',
                '-DCMAKE_EXE_LINKER_FLAGS=-fsanitize=address,undefined -no-pie']
    run(['cmake','-S',xqc,'-B',xbuild,*flags],env=env)
    run(['cmake','--build',xbuild,'--target','xquic','xquic-static','-j',a.jobs],env=env)
    run(['cmake','-S',source,'-B',build,'-DCMAKE_BUILD_TYPE=Debug',
         '-DXQUIC_BUILD_DIR='+str(xbuild),'-DMQVPN_ENABLE_HYBRID_TCP_LANE=ON',
         '-DENABLE_SANITIZERS='+('ON' if a.sanitize else 'OFF'),
         *(['-DCMAKE_EXE_LINKER_FLAGS=-no-pie'] if a.sanitize else [])],env=env)
    run(['cmake','--build',build,'-j',a.jobs],env=env)
    run(['bash',source/'scripts/lint/check_sansio_core.sh',build],source)
    if a.test:run(['ctest','--test-dir',build,'--output-on-failure'],source)
    binary=build/'mqvpn'
    (build/'MULTIPATH_BUILD.json').write_text(json.dumps(dict(expected,
        private_extension='omr-qos-paths-1',binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        sanitize=a.sanitize,test_run=a.test,limitations=[
        'Requires matched private XQUIC ABI; never install over system XQUIC.',
        'DscpPriority requires UdpGso=false on both peers.',
        'No new QUIC wire frames or path scheduler; LaneCongestionControl runs the configured loss-based CC per classified stream and path.',
        'RFC9218 Priority header is sent for classified CONNECT streams.']),indent=2)+'\n')
    print(binary)


if __name__=='__main__':main()
