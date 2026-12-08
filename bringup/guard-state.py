#!/usr/bin/env python3
"""Validate/reconcile the private SDK build cache using contents, not mtimes."""
import argparse,hashlib,json,pathlib,platform,sys
root=pathlib.Path(__file__).resolve().parents[1];base=root/'.deps/zenoh-guard'
p=argparse.ArgumentParser();p.add_argument('--record',action='store_true');a=p.parse_args()
def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def tree():
 h=hashlib.sha256()
 for workspace in ('zenoh','zenoh-c'):
  for path in sorted((base/workspace).rglob('*')):
   if any(part in ('.git','target') for part in path.relative_to(base).parts) or not path.is_file():continue
   h.update(str(path.relative_to(base)).encode()+b'\0');h.update(bytes.fromhex(sha(path)))
 return h.hexdigest()
try:
 record=json.loads((base/'PROVENANCE.json').read_text())
 record.update(library_sha256=sha(base/'zenoh-c/target/release/libzenohc.so'),rust='1.90.0',architecture=platform.machine(),cargo_lock_sha256=sha(base/'zenoh-c/Cargo.lock'),source_tree_sha256=tree(),patch_sha256={name:sha(root/'patches'/name) for name in record['patches']},header_sha256={p.name:sha(p) for p in sorted((base/'include').glob('*.h'))})
 if not record['header_sha256']:raise RuntimeError('SDK headers absent')
 if a.record:(base/'BUILD.json').write_text(json.dumps(record,indent=2)+'\n');print('Recorded private SDK source, ABI headers and library checksums')
 else:
  if json.loads((base/'BUILD.json').read_text())!=record:raise RuntimeError('SDK source/build inputs changed')
  print('Verified existing private SDK; native RMW-only changes need no Rust rebuild')
except (OSError,ValueError,KeyError,RuntimeError) as error:
 if a.record:raise
 print('Private SDK rebuild required: '+str(error));sys.exit(1)
