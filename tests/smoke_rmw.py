#!/usr/bin/env python3
"""Independent C++/Python/CLI/RPC/QoS integration checks over real Zenoh sockets."""
import ctypes
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT/'evidence/native-smoke'


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    children = []
    logs = []
    checks = []
    def spawn(name, command, env):
        stream = (OUT/(name+'.log')).open('w')
        logs.append(stream)
        process = subprocess.Popen(command, env=env, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        children.append(process)
        return process
    try:
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        router_config = {'mode':'router', 'listen':{'endpoints':[f'tcp/127.0.0.1:{port}']},
                         'scouting':{'multicast':{'enabled':False},'gossip':{'enabled':False}}}
        (OUT/'router.json').write_text(json.dumps(router_config))
        env = dict(os.environ, RMW_IMPLEMENTATION='rmw_multipath_cpp',
                   ZENOH_ROUTER_CHECK_ATTEMPTS='-1', PYTHONUNBUFFERED='1')
        env.pop('ZENOH_CONFIG_OVERRIDE',None)
        env['ZENOH_ROUTER_CONFIG_URI'] = str(OUT/'router.json')
        # This test supplies an isolated, ephemeral Router configuration
        # directly.  The public rmw_zenohd launcher intentionally requires the
        # single user JSON5 and applies OMR state, so use its packaged core for
        # this private RMW smoke fixture.
        router = spawn('router', ['ros2','run','rmw_multipath_cpp','rmw_zenohd_core'], env)
        deadline = time.monotonic()+8
        while True:
            try:
                with socket.create_connection(('127.0.0.1',port),timeout=.2):break
            except OSError:
                if time.monotonic()>deadline or router.poll() is not None:raise RuntimeError('router did not listen')
                time.sleep(.1)
        session = {'mode':'client','connect':{'endpoints':[f'tcp/127.0.0.1:{port}']},
                   'listen':{'endpoints':[]},'scouting':{'multicast':{'enabled':False},'gossip':{'enabled':False}}}
        (OUT/'session.json').write_text(json.dumps(session))
        env['ZENOH_SESSION_CONFIG_URI'] = str(OUT/'session.json')
        def role_env(local):
            native = {'schema_version':1,'domain_map':[{'local':local,'logical':987}],
                      'publishers':[{'name_regex':'/multipath_test/.*','priority':2,'express':True}],
                      'queries':[{'name_regex':'/multipath_test/.*','priority':1,'express':True,'timeout_ms':10000}]}
            path = OUT/f'native-{local}.json';path.write_text(json.dumps(native))
            return dict(env,ROS_DOMAIN_ID=str(local),RMW_MULTIPATH_POLICY_FILE=str(path))
        a,b = role_env(191),role_env(192)
        # Humble action-list always uses the per-domain CLI daemon. Discard
        # a daemon left on this test domain by an earlier private router.
        subprocess.run(['ros2','daemon','stop'],env=b,capture_output=True,timeout=8)
        lib = ctypes.CDLL(str(ROOT/'install/rmw_multipath_cpp/lib/librmw_multipath_cpp.so'))
        lib.rmw_get_implementation_identifier.restype=ctypes.c_char_p
        assert lib.rmw_get_implementation_identifier().decode() == 'rmw_multipath_cpp'
        checks.append({'name':'independent_identifier','status':'PASS'})
        cpp=spawn('cpp-talker',['ros2','run','demo_nodes_cpp','talker'],a)
        listener=spawn('python-listener',[sys.executable,str(ROOT/'tests/rmw_peer.py'),'listen','--output',str(OUT/'python-listener.json')],b)
        assert listener.wait(timeout=18)==0
        checks.append({'name':'cpp_to_python_cross_logical_domain','status':'PASS'})
        for name,cmd in [('topic-list',['ros2','topic','list','--no-daemon','--spin-time','2']),
                         ('topic-echo',['ros2','topic','echo','/chatter','std_msgs/msg/String','--once'])]:
            result = subprocess.run(cmd,env=b,text=True,capture_output=True,timeout=12)
            (OUT/(name+'.log')).write_text(result.stdout+result.stderr)
            assert result.returncode==0 and ('/chatter' in result.stdout if name=='topic-list' else 'Hello World' in result.stdout), f'{name} exit={result.returncode}, router_exit={router.poll()}: '+result.stdout+result.stderr
            checks.append({'name':name,'status':'PASS'})
        os.killpg(cpp.pid,signal.SIGINT);cpp.wait(timeout=8)
        listener=spawn('cpp-listener',['ros2','run','demo_nodes_cpp','listener'],b)
        pub=spawn('python-publisher',[sys.executable,str(ROOT/'tests/rmw_peer.py'),'publish','--output',str(OUT/'python-publisher.json')],a)
        time.sleep(3)
        assert 'multipath-python-' in (OUT/'cpp-listener.log').read_text()
        checks.append({'name':'python_to_cpp','status':'PASS'})
        os.killpg(listener.pid,signal.SIGINT);listener.wait(timeout=8)
        server=spawn('rpc-server',[sys.executable,str(ROOT/'tests/rmw_peer.py'),'server','--output',str(OUT/'server.json')],a)
        time.sleep(1)
        client=spawn('rpc-client',[sys.executable,str(ROOT/'tests/rmw_peer.py'),'client','--output',str(OUT/'client.json')],b)
        assert client.wait(timeout=35)==0, (OUT/'client.json').read_text() if (OUT/'client.json').exists() else 'client failed'
        checks.append({'name':'service_action_feedback_status_cancel_result_and_qos','status':'PASS','detail':json.loads((OUT/'client.json').read_text())})
        for name,cmd,needle in [
            ('service-list',['ros2','service','list','--no-daemon','--spin-time','2'],'/multipath_test/add'),
            ('action-list',['ros2','action','list'],'/multipath_test/fibonacci'),
            ('parameter',['ros2','param','get','--no-daemon','/multipath_test_server','answer'],'42'),
            ('action-send-goal',['ros2','action','send_goal','/multipath_test/fibonacci','example_interfaces/action/Fibonacci','{order: 3}','--feedback'],'SUCCEEDED'),
        ]:
            result=subprocess.run(cmd,env=b,text=True,capture_output=True,timeout=15)
            (OUT/(name+'.log')).write_text(result.stdout+result.stderr)
            assert result.returncode==0 and needle in result.stdout, name+': '+result.stdout+result.stderr
            checks.append({'name':name,'status':'PASS'})
        result={'status':'PASS','scope':'single-PC real Zenoh router; different ROS domains mapped to one logical domain; no physical robot commands','checks':checks}
    except Exception as e:
        result={'status':'FAIL','error':str(e),'checks':checks}
    finally:
        if 'b' in locals():
            # Humble's action-list verb has no --no-daemon option; stop only
            # the CLI daemon on this test's isolated domain after using it.
            try:subprocess.run(['ros2','daemon','stop'],env=b,capture_output=True,timeout=5)
            except subprocess.TimeoutExpired:pass
        for process in children:
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGINT)
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid,signal.SIGKILL);process.wait()
        for stream in logs:stream.close()
    (OUT/'report.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
    return 0 if result['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
