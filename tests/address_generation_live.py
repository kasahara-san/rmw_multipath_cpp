#!/usr/bin/env python3
"""Kernel route ownership across NIC deletion/recreation; no DAD/VPN claim."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--hook', required=True, type=Path)
    p.add_argument('--output', required=True, type=Path)
    p.add_argument('--omr', action='store_true')
    a = p.parse_args()
    if os.geteuid():
        raise PermissionError('isolated namespace route test requires root')
    a.output.mkdir(parents=True, exist_ok=True)
    namespaces = ['mpag'+str(os.getpid())+str(i) for i in range(2)]
    report = dict(status='FAIL', scope=__doc__, physical_nic='NOT_USED', ipv4ll_dad='NOT_TESTED')
    hook = str(a.hook.resolve())
    initial_default = subprocess.check_output(['ip', '-j', 'route', 'show', 'default'], text=True)

    def run(*argv, **kw):
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=8, check=True, **kw).stdout

    def ns(side, *argv, **kw):
        return run('ip', 'netns', 'exec', namespaces[side], *argv, **kw)

    def wire():
        left, right = 'aga'+str(os.getpid()), 'agb'+str(os.getpid())
        run('ip', 'link', 'add', left, 'type', 'veth', 'peer', 'name', right)
        for side, name in enumerate((left, right)):
            run('ip', 'link', 'set', name, 'netns', namespaces[side])
            ns(side, 'ip', 'link', 'set', name, 'name', 'en0')
            ns(side, 'ip', 'link', 'set', 'en0', 'up')
        ns(1, 'ip', 'addr', 'add', '169.254.99.2/16', 'dev', 'en0')
        return json.loads(ns(0, 'ip', '-j', 'link', 'show', 'dev', 'en0'))[0]['ifindex']

    with tempfile.TemporaryDirectory(prefix='mpag-', dir='/run') as private:
        def invoke(index, event):
            env = dict(os.environ, RMW_MULTIPATH_LL_STATE_DIRECTORY=private,
                RMW_MULTIPATH_LL_TABLE=str(62000+index),
                RMW_MULTIPATH_LL_RULE_PRIORITY=str(17000+index),
                RMW_MULTIPATH_LL_IFINDEX=str(index), RMW_MULTIPATH_LL_INDEX_DERIVED='1',
                RMW_MULTIPATH_AUTOIP_STATE_DIRECTORY=private,
                RMW_MULTIPATH_AUTOIP_IFINDEX=str(index))
            ns(0, hook, event, 'en0', '169.254.99.1', env=env)

        try:
            for name in namespaces:
                run('ip', 'netns', 'add', name)
            first = wire()
            invoke(first, 'BIND')
            ns(0, 'ping', '-I', '169.254.99.1', '-c', '2', '-W', '1', '169.254.99.2')
            ns(0, 'ip', 'link', 'del', 'en0')
            second = wire()
            assert second != first
            invoke(second, 'BIND')
            rules = json.loads(ns(0, 'ip', '-j', '-4', 'rule'))
            base = 16000 if a.omr else 17000
            assert not any(r.get('priority') == base+first for r in rules), rules
            ns(0, 'ping', '-I', '169.254.99.1', '-c', '3', '-W', '1', '169.254.99.2')
            ns(1, 'ping', '-c', '3', '-W', '1', '169.254.99.1')
            invoke(first, 'STOP')
            ns(0, 'ping', '-I', '169.254.99.1', '-c', '2', '-W', '1', '169.254.99.2')
            invoke(second, 'STOP')
            rules_after = json.loads(ns(0, 'ip', '-j', '-4', 'rule'))
            assert not any(r.get('priority') == base+second for r in rules_after), rules_after
            report.update(status='PASS', old_ifindex=first, new_ifindex=second,
                rules_after_recreate=rules, rules_after_stop=rules_after,
                late_old_stop_preserved_new_lease=True, bidirectional_icmp='PASS')
        except Exception as error:
            report['error'] = type(error).__name__+': '+str(error)
            if isinstance(error, subprocess.CalledProcessError):
                report['stderr'] = error.stderr
        finally:
            for name in namespaces:
                subprocess.run(['ip', 'netns', 'del', name], capture_output=True)
    assert initial_default == subprocess.check_output(['ip', '-j', 'route', 'show', 'default'], text=True)
    (a.output/'report.json').write_text(json.dumps(report, indent=2)+'\n')
    print(report['status'], report.get('error', ''))
    return report['status'] != 'PASS'


if __name__ == '__main__':
    raise SystemExit(main())
