"""Owned Linux MPTCP endpoints for the already authenticated L2 candidates.

This uses the kernel path manager. Endpoint configuration is never reported
as proof that a subflow was created or that application bytes were delivered.
"""
import ipaddress
import json
from pathlib import Path
import re

from .omr_links import Links, root_file


class MPTCPPaths:
    def __init__(self, settings, state, role, execute, namespace):
        if set(settings) != {'port', 'id_start', 'id_end'}:
            raise ValueError('MPTCP admission requires port and a delegated endpoint ID range')
        if type(settings['port']) is not int or not 1024 <= settings['port'] <= 65535:
            raise ValueError('invalid delegated MPTCP server port')
        if any(type(settings[k]) is not int for k in ('id_start', 'id_end')) or not (
                1 <= settings['id_start'] <= settings['id_end'] <= 255 and
                settings['id_end']-settings['id_start'] < 8):
            raise ValueError('delegate at most eight nonzero MPTCP endpoint IDs')
        if role not in ('client', 'server'):
            raise ValueError('invalid MPTCP endpoint role')
        self.settings = settings; self.role = role
        self.execute = execute; self.namespace = namespace
        self.path = Path(state)/'mptcp-endpoints.json'

    @staticmethod
    def signature(row):
        return dict(address=row['address'], dev=row.get('dev'),
                    **{key: bool(row.get(key)) for key in ('signal', 'subflow', 'fullmesh', 'backup')})

    @staticmethod
    def compatible(observed, owned):
        """Compare an owned journal row with kernel/iproute2 output.

        Some OMR kernels expose client endpoints as ``implicit`` without a
        device and nsenter may render a moved server interface as ``ifNNN``.
        The address and role flags remain authoritative.  A normal, different
        device name is still rejected so an endpoint cannot be adopted by ID.
        """
        if observed.get('address') != owned.get('address'):
            return False
        dev = observed.get('dev')
        if dev and dev != owned.get('dev') and not re.fullmatch(r'if[0-9]+', dev):
            return False
        for key in ('signal', 'subflow', 'fullmesh', 'backup'):
            if bool(observed.get(key)) != bool(owned.get(key)):
                # Linux labels automatically-created fullmesh subflows as
                # implicit and omits the requested flags in JSON output.
                if not observed.get('implicit'):
                    return False
        return True

    def reconcile(self, selected):
        scope = self.namespace()
        saved = json.loads(root_file(self.path, True).read_text()) if self.path.exists() else {}
        old = saved.get('endpoints', {}) if saved.get('namespace') == scope else {}
        current = json.loads(self.execute('ip', '-j', 'mptcp', 'endpoint', 'show'))
        observed = {str(r['id']): r for r in current}
        # Associate kernel-renumbered implicit endpoints only with a unique
        # address already present in our protected ownership journal.
        actual_to_owned = {}
        for actual, row in observed.items():
            candidates = []
            if actual in old:
                candidates.append(actual)
            candidates += [identifier for identifier, owned in old.items()
                           if identifier not in candidates and owned.get('address') == row.get('address')]
            matched = next((identifier for identifier in candidates
                            if self.compatible(row, old[identifier])), None)
            if matched is not None:
                actual_to_owned[actual] = matched
            elif actual in old:
                raise PermissionError('MPTCP endpoint ID belongs to another owner')
        wanted = {}
        used = set(observed)-set(actual_to_owned)
        for candidate in sorted(selected, key=lambda r: r['local_physical_id']):
            address = str(ipaddress.IPv4Address(candidate['local_address']))
            dev = candidate['local_interface']
            if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}', dev):
                raise ValueError('invalid authenticated MPTCP interface')
            identifier = next((key for key, value in old.items()
                if value['physical_id'] == candidate['local_physical_id']), None)
            if identifier is None:
                identifier = next((str(i) for i in range(self.settings['id_start'], self.settings['id_end']+1)
                    if str(i) not in used and str(i) not in wanted and str(i) not in old), None)
                if identifier is None:
                    # Retired owned endpoints may be reused after deletion.
                    active_ids = {r['local_physical_id'] for r in selected}
                    identifier = next((key for key, row in old.items()
                        if row['physical_id'] not in active_ids and key not in wanted), None)
            if identifier is None:
                raise ValueError('delegated MPTCP endpoint IDs exhausted')
            if any(r['address'] == address and str(r['id']) not in actual_to_owned for r in current):
                raise PermissionError('authenticated address already has a foreign MPTCP endpoint')
            wanted[identifier] = dict(address=address, dev=dev,
                signal=self.role=='server', subflow=self.role=='client',
                fullmesh=self.role=='client', backup=False,
                physical_id=candidate['local_physical_id'])
        foreign = len([r for r in current if str(r['id']) not in actual_to_owned])
        if foreign+len(wanted) > 8:
            raise ValueError('kernel endpoint capacity is occupied; no foreign endpoint will be removed')
        # Record every old/new signature before the first kernel mutation.
        # Restarting after a partially successful netlink transaction can
        # then recover only resources this service actually created.
        journal = dict(old)
        for identifier, row in wanted.items():
            previous = old.get(identifier)
            signatures = previous.get('allowed_signatures', [self.signature(previous)]) if previous else []
            signatures = list(signatures)
            if self.signature(row) not in signatures:
                signatures.append(self.signature(row))
            journal[identifier] = dict(row, allowed_signatures=signatures)
        Links._write(self.path, dict(namespace=scope, endpoints=journal), 0o600)
        for actual, row in list(observed.items()):
            identifier = actual_to_owned.get(actual)
            if identifier is None:
                continue
            expected = wanted.get(identifier)
            role_matches = bool(row.get('signal')) if self.role == 'server' else bool(row.get('subflow') and row.get('fullmesh'))
            if row.get('implicit') and self.role == 'client':
                role_matches = True
            if expected and self.compatible(row, expected) and role_matches:
                continue
            self.execute('ip', 'mptcp', 'endpoint', 'delete', 'id', actual)
            observed.pop(actual, None)
            actual_to_owned.pop(actual, None)
        for identifier, row in wanted.items():
            if any(owner == identifier and self.compatible(observed[actual], row)
                   for actual, owner in actual_to_owned.items() if actual in observed):
                continue
            flags = ['signal'] if self.role == 'server' else ['subflow', 'fullmesh']
            self.execute('ip', 'mptcp', 'endpoint', 'add', row['address'], 'dev', row['dev'],
                         *flags, 'id', identifier)
        Links._write(self.path, dict(namespace=scope, endpoints=wanted), 0o600)
        return dict(state='ENDPOINTS_CONFIGURED' if wanted else 'WAITING_FOR_PATHS',
            endpoints=wanted, subflows='UNMEASURED', application_delivery='UNMEASURED')
