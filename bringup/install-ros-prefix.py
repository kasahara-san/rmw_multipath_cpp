#!/usr/bin/env python3
"""Register this RMW in a normal ROS prefix, with an immutable private SDK.

Only this package's names are installed. Existing vendor/system Zenoh libraries
and the default RMW selection are never changed. Symlinks switch atomically;
mapped executables/libraries retain their previous immutable version.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--install', required=True, type=Path,
                        help='colcon install prefix containing rmw_multipath_cpp')
    parser.add_argument('--ros-prefix', type=Path, default=Path('/opt/ros/humble'))
    parser.add_argument('--restore', type=Path, help='restore symlinks from a previous receipt')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError('initial ROS-prefix installation requires an administrator')
    prefix = args.ros_prefix.resolve()
    if not (prefix/'setup.bash').is_file():
        raise ValueError('not a ROS installation prefix')
    receipts = prefix/'share/rmw_multipath_installations'
    receipts.mkdir(exist_ok=True)

    def switch(target, value):
        temporary = target.with_name(target.name+'.multipath-new')
        if temporary.is_symlink():
            temporary.unlink()
        temporary.symlink_to(value)
        os.replace(temporary, target)

    if args.restore:
        receipt = json.loads(args.restore.read_text())
        for item in reversed(receipt['links']):
            target = prefix/item['path']
            if not target.is_symlink() or os.readlink(target) != item['installed']:
                raise RuntimeError('installation changed since this receipt: '+str(target))
        for item in reversed(receipt['links']):
            target = prefix/item['path']
            if item['previous'] is None:
                target.unlink()
            else:
                switch(target, item['previous'])
        print('Restored this RMW registration; immutable versions retained for running nodes.')
        return

    source = args.install.resolve()/'rmw_multipath_cpp'
    if not (source/'lib/librmw_multipath_cpp.so').is_file():
        raise ValueError('build this RMW before installation')
    digest = hashlib.sha256()
    for path in sorted(source.rglob('*')):
        if path.is_file():
            digest.update(str(path.relative_to(source)).encode())
            digest.update(path.read_bytes())
    version = digest.hexdigest()[:24]
    versions = prefix/'lib/rmw_multipath_vendor'
    versions.mkdir(exist_ok=True)
    final = versions/version
    if not final.exists():
        staging = Path(tempfile.mkdtemp(prefix='.staging-', dir=versions))
        try:
            shutil.copytree(source, staging/'package')
            staging.chmod(0o755)
            package = staging/'package'
            # Force DT_RPATH so an unrelated overlay's libzenohc cannot replace
            # this ABI-matched private SDK. Keep all other ROS dependencies.
            runpath = str(final/'package/lib')+':'+str(prefix/'lib')
            for path in (package/'lib').rglob('*'):
                if path.is_file() and path.read_bytes()[:4] == b'\x7fELF':
                    subprocess.run(['patchelf', '--force-rpath', '--set-rpath',
                                    runpath, str(path)], check=True)
            os.rename(staging, final)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    package = final/'package'
    mappings = {
        Path('lib/librmw_multipath_cpp.so'): package/'lib/librmw_multipath_cpp.so',
        Path('lib/rmw_multipath_cpp'): package/'lib/rmw_multipath_cpp',
        Path('share/rmw_multipath_cpp'): package/'share/rmw_multipath_cpp',
    }
    for resource in (package/'share/ament_index/resource_index').glob('*/rmw_multipath_cpp'):
        mappings[resource.relative_to(package)] = resource
    if (package/'include/rmw_multipath_cpp').exists():
        mappings[Path('include/rmw_multipath_cpp')] = package/'include/rmw_multipath_cpp'
    links = []
    # Validate the entire transaction before the first visible mutation.
    for relative, destination in mappings.items():
        target = prefix/relative
        if target.exists() and not target.is_symlink():
            raise FileExistsError('refusing to replace an unmanaged file: '+str(target))
        previous = os.readlink(target) if target.is_symlink() else None
        if previous is not None and str(versions) not in previous:
            raise FileExistsError('refusing to replace an unmanaged symlink: '+str(target))
        links.append(dict(path=str(relative), previous=previous, installed=str(destination)))
    applied = []
    try:
        for item in links:
            target = prefix/item['path']
            target.parent.mkdir(parents=True, exist_ok=True)
            switch(target, item['installed'])
            applied.append(item)
    except BaseException:
        for item in reversed(applied):
            target = prefix/item['path']
            if item['previous'] is None:
                target.unlink()
            else:
                switch(target, item['previous'])
        raise
    receipt = receipts/(version+'.json')
    if not receipt.exists():
        receipt.write_text(json.dumps(dict(version=version, links=links), indent=2)+'\n')
    print(json.dumps(dict(version=version, receipt=str(receipt),
                         prefix=str(prefix), default_rmw_changed=False)))


if __name__ == '__main__':
    main()
