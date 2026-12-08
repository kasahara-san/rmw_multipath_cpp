#!/usr/bin/env python3
"""Apply bounded tc/netem experiments only to authenticated OMR data paths.

Path names are resolved from a small site-local alias file and the live OMR
peer inventory.  Interface names are never accepted from the command line.
The tool refuses management/default-route interfaces and non-default qdiscs.
"""
import argparse
import atexit
import ipaddress
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


DEFAULT_INVENTORY = Path('/run/multipath-peer-network/status.json')
DEFAULT_STATE = Path('/run/rmw-multipath-netem/state.json')
SAFE_ROOT_KINDS = {'fq_codel', 'noqueue', 'pfifo_fast'}


def run(argv, check=True):
    return subprocess.run(argv, check=check, capture_output=True, text=True)


def load(path):
    return json.loads(Path(path).read_text())


def default_interfaces():
    rows = json.loads(run(['ip', '-j', 'route', 'show', 'default']).stdout or '[]')
    return {row.get('dev') for row in rows if row.get('dev')}


def management_interfaces(peer_profile=Path('/etc/multipath/peer-network.json')):
    found = set(default_interfaces())
    if peer_profile.exists():
        try:
            profile = load(peer_profile)
            routed = profile.get('routed_ingress') or {}
            if routed.get('interface'):
                found.add(routed['interface'])
        except PermissionError:
            # Unprivileged list/status still works. apply runs as root and will
            # include the enrolled routed-management interface.
            pass
    return found


def authenticated_interfaces(inventory):
    now = time.time(); result = {}
    for row in inventory.get('paths', []):
        if row.get('state') != 'AUTHENTICATED_BIDIRECTIONAL':
            continue
        if row.get('expires_at', 0) <= now:
            continue
        local = row.get('local') or {}
        interface = local.get('interface'); address = local.get('address')
        physical = local.get('physical_id')
        if not interface or not address or not physical:
            continue
        # Prefer a global address over a link-local duplicate for each radio.
        score = 0 if ipaddress.ip_address(address).is_link_local else 1
        old = result.get(physical)
        if old is None or score > old['_score']:
            result[physical] = dict(interface=interface, address=address,
                                    physical_id=physical, peer=row.get('remote_address'),
                                    _score=score)
    return [{k: v for k, v in row.items() if k != '_score'} for row in result.values()]


def resolve(config, inventory, names):
    aliases = config.get('paths') or {}
    unknown = set(names) - set(aliases)
    if unknown:
        raise ValueError('unknown path alias: '+','.join(sorted(unknown)))
    candidates = authenticated_interfaces(inventory)
    selected = []
    for name in names:
        selector = aliases[name]
        networks = [ipaddress.ip_network(value) for value in selector.get('local_networks', [])]
        physical_ids = set(selector.get('physical_ids', []))
        rows = [row for row in candidates if
                (networks and any(ipaddress.ip_address(row['address']) in net for net in networks)) or
                (physical_ids and row['physical_id'] in physical_ids)]
        if len(rows) != 1:
            raise RuntimeError(f'{name} resolved to {len(rows)} authenticated physical paths')
        selected.append(dict(alias=name, **rows[0]))
    if len({row['physical_id'] for row in selected}) != len(selected):
        raise RuntimeError('aliases do not identify independent physical paths')
    protected = management_interfaces()
    bad = protected & {row['interface'] for row in selected}
    if bad:
        raise PermissionError('refusing management/default-route interface: '+','.join(sorted(bad)))
    return selected


def qdisc(interface):
    rows = json.loads(run(['tc', '-j', 'qdisc', 'show', 'dev', interface]).stdout or '[]')
    return [row for row in rows if row.get('root')]


def root_kind(rows):
    return rows[0].get('kind') if len(rows) == 1 else None


def restore_one(row):
    interface = row['interface']
    run(['tc', 'qdisc', 'del', 'dev', interface, 'root'], check=False)
    after = qdisc(interface)
    wanted = row['before_kind']
    if wanted == 'noqueue':
        # noqueue devices reject root replacement and are never applied.
        return after
    if root_kind(after) != wanted:
        # Recreate only the known stock Linux default.  Custom CAKE/classful
        # state is rejected before mutation rather than guessed here.
        if wanted == 'fq_codel':
            run(['tc', 'qdisc', 'replace', 'dev', interface, 'root', 'fq_codel'])
            after = qdisc(interface)
    if root_kind(after) != wanted:
        raise RuntimeError(f'qdisc restoration mismatch on {interface}: {root_kind(after)} != {wanted}')
    return after


def restore(state_path, aliases=None):
    path = Path(state_path)
    if not path.exists():
        return {'status': 'PASS', 'changed': False, 'paths': []}
    state = load(path); restored = []; errors = []
    wanted = set(aliases or [row['alias'] for row in state.get('paths', [])])
    unknown = wanted-{row['alias'] for row in state.get('paths', [])}
    if unknown:
        raise ValueError('inactive path alias: '+','.join(sorted(unknown)))
    for row in [r for r in state.get('paths', []) if r['alias'] in wanted]:
        try:
            restored.append(dict(alias=row['alias'], interface=row['interface'],
                                 qdisc=restore_one(row)))
        except Exception as error:
            errors.append(f"{row.get('alias', row.get('interface'))}: {error}")
    if errors:
        state['restore_errors'] = errors
        path.write_text(json.dumps(state, indent=2)+'\n')
        raise RuntimeError('; '.join(errors))
    remaining=[row for row in state.get('paths', []) if row['alias'] not in wanted]
    if remaining:
        state['paths']=remaining;path.write_text(json.dumps(state,indent=2)+'\n')
    else:
        path.unlink(missing_ok=True)
        try: path.parent.rmdir()
        except OSError: pass
    return {'status': 'PASS', 'changed': True, 'paths': restored}


def apply(args):
    if os.geteuid() != 0:
        raise PermissionError('apply/restore requires root')
    if args.state.exists() and not args.append:
        raise RuntimeError('an impairment is already active; restore it first')
    for name, value, minimum, maximum in (
            ('rate', args.rate_mbit, 0.01, 100000),
            ('delay', args.delay_ms, 0, 60000),
            ('jitter', args.jitter_ms, 0, 60000),
            ('loss', args.loss_percent, 0, 100)):
        if value is not None and not minimum <= value <= maximum:
            raise ValueError(f'{name} is outside the safe range {minimum}..{maximum}')
    rows = resolve(load(args.config), load(args.inventory), args.path)
    existing=load(args.state) if args.state.exists() else None
    active={row['alias'] for row in (existing or {}).get('paths',[])}
    duplicate=active&set(args.path)
    if duplicate:
        raise RuntimeError('path impairment already active: '+','.join(sorted(duplicate)))
    before = []
    for row in rows:
        current = qdisc(row['interface']); kind = root_kind(current)
        if kind not in SAFE_ROOT_KINDS or kind == 'noqueue':
            raise RuntimeError(f"unsafe root qdisc on {row['interface']}: {kind}")
        before.append(dict(**row, before=current, before_kind=kind))
    command = ['tc', 'qdisc', 'replace', 'dev', None, 'root', 'netem']
    if args.rate_mbit is not None:
        command += ['rate', f'{args.rate_mbit}mbit']
    if args.delay_ms is not None:
        command += ['delay', f'{args.delay_ms}ms']
        if args.jitter_ms is not None:
            command += [f'{args.jitter_ms}ms', 'distribution', 'normal']
    elif args.jitter_ms is not None:
        raise ValueError('jitter requires delay')
    if args.loss_percent is not None:
        command += ['loss', f'{args.loss_percent}%']
    if len(command) == 7:
        raise ValueError('specify rate, delay/jitter, or loss')
    parameters=dict(
        rate_mbit=args.rate_mbit, delay_ms=args.delay_ms,
        jitter_ms=args.jitter_ms, loss_percent=args.loss_percent)
    for row in before: row['parameters']=parameters
    state = existing or dict(schema_version=1, created_at=time.time(), paths=[])
    state['updated_at']=time.time();state['paths']+=before
    args.state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    args.state.write_text(json.dumps(state, indent=2)+'\n'); args.state.chmod(0o600)
    changed = []
    try:
        for row in before:
            current = list(command); current[4] = row['interface']
            run(current); changed.append(row)
    except Exception:
        for row in changed:
            restore_one(row)
        if existing: args.state.write_text(json.dumps(existing,indent=2)+'\n')
        else: args.state.unlink(missing_ok=True)
        raise
    return dict(status='PASS', changed=True, parameters=parameters,
                paths=[dict(alias=r['alias'], interface=r['interface'],
                            physical_id=r['physical_id'], qdisc=qdisc(r['interface'])) for r in before])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--inventory', type=Path, default=DEFAULT_INVENTORY)
    parser.add_argument('--state', type=Path, default=DEFAULT_STATE)
    sub = parser.add_subparsers(dest='operation', required=True)
    sub.add_parser('list')
    use = sub.add_parser('apply')
    use.add_argument('--path', action='append', required=True)
    use.add_argument('--rate-mbit', type=float)
    use.add_argument('--delay-ms', type=float)
    use.add_argument('--jitter-ms', type=float)
    use.add_argument('--loss-percent', type=float)
    use.add_argument('--append', action='store_true')
    sub.add_parser('status'); restore_parser=sub.add_parser('restore')
    restore_parser.add_argument('--path', action='append')
    args = parser.parse_args()
    try:
        if args.operation == 'list':
            result = dict(status='PASS', paths=authenticated_interfaces(load(args.inventory)),
                          aliases=load(args.config).get('paths', {}),
                          protected=sorted(management_interfaces()))
        elif args.operation == 'status':
            result = dict(status='PASS', active=args.state.exists(),
                          state=load(args.state) if args.state.exists() else None)
        elif args.operation == 'restore':
            result = restore(args.state, args.path)
        else:
            result = apply(args)
        print(json.dumps(result, indent=2)); return 0
    except Exception as error:
        print(json.dumps({'status':'FAIL','error':type(error).__name__+': '+str(error)}, indent=2))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
