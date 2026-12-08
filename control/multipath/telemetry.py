"""Normal-user RMW telemetry collector. Endpoint payload counts are not WAN wire counts."""
from collections import defaultdict
import json
import math
import os
from pathlib import Path
import socket
import sqlite3
import struct
import threading
import time


class Telemetry:
    def __init__(self, state, path):
        self.path=Path(path);self.state=Path(state);self.lock=threading.RLock()
        self.stop=threading.Event();self.thread=None;self.socket=None
        self.state.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(str(self.state/'communication.sqlite3'),check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS streams(instance TEXT,kind TEXT,name TEXT,direction TEXT,
            bytes INTEGER,messages INTEGER,observed REAL,PRIMARY KEY(instance,kind,name,direction));
          CREATE TABLE IF NOT EXISTS requests(instance TEXT,client TEXT,request INTEGER,name TEXT,
            sent REAL,deadline REAL,completed REAL,outcome TEXT,latency_ms REAL,
            PRIMARY KEY(instance,client,request));
          CREATE TABLE IF NOT EXISTS sources(instance TEXT PRIMARY KEY,sequence INTEGER,gaps INTEGER,
            send_failures INTEGER,observed REAL);
          CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY,observed REAL,event TEXT,detail TEXT);
        ''')
        self.db.commit();self.invalid=0;self.previous={};self.rates={};self.last_commit=time.monotonic()
        self.started=time.time()

    def start(self):
        self.path.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
        st=self.path.parent.stat()
        if st.st_uid!=os.getuid() or st.st_mode&0o077:raise PermissionError('telemetry requires a private socket directory')
        if self.path.exists():
            # Only remove a stale socket, never another live collector's socket.
            with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as probe:
                try:probe.connect(str(self.path))
                except (ConnectionRefusedError,FileNotFoundError):self.path.unlink(missing_ok=True)
                else:raise RuntimeError('another telemetry collector owns '+str(self.path))
        self.socket=socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM)
        self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_PASSCRED,1)
        self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF,1048576)
        self.socket.bind(str(self.path));self.path.chmod(0o600);self.socket.settimeout(.25)
        self.thread=threading.Thread(target=self._receive,daemon=True);self.thread.start()

    def _receive(self):
        while not self.stop.is_set():
            try:
                raw,anc,flags,_=self.socket.recvmsg(8192,socket.CMSG_SPACE(12))
                credentials=[struct.unpack('3i',data) for level,kind,data in anc
                             if level==socket.SOL_SOCKET and kind==socket.SCM_CREDENTIALS]
                if flags&socket.MSG_TRUNC or not credentials or credentials[0][1]!=os.getuid():
                    self.invalid+=1;continue
                event=json.loads(raw);self.ingest(event)
            except socket.timeout:pass
            except (ValueError,KeyError,TypeError,OverflowError):self.invalid+=1
            except OSError:
                if not self.stop.is_set():self.invalid+=1
            with self.lock:
                if time.monotonic()-self.last_commit>=1:
                    self.expire();self.db.commit();self.last_commit=time.monotonic()

    def ingest(self,e,now=None):
        now=time.time() if now is None else now
        if not isinstance(e,dict) or e.get('v')!=1:raise ValueError('unknown telemetry version')
        instance=e['instance'];name=e['name'];kind=e['kind'];sequence=e['sequence']
        if not isinstance(instance,str) or len(instance)>96 or not isinstance(name,str) or not name.startswith('/') or len(name)>2048:raise ValueError('invalid endpoint')
        if kind not in ('topic','service') or type(sequence) is not int or not 0<sequence<2**63:raise ValueError('invalid counter')
        failures=e.get('send_failures',0)
        if type(failures) is not int or not 0<=failures<2**63:raise ValueError('invalid failures')
        # A monotonic clock from the same Linux host gives RPC latency independent of wall-clock steps.
        mono=e['monotonic']
        if type(mono) not in (int,float) or not math.isfinite(mono) or mono<0:raise ValueError('invalid monotonic time')
        with self.lock:
            before=self.db.execute('SELECT sequence,gaps FROM sources WHERE instance=?',(instance,)).fetchone()
            if before and sequence<=before[0]:return
            gaps=(before[1] if before else 0)+max(0,sequence-(before[0] if before else 0)-1)
            self.db.execute('INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?)',(instance,sequence,gaps,failures,now))
            if e['event']=='payload':
                direction=e['direction'];size=e['bytes'];messages=e['messages']
                if direction not in ('tx','rx') or any(type(v) is not int or not 0<=v<2**63 for v in (size,messages)):raise ValueError('invalid payload counters')
                key=(instance,kind,name,direction)
                old=self.db.execute('SELECT bytes,messages FROM streams WHERE instance=? AND kind=? AND name=? AND direction=?',key).fetchone()
                if old and (size<old[0] or messages<old[1]):raise ValueError('counter regressed')
                self.db.execute('INSERT OR REPLACE INTO streams VALUES(?,?,?,?,?,?,?)',(*key,size,messages,now))
            elif e['event'] in ('request','response','send_error'):
                client=e['client'];request=e['request'];timeout=e.get('timeout_ms',10000)
                if kind!='service' or not isinstance(client,str) or len(client)>4096 or type(request) is not int or not 0<=request<2**63 or type(timeout) is not int or not 0<timeout<=3600000:raise ValueError('invalid RPC')
                key=(instance,client,request)
                row=self.db.execute('SELECT sent,outcome,deadline FROM requests WHERE instance=? AND client=? AND request=?',key).fetchone()
                if e['event']=='request':
                    if row:return
                    # Store the process monotonic send time for a same-clock duration; wall deadline for expiry.
                    self.db.execute('INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?)',(*key,name,mono,now+timeout/1000,None,'pending',None))
                elif row and row[1] in ('pending','timeout'):
                    latency=max(0.,(mono-row[0])*1000)
                    outcome='send_error' if e['event']=='send_error' else ('response' if latency<=timeout else 'late_response')
                    self.db.execute('UPDATE requests SET completed=?,outcome=?,latency_ms=? WHERE instance=? AND client=? AND request=?',(now,outcome,latency,*key))
            else:raise ValueError('unknown telemetry event')

    def expire(self,now=None):
        now=time.time() if now is None else now
        self.db.execute("UPDATE requests SET outcome='timeout',completed=? WHERE outcome='pending' AND deadline<?",(now,now))
        # Keep a bounded detailed window. Lifetime endpoint counters are retained separately.
        self.db.execute('DELETE FROM requests WHERE rowid IN (SELECT rowid FROM requests ORDER BY rowid DESC LIMIT -1 OFFSET 100000)')
        self.db.execute('DELETE FROM history WHERE id NOT IN (SELECT id FROM history ORDER BY id DESC LIMIT 10000)')

    def event(self,event,detail):
        with self.lock:self.db.execute('INSERT INTO history(observed,event,detail) VALUES(?,?,?)',(time.time(),event,json.dumps(detail)))

    def network(self,status):
        with self.lock:
            states={}
            for interface in status.get('interfaces',[]):
                if interface.get('physical') and not interface.get('management'):
                    states['carrier:'+interface['name']]=interface['carrier'].get('value')
            backend=status.get('backend',{})
            if backend.get('status')=='FRESH':
                value=backend.get('value') or {}
                states['backend']=dict(state=value.get('state'),paths=value.get('path_ids'),mode=value.get('mode'))
                for flow in value.get('flows',[]):
                    states['vpn-process:'+flow['id']]=dict(pid=flow.get('pid'),running=flow.get('process_running'))
                    vpn=flow.get('vpn',{})
                    states['vpn-established:'+flow['id']]=vpn.get('established') if vpn.get('status')=='FRESH' else None
            for key,value in states.items():
                if key in self.previous and self.previous[key]!=value:self.event('state_change',dict(component=key,before=self.previous[key],after=value))
                self.previous[key]=value

    def snapshot(self,policy,now=None):
        now=time.time() if now is None else now
        from .policy import expand_rules
        class_map={(r['kind'],r['name']):r['class'] for r in expand_rules(policy)}
        with self.lock:
            self.expire(now)
            totals=defaultdict(lambda:dict(tx_bytes=0,rx_bytes=0,tx_messages=0,rx_messages=0,observed_at=0,tx_observed_at=0,rx_observed_at=0))
            for instance,kind,name,direction,size,messages,at in self.db.execute('SELECT * FROM streams'):
                row=totals[(kind,name)];row[direction+'_bytes']+=size;row[direction+'_messages']+=messages;row['observed_at']=max(row['observed_at'],at)
                row[direction+'_observed_at']=max(row[direction+'_observed_at'],at)
            rows=[];classes=defaultdict(lambda:dict(tx_bytes=0,rx_bytes=0))
            for (kind,name),row in sorted(totals.items()):
                klass=class_map.get((kind,name));row=dict(row,kind=kind,name=name,communication_class=klass,
                    wan_policy='allowed' if klass else 'local_only',status='FRESH' if now-row['observed_at']<=10 else 'STALE',expires_at=row['observed_at']+10)
                for direction in ('tx','rx'):
                    at=row[direction+'_observed_at'];row[direction+'_status']='UNKNOWN' if not at else 'FRESH' if now-at<=10 else 'STALE'
                    key=(kind,name,direction);previous=self.rates.get(key);count=row[direction+'_bytes']
                    if previous and now>previous[0]:row[direction+'_payload_mbps']=max(0,count-previous[1])*8/(now-previous[0])/1e6
                    else:row[direction+'_payload_mbps']=None
                    if row[direction+'_status']!='FRESH':row[direction+'_payload_mbps']=None
                    if previous is None or now-previous[0]>=.5:self.rates[key]=(now,count)
                    if klass:classes[klass][direction+'_bytes']+=count
                rows.append(row)
            actions=defaultdict(lambda:defaultdict(list))
            for name,outcome,latency,at in self.db.execute('SELECT name,outcome,latency_ms,completed FROM requests'):
                if '/_action/' in name:
                    action,operation=name.rsplit('/_action/',1)
                    actions[action][operation].append((outcome,latency,at))
            action_rows=[]
            for name,operations in sorted(actions.items()):
                result={}
                for operation,values in operations.items():
                    completed=[v for v in values if v[0]!='pending'];ok=[v for v in completed if v[0]=='response'];latencies=sorted(v[1] for v in ok if v[1] is not None)
                    result[operation]=dict(requests=len(values),pending=len(values)-len(completed),responses=len(ok),timeouts=sum(v[0]=='timeout' for v in values),send_errors=sum(v[0]=='send_error' for v in values),late_responses=sum(v[0]=='late_response' for v in values),response_success_rate=len(ok)/len(completed) if completed else None,
                        latency_ms=dict(mean=sum(latencies)/len(latencies),p95=latencies[max(0,math.ceil(len(latencies)*.95)-1)],maximum=max(latencies)) if latencies else None)
                seen=max((value[2] or 0 for values in operations.values() for value in values),default=0)
                action_rows.append(dict(name=name,operations=result,observed_at=seen or None,expires_at=seen+10 if seen else None,status='UNKNOWN' if not seen else 'FRESH' if now-seen<=10 else 'STALE'))
            sources=[dict(instance=i,sequence=s,sequence_gaps=g,send_failures=f,observed_at=at,status='FRESH' if now-at<=10 else 'STALE') for i,s,g,f,at in self.db.execute('SELECT * FROM sources')]
            history=[dict(observed_at=at,event=event,detail=json.loads(detail)) for at,event,detail in self.db.execute('SELECT observed,event,detail FROM history ORDER BY id DESC LIMIT 200')]
            return dict(observed_at=now,status='FRESH' if any(s['status']=='FRESH' for s in sources) else 'STALE' if sources else 'UNKNOWN',
                delivery_statistics=dict(scope='ROS endpoint serialized payload; local traffic included; each subscription counted; not WAN wire bytes',communications=rows,classes=dict(classes),sources=sources,invalid_datagrams=self.invalid),
                action_statistics=dict(scope='Client RMW request to taken response; response success is not Goal acceptance or navigation success',actions=action_rows,telemetry_incomplete=any(s['sequence_gaps'] or s['send_failures'] for s in sources),retention_requests=100000),
                history=history)

    def close(self):
        self.stop.set()
        if self.thread:self.thread.join(timeout=2)
        if self.socket:self.socket.close();self.path.unlink(missing_ok=True)
        with self.lock:self.db.commit();self.db.close()
