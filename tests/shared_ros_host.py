#!/usr/bin/env python3
"""Ordinary-user fixture for isolated ROS graphs on an actual second host."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]


def main():
    p=argparse.ArgumentParser();p.add_argument('--directory',required=True,type=Path)
    p.add_argument('--site',required=True);p.add_argument('--port',required=True,type=int)
    a=p.parse_args()
    if not os.geteuid():raise PermissionError('ROS fixtures must use the ordinary ROS user')
    a.directory.mkdir(parents=True,mode=0o700,exist_ok=True)
    env={k:v for k,v in os.environ.items() if not k.startswith(('RMW_','ZENOH_','ROS_DOMAIN_ID','CYCLONEDDS_'))}
    env.update(RMW_IMPLEMENTATION='rmw_multipath_cpp',XDG_CONFIG_HOME=str(a.directory/'config'),
               XDG_RUNTIME_DIR=str(a.directory/'run'))
    children=[];streams=[]
    def spawn(name,argv,environment):
        f=(a.directory/(name+'.log')).open('w');streams.append(f)
        child=subprocess.Popen(argv,env=environment,stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
        children.append(child);return child
    def stop(*_):raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,stop)
    try:
        manager=spawn('manager',[sys.executable,'-m','multipath','start',
            '--policy',str(a.directory/'config/rmw_multipath/config.yaml'),'--site',a.site,
            '--state',str(a.directory/'state'),'--port',str(a.port)],
            dict(env,PYTHONPATH=str(ROOT/'control')+':'+env.get('PYTHONPATH','')))
        deadline=time.monotonic()+20
        while not (a.directory/'run/rmw_multipath/default.json').exists():
            assert manager.poll() is None,'remote manager exited'
            assert time.monotonic()<deadline,'remote standard publication did not appear'
            time.sleep(.1)
        server=spawn('server',[sys.executable,str(ROOT/'tests/rmw_peer.py'),'server',
            '--output',str(a.directory/'server.json')],env)
        (a.directory/'ready').write_text(str(os.getpid()))
        deadline=time.monotonic()+100
        while not (a.directory/'stop').exists() and time.monotonic()<deadline:
            assert manager.poll() is None and server.poll() is None,'remote fixture child exited'
            time.sleep(.2)
    except KeyboardInterrupt:pass
    finally:
        for child in reversed(children):
            if child.poll() is None:
                os.killpg(child.pid,signal.SIGINT)
                try:child.wait(timeout=6)
                except subprocess.TimeoutExpired:os.killpg(child.pid,signal.SIGKILL);child.wait()
        for f in streams:f.close()


if __name__=='__main__':main()
