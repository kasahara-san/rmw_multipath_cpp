#!/usr/bin/env python3
"""Record actual private SDK/native library and checked generator provenance."""
import ctypes,hashlib,json,pathlib,platform,subprocess,time
root=pathlib.Path(__file__).resolve().parents[1]
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
record=json.loads((root/'.deps/zenoh-guard/BUILD.json').read_text())
sdk=root/'install/rmw_multipath_cpp/lib/libzenohc.so';native=root/'install/rmw_multipath_cpp/lib/librmw_multipath_cpp.so'
assert sha(sdk)==record['library_sha256'],'installed SDK differs from build record'
lib=ctypes.CDLL(str(native));lib.rmw_get_implementation_identifier.restype=ctypes.c_char_p
identifier=lib.rmw_get_implementation_identifier().decode();assert identifier=='rmw_multipath_cpp'
record.update(observed_at=time.time(),architecture=platform.machine(),installed_sdk_sha256=sha(sdk),native_library_sha256=sha(native),implementation_identifier=identifier,
 native_sources={str(p.relative_to(root)):sha(p) for p in sorted((root/'ros2_ws/src/rmw_multipath_cpp').rglob('*')) if p.is_file() and '__pycache__' not in p.parts},
 ldd=subprocess.check_output(['ldd',str(native)],text=True))
for name in ('rmw_zenoh','zenoh-strict','zenoh-c-strict'):
 directory=root/'.deps'/name
 assert not subprocess.check_output(['git','-C',str(directory),'status','--porcelain'],text=True),'upstream checkout modified'
record['status']='PASS'
out=root/'evidence/native-guard-provenance.json';out.parent.mkdir(exist_ok=True);out.write_text(json.dumps(record,indent=2)+'\n');print(platform.machine(),identifier,'guard',record['guard_version'],'actual installed SDK/native provenance PASS')
