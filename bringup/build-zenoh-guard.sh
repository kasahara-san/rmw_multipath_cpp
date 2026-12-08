#!/usr/bin/env bash
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
python3 "$project/bringup/bootstrap-rust.py"
python3 "$project/bringup/prepare-zenoh-guard.py"
export RUSTUP_HOME="$project/.deps/rust-toolchain/rustup"
export CARGO_HOME="$project/.deps/rust-toolchain/cargo"
export CARGO_BUILD_JOBS=${CARGO_BUILD_JOBS:-2}
if python3 "$project/bringup/guard-state.py"; then exit 0; fi
"$CARGO_HOME/bin/cargo" build --locked --manifest-path "$project/.deps/zenoh-guard/zenoh-c/Cargo.toml" --release --features unstable,shared-memory
# Cargo's build script supplies platform-correct C opaque type layouts. Keep
# those together with the exact source headers used to build this private SDK.
python3 - "$project" <<'PY'
import pathlib,shutil,sys,json,hashlib
root=pathlib.Path(sys.argv[1]);base=root/'.deps/zenoh-guard';source=base/'zenoh-c';headers=base/'include';headers.mkdir(exist_ok=True)
for p in (source/'include').glob('*.h'):shutil.copy2(p,headers/p.name)
for pattern in ('zenoh_opaque.h','zenoh_configure.h'):
 if (headers/pattern).exists():continue
 matches=list((source/'target/release').rglob(pattern))
 if not matches:raise RuntimeError('Generated SDK header is missing: '+pattern)
 p=max(matches,key=lambda p:p.stat().st_mtime);shutil.copy2(p,headers/p.name)
lib=source/'target/release/libzenohc.so';record=json.loads((base/'PROVENANCE.json').read_text());record['library_sha256']=hashlib.sha256(lib.read_bytes()).hexdigest();record['rust']='1.90.0';record['cargo_lock_sha256']=hashlib.sha256((source/'Cargo.lock').read_bytes()).hexdigest()
(base/'BUILD.json').write_text(json.dumps(record,indent=2)+'\n')
shutil.copy2(source/'Cargo.lock',root/'patches/zenoh-guard.Cargo.lock')
print('Private SDK and generated ABI headers:',base)
PY

python3 "$project/bringup/guard-state.py" --record
