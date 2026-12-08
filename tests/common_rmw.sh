#!/usr/bin/env bash
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source_dir="$project/.deps/rmw_implementation"
output="$project/evidence/rmw-common"
source_package="$source_dir/test_rmw_implementation"
mkdir -p "$output"
pin=a0f867e8787cc522300e6971013c423ca59c0059
if [[ ! -d "$source_dir/.git" ]]; then
  git clone --branch humble https://github.com/ros2/rmw_implementation.git "$source_dir"
  git -C "$source_dir" checkout --detach "$pin"
fi
[[ $(git -C "$source_dir" rev-parse HEAD) == "$pin" ]] || { echo "Expected official Humble test sources at $pin" >&2; exit 1; }
[[ -z $(git -C "$source_dir" status --porcelain) ]] || { echo 'Official test checkout has local changes' >&2; exit 1; }
if [[ ${MULTIPATH_COMMON_HEADER_CONTRACT:-0} == 1 ]]; then
  source_package=$(python3 "$project/tests/common_header_contract.py")
  output="$project/evidence/rmw-common-header-contract"
fi
set +u
source /opt/ros/humble/setup.bash
source "$project/install/setup.bash"
set -u
export RMW_IMPLEMENTATIONS=rmw_multipath_cpp RMW_IMPLEMENTATION=rmw_multipath_cpp
cmake -S "$source_package" -B "$output/build" -DBUILD_TESTING=ON -DRMW_IMPLEMENTATION=rmw_multipath_cpp > "$output/build.log" 2>&1
cmake --build "$output/build" -j2 >> "$output/build.log" 2>&1
# A private router prevents unrelated live graph entities from contaminating API tests.
export MULTIPATH_COMMON_TEST_OUTPUT="$output"
python3 - <<'PY'
import json,os,pathlib,signal,socket,subprocess,time
out=pathlib.Path(os.environ['MULTIPATH_COMMON_TEST_OUTPUT']);env=dict(os.environ)
with socket.socket() as sock:
 sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
base=dict(mode='router',listen=dict(endpoints=[f'tcp/127.0.0.1:{port}']),scouting=dict(multicast=dict(enabled=False),gossip=dict(enabled=False)))
(out/'router.json').write_text(json.dumps(base))
(out/'session.json').write_text(json.dumps(dict(mode='client',connect=dict(endpoints=[f'tcp/127.0.0.1:{port}']),listen=dict(endpoints=[]),scouting=base['scouting'])))
for key in ('RMW_MULTIPATH_POLICY_FILE','RMW_MULTIPATH_TELEMETRY_SOCKET','ZENOH_CONFIG_OVERRIDE'):env.pop(key,None)
env.update(ROS_DOMAIN_ID='197',ZENOH_ROUTER_CHECK_ATTEMPTS='-1',ZENOH_ROUTER_CONFIG_URI=str(out/'router.json'),ZENOH_SESSION_CONFIG_URI=str(out/'session.json'))
log=(out/'router.log').open('w');router=subprocess.Popen(['ros2','run','rmw_multipath_cpp','rmw_zenohd_core'],env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
try:
 deadline=time.monotonic()+10
 while time.monotonic()<deadline:
  if router.poll() is not None: raise RuntimeError(f'private Router exited with {router.returncode}; see {out / "router.log"}')
  with socket.socket() as probe:
   probe.settimeout(.1)
   if probe.connect_ex(('127.0.0.1',port)) == 0: break
  time.sleep(.05)
 else: raise RuntimeError('private Router did not start within 10 seconds')
 result=subprocess.run(['ctest','--test-dir',str(out/'build'),'-R','^test_.*__rmw_multipath_cpp$','--output-on-failure','-j1'],env=env)
finally:
 os.killpg(router.pid,signal.SIGINT)
 try:router.wait(timeout=5)
 except subprocess.TimeoutExpired:os.killpg(router.pid,signal.SIGKILL);router.wait()
 log.close()
raise SystemExit(result.returncode)
PY
