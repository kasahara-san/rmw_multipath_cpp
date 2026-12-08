#!/usr/bin/env python3
"""Install only a pinned project-local Rust toolchain; no shell/default changes."""
import hashlib,os,pathlib,platform,subprocess,urllib.request
ROOT=pathlib.Path(__file__).resolve().parents[1];base=ROOT/'.deps/rust-toolchain';base.mkdir(parents=True,exist_ok=True)
sha={'x86_64':'20a06e644b0d9bd2fbdbfd52d42540bdde820ea7df86e92e533c073da0cdd43c','aarch64':'e3853c5a252fca15252d07cb23a1bdd9377a8c6f3efa01531109281ae47f841c'}
arch=platform.machine()
if arch not in sha:raise SystemExit('Rust bootstrap supports x86_64/aarch64 Linux')
env=dict(os.environ,RUSTUP_HOME=str(base/'rustup'),CARGO_HOME=str(base/'cargo'))
compiler=base/'rustup/toolchains'/('1.90.0-'+arch+'-unknown-linux-gnu')/'bin/rustc'
if compiler.exists():print(compiler);raise SystemExit(0)
url='https://static.rust-lang.org/rustup/archive/1.28.2/'+arch+'-unknown-linux-gnu/rustup-init'
path=base/'rustup-init';data=urllib.request.urlopen(url,timeout=60).read()
if hashlib.sha256(data).hexdigest()!=sha[arch]:raise SystemExit('Pinned rustup-init SHA256 mismatch')
path.write_bytes(data);path.chmod(0o755)
subprocess.run([str(path),'-y','--no-modify-path','--profile','minimal','--default-toolchain','1.90.0'],env=env,check=True)
print(compiler)
