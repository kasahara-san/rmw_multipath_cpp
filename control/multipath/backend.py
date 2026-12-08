"""Narrow privileged backend service. ROS and the JSON5 launcher stay unprivileged.

A root-installed profile defines allowed units, interfaces and route destinations.
Requests cannot supply executables, file paths, credentials or arbitrary commands.
"""
import copy
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import time
import tempfile
import uuid


def atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name('.'+path.name+'.'+uuid.uuid4().hex)
    temp.write_text(json.dumps(value,indent=2)+'\n');temp.chmod(0o600);temp.replace(path)


class Backend:
    @staticmethod
    def projection(request):
        network=request.get('network',{})
        return dict(mode=request.get('mode'),network={k:network[k] for k in ('priority_control','bandwidth_mbps','qos_interfaces','scheduler','congestion_control','protocols','link_class_selection','automatic_classification') if k in network},
                    classes={name:{k:c.get(k) for k in ('priority','reliability','port','dscp','bandwidth_limit_mbps','mode','allowed_paths','scheduler','transport_congestion_control','redundancy','reinjection')} for name,c in request.get('classes',{}).items()})

    def __init__(self, profile):
        path=Path(profile).resolve();stat=path.stat()
        if stat.st_uid!=0 or stat.st_mode&0o022:raise PermissionError('backend profile must be owned and writable only by root')
        self.profile=json.loads(path.read_text());self.active=None
        self.state=Path(self.profile['state_directory']);self.state.mkdir(parents=True,exist_ok=True,mode=0o700)
        temporary=self.state/'tmp';temporary.mkdir(exist_ok=True,mode=0o700)
        tempfile.tempdir=str(temporary)
        if not self.profile.get('omr_shared'):
            raise ValueError('backend profile must delegate the shared OpenMPTCProuter resource (omr_shared)')
        if self.profile.get('managed') or self.profile.get('legacy_config') or self.profile.get('driver_mux'):
            raise ValueError('host-managed and legacy comparison drivers are not part of this package')
        from .omr_shared import OMRShared
        self.managed=OMRShared(self.profile,self.state)
        previous=self.state/'active.json'
        if previous.exists():
            self.active=json.loads(previous.read_text())
            if self.managed:
                request=copy.deepcopy(self.active['request'])
                try:self.apply(request)
                except Exception as error:self.managed.last_error=str(error)

    def validate_request(self,request,plan=True):
        if set(request)-{'operation','mode','site','classes','network'}:raise ValueError('unknown backend request fields')
        # Validate untrusted fields again at the root boundary.
        from .policy import validate
        validate(dict(schema_version=2,mode=request.get('mode'),logical_domain=0,
            allow_reliable_wan_for_best_effort=True,
            network=dict(class_isolation='strict',**{k:request.get('network',{})[k]
                for k in ('link_class_selection','automatic_classification','protocols','port_pool')
                if k in request.get('network',{})}),
            sites={n:dict(ros_domain=0,local_socket='/private/'+n,wan_address='127.0.0.1') for n in ('a','b')},
            classes=request.get('classes'),rules=[]))
        if any(c.get('mode',request['mode']) not in self.profile['modes'] for c in request['classes'].values()):raise ValueError('class backend mode is not installed')
        if not plan:return []
        return self.managed.plan(request)

    def unit_snapshot(self):
        units={u for mode in self.profile['modes'].values() for action in ('stop','start','restart','require_active') for u in mode.get(action,[])}
        return {u:subprocess.run(['systemctl','is-active','--quiet',u],timeout=5).returncode==0 for u in units}

    @staticmethod
    def restore_units(snapshot):
        for unit,active in snapshot.items():
            current=subprocess.run(['systemctl','is-active','--quiet',unit],timeout=5).returncode==0
            if current==active:continue
            subprocess.run(['systemctl','start' if active else 'stop',unit],capture_output=True,text=True,timeout=90,check=True)

    def apply(self,request):
        self.validate_request(request)
        if set(request)-{'operation','mode','site','classes','network'}:raise ValueError('unknown backend request fields')
        mode=request.get('mode');selected=self.profile['modes'].get(mode)
        if selected is None:raise ValueError('backend mode is not installed')
        network=request.get('network',{})
        interfaces=network.get('qos_interfaces',[])
        if any(i not in self.profile['allowed_interfaces'] for i in interfaces):raise ValueError('interface is not delegated')
        if any(i in self.profile.get('management_interfaces',[]) for i in interfaces):raise ValueError('management interface is excluded')
        classes=[]
        for name,c in request['classes'].items():
            classes.append(dict(id=name,dscp=c['dscp'],port=c['port'],bandwidth_limit_mbps=c.get('bandwidth_limit_mbps')))
        # Reuse the validated argv-only tc/CAKE implementation.
        from .qos import validate_plan,apply_plan
        plan=dict(schema_version=1,role='control',priority_control=network.get('priority_control',True),
                  interfaces=interfaces,cake_interfaces=interfaces,
                  bandwidth_mbps=network.get('bandwidth_mbps',100),classes=classes)
        if network.get('automatic_classification'):plan['diffserv']='diffserv8'
        validate_plan(plan)
        if self.active and self.managed.request is not None and self.projection(request)==self.projection(self.active['request']):
            self.active['request']=copy.deepcopy(request)
            self.managed.request=copy.deepcopy(request)
            atomic(self.state/'active.json',self.active)
            return dict(ok=True,mode=mode,changed=False,backend_restarted=False)
        before=copy.deepcopy(self.active)
        runtime_snapshot = self.managed.snapshot_runtime(request) if self.managed and hasattr(self.managed, 'snapshot_runtime') else None
        unit_states=self.unit_snapshot()
        if not (self.state/'initial-units.json').exists():atomic(self.state/'initial-units.json',unit_states)
        atomic(self.state/'transaction.json',dict(before=before,units=unit_states,started_at=time.time(),status='APPLYING'))
        try:
            modes={request['mode']}|{c.get('mode',request['mode']) for c in request['classes'].values()}
            for selected_mode in sorted(modes):self._units(self.profile['modes'][selected_mode])
            result=self.managed.apply(request)
            apply_plan(plan,self.state/'qos.json',self.profile.get('management_interfaces'))
            self.active=dict(mode=mode,units=selected,qos=plan,request=copy.deepcopy(request),at=time.time(),
                             boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())
            atomic(self.state/'active.json',self.active)
            atomic(self.state/'transaction.json',dict(status='COMMITTED',at=time.time()))
            return dict(result,ok=True,mode=mode,applied_at=time.time())
        except Exception as error:
            restored=False;recovery=None
            runtime_error = None
            if runtime_snapshot is not None:
                try:self.managed.restore_runtime(runtime_snapshot)
                except Exception as e:runtime_error=str(e)
            if before:
                try:
                    self.restore_units(unit_states)
                    self.managed.apply(before['request'])
                    apply_plan(before['qos'],self.state/'qos.json',self.profile.get('management_interfaces'))
                    restored=True
                except Exception as e:recovery=str(e)
            if not before:
                try:
                    self.managed.release()
                    self.restore_units(unit_states);restored=True
                except Exception as e:recovery=str(e)
            if runtime_error:
                restored=False;recovery=(recovery+'; ' if recovery else '')+runtime_error
            waiting=restored and self.managed.status()['state']=='WAITING_FOR_PATHS'
            result=dict(ok=False,error=str(error),rollback='WAITING_FOR_PATHS' if waiting else 'RESTORED' if restored else 'FAILED',recovery_error=recovery,
                        rollback_scope='Managed configuration and runtime resources; application delivery is a separate observation',communication_restored=None)
            atomic(self.state/'last-failure.json',result);return result

    def _units(self,selected):
        for action in ('stop','start','restart'):
            for unit in selected.get(action,[]):
                # Only root's profile supplies the systemd unit names.
                p=subprocess.run(['systemctl',action,unit],capture_output=True,text=True,timeout=90)
                if p.returncode:raise RuntimeError(p.stderr.strip() or unit+' '+action+' failed')
        for unit in selected.get('require_active',[]):
            if subprocess.run(['systemctl','is-active','--quiet',unit],timeout=5).returncode:
                raise RuntimeError(unit+' is not active')

    def release(self):
        result=self.managed.release()
        from .qos import restore_baseline
        result['qos_restoration']=restore_baseline(self.state/'qos.json')
        baseline=self.state/'initial-units.json'
        if baseline.exists():self.restore_units(json.loads(baseline.read_text()))
        self.active=None;(self.state/'active.json').unlink(missing_ok=True)
        return result

    def serve(self,address):
        address=Path(address);address.parent.mkdir(parents=True,exist_ok=True)
        if address.exists():raise RuntimeError('backend socket already exists')
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(address));os.chmod(address,0o660)
            os.chown(address,0,self.profile['allowed_gid']);listener.listen(4)
            try:
                listener.settimeout(1)
                while True:
                    self.managed.tick()
                    try:connection,_=listener.accept()
                    except socket.timeout:continue
                    with connection:
                        connection.settimeout(5)
                        pid,uid,gid=struct.unpack('3i',connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                        try:
                            if uid not in self.profile['allowed_uids']:raise PermissionError('caller uid is not delegated')
                            raw=b''
                            while not raw.endswith(b'\n'):
                                part=connection.recv(4096)
                                if not part:break
                                raw+=part
                                if len(raw)>65536:raise ValueError('backend request too large')
                            request=json.loads(raw)
                            operation=request.get('operation')
                            if operation=='apply':
                                response=self.apply(request)
                                if response.get('ok') and self.active:self.active['request']=request
                            elif operation=='negotiate_ports':
                                self.validate_request(dict(request,operation='apply'),plan=False)
                                if not hasattr(self.managed,'negotiate_ports'):
                                    raise ValueError('port negotiation is not installed')
                                response=self.managed.negotiate_ports(request)
                            elif operation=='commit_ports':
                                if set(request)!={'operation'} or not hasattr(self.managed,'commit_ports'):
                                    raise ValueError('invalid port commit')
                                response=self.managed.commit_ports()
                            elif operation=='validate':response=dict(ok=True,plan=self.validate_request(dict(request,operation='apply')))
                            elif operation=='status':response=dict(ok=True,active=self.managed.status())
                            elif operation=='release':response=self.release()
                            elif operation=='capabilities':
                                response=dict(ok=True,installed_modes=list(self.profile['modes']),
                                    capabilities=self.managed.capabilities())
                            else:raise ValueError('unsupported privileged operation')
                        except Exception as e:response=dict(ok=False,error=str(e))
                        # A client timeout must not terminate network
                        # management after a completed apply or status read.
                        try:connection.sendall(json.dumps(response).encode())
                        except (BrokenPipeError,ConnectionResetError,socket.timeout):pass
            finally:
                self.release()
                address.unlink(missing_ok=True)
