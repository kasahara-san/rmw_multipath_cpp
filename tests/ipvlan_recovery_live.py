#!/usr/bin/env python3
"""Real IPv4LL/Avahi/IPVLAN recovery on two isolated veth wires.

No physical NIC, host NetworkManager, production VPN or ROS node is changed.
This exercises the namespace lease repair, not MQVPN's path lifecycle.
"""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'control'))
from multipath.server_l2 import ServerLinks


def run(argv, **kwargs):
    return subprocess.run(argv, capture_output=True, text=True, check=True, timeout=8, **kwargs)


def main():
    p = argparse.ArgumentParser(); p.add_argument('--output', required=True, type=Path)
    args = p.parse_args()
    if os.geteuid():
        raise PermissionError('isolated namespace test requires root')
    out = args.output.resolve(); out.mkdir(parents=True, exist_ok=True, mode=0o700)
    initial_defaults = run(['ip', '-j', 'route', 'show', 'default']).stdout
    stamp = str(os.getpid())[-6:]
    names = {name: 'mpli'+stamp+name for name in ('c', 'h', 's')}
    namespaces = []; processes = []; streams = []; agents = {}; resources = {}
    report = dict(status='FAIL', scope=__doc__.strip(), physical_fault_test='NOT_RUN', vpn_path_recovery='NOT_RUN')
    hook = ROOT/'bringup/autoip-action.sh'

    def ns(name, *argv):
        return ['ip', 'netns', 'exec', names[name], *argv]

    def spawn(argv, tag, env=None):
        stream = (out/(tag+'.log')).open('a'); streams.append(stream)
        process = subprocess.Popen(argv, env=env, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        processes.append(process); return process

    def stop(process):
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try: process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL); process.wait(timeout=3)

    def state_path(side):
        path = out/('state-'+side); path.mkdir(mode=0o700, exist_ok=True)
        (path/'leases').mkdir(mode=0o700, exist_ok=True)
        (path/'cache').mkdir(mode=0o700, exist_ok=True)
        return path

    def agent(side, dev, index, candidate=None):
        state = state_path(side)
        env = dict(os.environ, RMW_MULTIPATH_LL_TABLE=str(62000+index),
                   RMW_MULTIPATH_LL_RULE_PRIORITY=str(17000+index),
                   RMW_MULTIPATH_LL_STATE_DIRECTORY=str(state/'leases'),
                   RMW_MULTIPATH_AUTOIP_STATE_DIRECTORY=str(state/'leases'))
        command = ['/usr/sbin/avahi-autoipd', '--no-drop-root', '--no-chroot',
                   '--force-bind', '--script='+str(ROOT/'bringup/omr-autoip-hook.sh' if side=='c' else hook)]
        if candidate: command.append('--start='+candidate)
        command.append(dev)
        # The bind mount is private to this process tree. In production the
        # transient systemd unit's BindPaths provides the same isolation.
        argv = ns(side, 'unshare', '--mount', '--propagation', 'private',
            '/bin/sh', '-c', 'mount --bind "$1" /var/lib/avahi-autoipd; shift; exec "$@"',
            'private-autoip', str(state/'cache'), *command)
        process = spawn(argv, side+'-'+dev, env)
        agents[side, dev] = dict(process=process, index=index)
        return process

    def addresses(side):
        return {r['ifname']: [a['local'] for a in r.get('addr_info', [])
                             if a['family']=='inet' and a['local'].startswith('169.254.')]
                for r in json.loads(run(ns(side, 'ip', '-j', '-4', 'addr')).stdout)}

    def wait_addresses(seconds=30):
        deadline = time.monotonic()+seconds
        while time.monotonic()<deadline:
            values = {side: addresses(side) for side in names}
            if all(values[side].get(dev) for side, dev in agents):
                return values
            if any(a['process'].poll() is not None for a in agents.values()):
                raise RuntimeError('Avahi process exited; inspect per-interface logs')
            time.sleep(.3)
        raise TimeoutError('IPv4LL acquisition did not converge')

    def probes(values, stage):
        rows = []
        for i in range(2):
            for source_side, source_dev, target_side, target_dev in (
                    ('c', 'eth'+str(5+i), 's', 's'+str(i)), ('s', 's'+str(i), 'c', 'eth'+str(5+i))):
                source = values[source_side][source_dev][0]; target = values[target_side][target_dev][0]
                route = json.loads(run(ns(source_side, 'ip', '-j', 'route', 'get', target, 'from', source)).stdout)[0]
                assert route['dev']==source_dev, route
                reply = run(ns(source_side, 'ping', '-n', '-I', source, '-c', '3', '-i', '.05', '-W', '1', target)).stdout
                assert '3 received' in reply, reply
                rows.append(dict(source=source, target=target, route=route, ping=reply))
        report[stage] = rows

    def interrupted(signum, _):
        raise InterruptedError('interrupted '+str(signum))
    previous_term = signal.signal(signal.SIGTERM, interrupted)
    try:
        for name in names.values():
            run(['ip', 'netns', 'add', name]); namespaces.append(name)
            run(['ip', '-n', name, 'link', 'set', 'lo', 'up'])
        for i in range(2):
            c, h, s = 'eth'+str(5+i), 'h'+str(i), 's'+str(i)
            temp_c, temp_h = 'mc'+stamp+str(i), 'mh'+stamp+str(i)
            run(['ip', 'link', 'add', temp_c, 'type', 'veth', 'peer', 'name', temp_h])
            for side, old, dev in (('c', temp_c, c), ('h', temp_h, h)):
                run(['ip', 'link', 'set', old, 'netns', names[side]])
                run(ns(side, 'ip', 'link', 'set', old, 'name', dev))
                run(ns(side, 'ip', 'link', 'set', dev, 'up'))
            run(ns('h', 'ip', 'link', 'add', 'link', h, 'name', s, 'type', 'ipvlan', 'mode', 'l2'))
            run(ns('h', 'ip', 'link', 'set', s, 'netns', names['s']))
            run(ns('s', 'ip', 'link', 'set', s, 'up'))
            parent = json.loads(run(ns('h', 'ip', '-j', 'link', 'show', h)).stdout)[0]
            child = json.loads(run(ns('s', 'ip', '-j', '-d', 'link', 'show', s)).stdout)[0]
            assert parent['address']==child['address'], 'IPVLAN must share the parent MAC'
            resources[s] = dict(name=s, kind='ipvlan', mac=child['address'], parent_ifindex=parent['ifindex'])
            for side, dev, octet in (('c', c, 10+i), ('h', h, 20+i), ('s', s, 30+i)):
                index = json.loads(run(ns(side, 'ip', '-j', 'link', 'show', dev)).stdout)[0]['ifindex']
                agent(side, dev, index, '169.254.199.'+str(octet))
        values = wait_addresses(); report['initial_addresses'] = values
        assert all(values['h']['h'+str(i)][0]!=values['s']['s'+str(i)][0] for i in range(2))
        for side in ('h', 's'):
            dev='h1' if side=='h' else 's1'
            actual=Path('/proc')/str(agents[side,dev]['process'].pid)/'root/var/lib/avahi-autoipd'
            assert actual.stat().st_ino==(state_path(side)/'cache').stat().st_ino
        assert (state_path('h')/'cache').stat().st_ino!=(state_path('s')/'cache').stat().st_ino
        # The real production helper enters a namespace by its approved
        # container leader. Here the holder belongs only to this test netns.
        holder = spawn(ns('s', 'sleep', '180'), 'namespace-holder')
        worker = ServerLinks.__new__(ServerLinks)
        worker.state = state_path('s'); worker.settings = dict(autoip_hook=str(hook))
        probes(values, 'initial_probes')
        old_pids = [a['process'].pid for a in agents.values()]
        # Model the route-only loss seen when the carrier/NM is reconfigured.
        index = agents['s', 's1']['index']
        run(ns('s', 'ip', '-4', 'route', 'flush', 'table', str(62000+index), 'proto', '186'))
        target = values['c']['eth6'][0]; source = values['s']['s1'][0]
        missing = subprocess.run(ns('s', 'ip', '-j', 'route', 'get', target, 'from', source), capture_output=True, text=True, timeout=3)
        assert missing.returncode!=0, 'fixture did not remove the only source route'
        report['route_loss_before_repair'] = dict(returncode=missing.returncode, stderr=missing.stderr)
        worker.lease_hook(holder.pid, resources['s1'], 'RECONCILE')
        probes(values, 'after_route_repair_probes')
        assert old_pids==[a['process'].pid for a in agents.values()]
        # Actual carrier loss/return is confined to an owned virtual wire.
        run(ns('c', 'ip', 'link', 'set', 'eth6', 'down'))
        run(ns('s', 'ip', 'link', 'set', 's1', 'down'))
        time.sleep(.5)
        run(ns('c', 'ip', 'link', 'set', 'eth6', 'up'))
        run(ns('s', 'ip', 'link', 'set', 's1', 'up'))
        values = wait_addresses()
        for dev in ('s0', 's1'): worker.lease_hook(holder.pid, resources[dev], 'RECONCILE')
        for dev in ('eth5', 'eth6'):
            env=dict(os.environ,RMW_MULTIPATH_AUTOIP_STATE_DIRECTORY=str(state_path('c')/'leases'))
            run(ns('c',str(ROOT/'bringup/omr-autoip-hook.sh'),'RECONCILE',dev,values['c'][dev][0]),env=env)
            route=json.loads(run(ns('c','ip','-j','route','get',values['s']['s'+str(int(dev[-1])-5)][0],'oif',dev)).stdout)[0]
            assert route['dev']==dev,route
        probes(values, 'after_virtual_carrier_probes')
        # Parent restarts with no --start candidate: its private MAC cache
        # must not adopt the child's lease despite sharing that same MAC.
        # RFC3927 does not require the parent to retain its previous IP.
        original_parent = values['h']['h1'][0]; child_ip = values['s']['s1'][0]
        stop(agents['h', 'h1']['process']); agent('h', 'h1', agents['h', 'h1']['index'])
        values = wait_addresses()
        assert values['h']['h1']!=[child_ip], values
        report['parent_restart']=dict(previous=original_parent,current=values['h']['h1'][0],
                                      child_address=child_ip,old_ip_retention_required=False)
        report.update(status='PASS', final_addresses=values, same_mac_cache_isolated=True,
                      namespace_agent_restart_for_route_repair=False)
    except (Exception, KeyboardInterrupt) as error:
        report['error'] = type(error).__name__+': '+str(error)
        if isinstance(error,subprocess.CalledProcessError):report['command_output']=dict(stdout=error.stdout,stderr=error.stderr)
    finally:
        for process in reversed(processes): stop(process)
        for stream in streams: stream.close()
        for name in reversed(namespaces):
            subprocess.run(['ip', 'netns', 'del', name], capture_output=True, timeout=5)
        signal.signal(signal.SIGTERM, previous_term)
        report['host_default_preserved'] = initial_defaults==run(['ip', '-j', 'route', 'show', 'default']).stdout
        if not report['host_default_preserved']: report['status']='FAIL'
    (out/'report.json').write_text(json.dumps(report, indent=2)+'\n')
    print(report['status'], report.get('error', ''), flush=True)
    return report['status']!='PASS'


if __name__=='__main__': raise SystemExit(main())
