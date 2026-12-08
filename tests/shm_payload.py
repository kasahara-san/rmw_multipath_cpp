#!/usr/bin/env python3
"""Prove real received large payload is SHM, rather than merely config.enabled."""
import argparse,json,pathlib,subprocess
ROOT=pathlib.Path(__file__).resolve().parents[1]
p=argparse.ArgumentParser();p.add_argument('--session',type=pathlib.Path,required=True);p.add_argument('--key',required=True);p.add_argument('--output',type=pathlib.Path,required=True);a=p.parse_args();out=ROOT/'evidence/shm-payload-build';source=out/'source';source.mkdir(parents=True,exist_ok=True)
(source/'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.16)
project(multipath_shm_payload)
set(CMAKE_CXX_STANDARD 17)
find_package(ament_cmake REQUIRED)
find_package(zenoh_cpp_vendor REQUIRED)
add_executable(shm_payload "'''+str(ROOT/'tests/shm_payload.cpp')+'''")
target_include_directories(shm_payload BEFORE PRIVATE "'''+str(ROOT/'install/rmw_multipath_cpp/include/zenohc_guard')+'''")
target_compile_definitions(shm_payload PRIVATE ZENOHCXX_ZENOHC)
target_include_directories(shm_payload PRIVATE $<TARGET_PROPERTY:zenohcxx::zenohc,INTERFACE_INCLUDE_DIRECTORIES>)
target_link_libraries(shm_payload "'''+str(ROOT/'install/rmw_multipath_cpp/lib/libzenohc.so')+'''")
''')
subprocess.run(['cmake','-S',str(source),'-B',str(out/'build')],check=True,stdout=subprocess.DEVNULL)
subprocess.run(['cmake','--build',str(out/'build'),'-j2'],check=True,stdout=subprocess.DEVNULL)
r=subprocess.run([str(out/'build/shm_payload'),str(a.session),a.key],capture_output=True,text=True,timeout=30)
lines=[l[7:] for l in r.stdout.splitlines() if l.startswith('RESULT=')]
if not lines:raise RuntimeError(r.stderr[-1200:])
report=json.loads(lines[-1]);report['scope']='Actual SDK Sample.payload.as_shm() on existing private local large ROS stream; no extra ROS topic or service.';report['key']=a.key
print(json.dumps(report));a.output.parent.mkdir(parents=True,exist_ok=True);a.output.write_text(json.dumps(report,indent=2)+'\n');raise SystemExit(r.returncode)
