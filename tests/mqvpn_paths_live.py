#!/usr/bin/env python3
"""Real private MQVPN: two destination IPs in one connection, DSCP on wire.

Isolated Linux namespaces only. Never changes a production interface or VPN.
The payloads use actual kernel sockets/TUN, not mocked QUIC or path counters.
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import struct
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
CODES = [46, 16, 18, 34, 0, 10, 1]


def outer_packets(path, port=24433):
    """Read IPv4 headers from Ethernet or Linux cooked pcap, no payload decode."""
    raw = Path(path).read_bytes()
    endian = '<' if raw[:4] in (b'\xd4\xc3\xb2\xa1', b'\x4d\x3c\xb2\xa1') else '>'
    link = struct.unpack_from(endian+'I', raw, 20)[0]
    if link not in (1, 113, 276):
        raise ValueError('unsupported capture link type: '+str(link))
    offset = 24
    while offset+16 <= len(raw):
        _, _, size, _ = struct.unpack_from(endian+'IIII', raw, offset)
        offset += 16
        frame = raw[offset:offset+size]; offset += size
        start = {1: 14, 113: 16, 276: 20}[link]
        proto = {1: 12, 113: 14, 276: 0}[link]
        if len(frame) < start+28 or frame[proto:proto+2] != b'\x08\x00':
            continue
        ip = frame[start:]
        ihl = (ip[0] & 15)*4
        if ip[9] != 17 or len(ip) < ihl+8:
            continue
        a, b, length = struct.unpack_from('!HHH', ip, ihl)
        if port not in (a, b):
            continue
        sec, usec = struct.unpack_from(endian+'II', raw, offset-size-16)
        yield ('.'.join(map(str, ip[12:16])), '.'.join(map(str, ip[16:20])),
               ip[1] >> 2, length, sec+usec/1e6)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--recovery', action='store_true')
    parser.add_argument('--admission-recovery', action='store_true',
                        help='Restart the server, drop client links, then restore path admission without a new NIC event')
    parser.add_argument('--dynamic-admission', action='store_true',
                        help='Start without admission, then create and admit a second NIC after the client is running')
    args = parser.parse_args()
    if os.geteuid():
        raise RuntimeError('network namespaces require root; ROS nodes never do')
    binary = str(args.binary.resolve())
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    private = Path(tempfile.mkdtemp(prefix='multipath-mqvpn-', dir='/run'))
    namespaces = ['mpqc' + str(os.getpid()), 'mpqs' + str(os.getpid())]
    children, files = [], []
    report = {'status': 'FAIL', 'scope': 'Real Linux namespace/TUN private MQVPN, '
              'two different remote IPs. This is not physical-cable or OMR evidence.'}

    def run(argv, timeout=12, **kw):
        return subprocess.run(argv, check=True, capture_output=True, text=True,
                              timeout=timeout, **kw)

    def ns(side, argv):
        return ['ip', 'netns', 'exec', namespaces[side], *argv]

    def launch(side, argv, name, env=None):
        f = (out / name).open('w'); files.append(f)
        process = subprocess.Popen(ns(side, argv), stdout=f, stderr=subprocess.STDOUT,
                                   env=env, start_new_session=True)
        children.append(process)
        return process

    def add_wire(index):
        subnet = ['192.0.2', '198.51.100'][index]
        a, b = 'qca'+str(os.getpid()), 'qsb'+str(os.getpid())
        run(['ip', 'link', 'add', a, 'type', 'veth', 'peer', 'name', b])
        for side, dev in enumerate([a, b]):
            iface = 'wan_'+str(index)
            run(['ip', 'link', 'set', dev, 'netns', namespaces[side]])
            run(ns(side, ['ip', 'link', 'set', dev, 'name', iface]))
            run(ns(side, ['ip', 'address', 'add', subnet+'.'+str(side+1)+'/24', 'dev', iface]))
            run(ns(side, ['ip', 'link', 'set', iface, 'up']))

    stats_code = '''import socket,json
s=socket.create_connection(('127.0.0.1',29091),3);s.sendall(b'{"cmd":"get_status"}\\n');s.shutdown(socket.SHUT_WR);data=b''
while True:
 b=s.recv(65536)
 if not b:break
 data+=b
print(data.decode())
'''

    try:
        for name in namespaces:
            run(['ip', 'netns', 'add', name])
        for side in range(2):
            run(ns(side, ['ip', 'link', 'set', 'lo', 'up']))
        for index in range(1 if args.dynamic_admission else 2):
            add_wire(index)
        run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt',
             'ec_paramgen_curve:P-256', '-nodes', '-days', '1', '-subj',
             '/CN=multipath.test', '-addext', 'subjectAltName=DNS:multipath.test',
             '-addext', 'basicConstraints=critical,CA:TRUE',
             '-keyout', str(private/'key.pem'), '-out', str(private/'cert.pem')])
        token = secrets.token_hex(24)
        endpoints = private/'paths.json'
        endpoints.write_text(json.dumps({'paths': [
            {'interface': 'wan_0', 'address': '192.0.2.2', 'port': 24433},
            {'interface': 'wan_1', 'address': '198.51.100.2', 'port': 24433}]}))
        endpoints.chmod(0o600)
        all_endpoints = json.loads(endpoints.read_text())
        if args.dynamic_admission:
            endpoints.write_text('{"paths":[]}\n')
        common = ('[Multipath]\nScheduler=wlb\nCC=bbr2\n'
                  '[Advanced]\nUdpGso=false\nDscpPriority=true\n'
                  '[Hybrid]\nEnabled=true\nTcp=stream\nEgressAllow=10.233.0.0/24\n')
        server = private/'server.conf'
        server.write_text('[Interface]\nTunName=mqtest\nListen=0.0.0.0:24433\n'
                          'Subnet=10.233.0.0/24\nManageRoutes=false\nLogLevel=info\n'
                          f'[TLS]\nCert={private}/cert.pem\nKey={private}/key.pem\n'
                          f'[Auth]\nKey={token}\n[Control]\nListen=127.0.0.1:29091\n'+common)
        client = private/'client.conf'
        client.write_text('[Server]\nAddress=192.0.2.2:24433\n'
                          'ServerName=multipath.test\nInsecure=false\n'
                          '[Interface]\nTunName=mqtest\nManageRoutes=false\nLogLevel=info\n'
                          f'[Auth]\nKey={token}\n'+common+
                          '[Multipath]\nPath=wan_0\n'+('' if args.dynamic_admission else 'Path=wan_1\n')+
                          f'[Advanced]\nPathEndpointsFile={endpoints}\n')
        for path in [server, client]:
            path.chmod(0o600)
        environment = dict(os.environ, SSL_CERT_FILE=str(private/'cert.pem'),
                           ASAN_OPTIONS='detect_leaks=1:abort_on_error=1')
        server_process = launch(1, [binary, '--config', str(server)], 'server.log', environment)
        time.sleep(.5)
        client_process = launch(0, [binary, '--config', str(client)], 'client.log', environment)
        if args.dynamic_admission:
            time.sleep(1)
            assert client_process.poll() is None, 'client exited while waiting for authentication'
            state = json.loads(run(ns(0, ['ip', '-j', '-4', 'address'])).stdout)
            assert not any(r['ifname'] == 'mqtest' for r in state), 'unadmitted client established a tunnel'
            endpoints.write_text(json.dumps(dict(paths=all_endpoints['paths'][:1])))
        for side in range(2):
            end = time.monotonic()+18
            while time.monotonic() < end:
                if server_process.poll() is not None or client_process.poll() is not None:
                    raise RuntimeError('MQVPN exited; see preserved client/server logs')
                state = json.loads(run(ns(side, ['ip', '-j', '-4', 'address'])).stdout)
                if any(r['ifname']=='mqtest' and r.get('addr_info') for r in state):
                    break
                time.sleep(.2)
            else:
                raise RuntimeError('real TUN did not receive an address')
        run(ns(0, ['ping', '-c', '4', '-W', '1', '10.233.0.1']))
        if args.dynamic_admission:
            initial = json.loads(run(ns(1, ['python3', '-c', stats_code])).stdout)
            assert initial['n_clients'] == 1 and initial['clients'][0]['n_paths'] == 1, initial
            add_wire(1)
            endpoints.write_text(json.dumps(all_endpoints))
            deadline = time.monotonic()+18
            while time.monotonic() < deadline:
                added = json.loads(run(ns(1, ['python3', '-c', stats_code])).stdout)
                active = [p for c in added.get('clients', []) for p in c['paths'] if p['state_label'] == 'active']
                if len(active) == 2:
                    break
                time.sleep(.3)
            else:
                raise RuntimeError('newly created and admitted NIC did not become a native QUIC path')
            assert added['n_clients'] == 1
            assert added['clients'][0]['endpoint'] == initial['clients'][0]['endpoint']
            assert client_process.poll() is None
            report['dynamic_admission'] = dict(status='PASS', new_nic_created=True,
                initial_paths=1, final_active_paths=2, client_pid=client_process.pid,
                client_restarted=False, initial_wait_without_admission='PASS')
        # Native MQVPN deliberately keeps TCP to its own tunnel subnet RAW.
        # A separate application destination is necessary to test STREAM.
        application_ip='203.0.113.22'
        run(ns(1,['ip','address','add',application_ip+'/32','dev','lo']))
        run(ns(0,['ip','route','add',application_ip+'/32','dev','mqtest']))
        # Capture only the two isolated underlays, no production/user traffic.
        capture = launch(1, ['tcpdump', '-U', '-n', '-i', 'any', '-w',
                            str(out/'outer.pcap'), 'udp', 'port', '24433'], 'capture.log')
        echo_code = '''import socket,threading,time
codes=[46,16,18,34,0,10,1]
def udp(code):
 s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.setsockopt(socket.IPPROTO_IP,socket.IP_TOS,code<<2);s.bind(('203.0.113.22',18100+code))
 while True:
  data,addr=s.recvfrom(65535);s.sendto(data,addr)
def tcp(code):
 s=socket.socket();s.setsockopt(socket.IPPROTO_IP,socket.IP_TOS,code<<2);s.bind(('203.0.113.22',18200+code));s.listen()
 def connection(c):
  while True:
   data=c.recv(65535)
   if not data:break
   c.sendall(data)
  c.close()
 while True:
  c,a=s.accept();threading.Thread(target=connection,args=(c,),daemon=True).start()
for code in codes:
 threading.Thread(target=udp,args=(code,),daemon=True).start();threading.Thread(target=tcp,args=(code,),daemon=True).start()
time.sleep(120)
'''
        launch(1, ['python3', '-c', echo_code], 'echo.log')
        time.sleep(.5)
        traffic_code = '''import socket,time,json
results=[]
for protocol in ['udp','tcp']:
 for dscp in [46,16,18,34,0,10,1]:
  s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM if protocol=='udp' else socket.SOCK_STREAM);s.settimeout(4);s.setsockopt(socket.IPPROTO_IP,socket.IP_TOS,dscp<<2)
  s.connect(('203.0.113.22',(18100 if protocol=='udp' else 18200)+dscp))
  payload=bytes([dscp])*512;received=0;start=time.monotonic();started_unix=time.time()
  for i in range(180):
   s.sendall(payload);data=b''
   while len(data)<len(payload):data+=s.recv(len(payload)-len(data))
   assert data==payload
   received+=len(data)
  s.close();results.append(dict(protocol=protocol,dscp=dscp,received_bytes=received,seconds=time.monotonic()-start,started_unix=started_unix,ended_unix=time.time()))
print(json.dumps(results))
'''
        samples = json.loads(run(ns(0, ['python3', '-c', traffic_code]), timeout=110).stdout)
        time.sleep(1)
        capture.send_signal(signal.SIGINT); capture.wait(timeout=5)
        # Native control API exposes actual xquic connection and per-path bytes.
        stats = json.loads(run(ns(1, ['python3', '-c', stats_code])).stdout)
        (out/'status.json').write_text(json.dumps(stats, indent=2)+'\n')
        lane_stats_code=stats_code.replace('get_status','get_stats')
        lane_stats=json.loads(run(ns(1,['python3','-c',lane_stats_code])).stdout)
        (out/'lane-statistics.json').write_text(json.dumps(lane_stats,indent=2)+'\n')
        assert lane_stats['tcp_flows_total']>=7, lane_stats
        counts = {}
        destinations = set()
        measured = {}
        for source, destination, dscp, length, timestamp in outer_packets(out/'outer.pcap'):
            direction = 'upload' if destination in ['192.0.2.2', '198.51.100.2'] else 'download'
            if direction=='upload': destinations.add(destination)
            key = direction+':'+str(dscp)
            counts[key] = counts.get(key, 0)+int(length)
            for sample in samples:
                if (sample['started_unix'] <= timestamp <= sample['ended_unix']
                        and sample['dscp']==dscp):
                    key = sample['protocol']+':'+direction+':'+str(dscp)
                    measured[key] = measured.get(key, 0)+length
        assert destinations=={'192.0.2.2', '198.51.100.2'}, destinations
        assert stats['n_clients']==1, stats
        assert stats['clients'][0]['n_paths']==2, stats
        assert all(p['state_label']=='active' and p['bytes_tx']>10000 and
                   p['bytes_rx']>10000 for p in stats['clients'][0]['paths']), stats
        for direction in ['upload', 'download']:
            assert all(counts.get(direction+':'+str(c), 0)>0 for c in CODES), counts
            for protocol in ['udp', 'tcp']:
                assert all(measured.get(protocol+':'+direction+':'+str(c), 0)>0
                           for c in CODES), measured
        recoveries=[]
        if args.admission_recovery:
            admitted = endpoints.read_text()
            server_process.send_signal(signal.SIGTERM)
            server_process.wait(timeout=5)
            # The peer's close datagram may be lost on process shutdown;
            # allow the real QUIC idle timeout instead of assuming immediate
            # notification from a local server exit.
            print('admission recovery: waiting for native QUIC disconnect', flush=True)
            deadline = time.monotonic()+135
            while time.monotonic() < deadline:
                present = subprocess.run(ns(0, ['ip', 'link', 'show', 'mqtest']), capture_output=True).returncode == 0
                if not present:
                    break
                time.sleep(.2)
            else:
                raise RuntimeError('client did not enter disconnected state after server shutdown')
            endpoints.write_text('{"paths":[]}\n')
            for interface in ('wan_0', 'wan_1'):
                run(ns(0, ['ip', 'link', 'set', interface, 'down']))
            time.sleep(.5)
            server_process = launch(1, [binary, '--config', str(server)], 'server-restarted.log', environment)
            for interface in ('wan_0', 'wan_1'):
                run(ns(0, ['ip', 'link', 'set', interface, 'up']))
            # Netlink restoration precedes the separate authenticated peer
            # proof. Restoring the file generates no RTM_NEWLINK/NEWADDR.
            time.sleep(4)
            endpoints.write_text(admitted)
            print('admission recovery: authenticated endpoints restored without a NIC event', flush=True)
            started = time.monotonic()
            deadline = started+85
            while time.monotonic() < deadline:
                response = subprocess.run(ns(0, ['ping', '-c', '1', '-W', '1', '10.233.0.1']),
                                          capture_output=True, text=True, timeout=3)
                if response.returncode == 0:
                    break
                time.sleep(.5)
            else:
                raise RuntimeError('native client did not recover after admission returned without a new interface event')
            assert client_process.poll() is None, 'client process exited during native recovery'
            run(ns(0, ['ping', '-c', '5', '-i', '.2', '-W', '1', '10.233.0.1']))
            recoveries.append(dict(kind='server_restart_and_delayed_admission',
                seconds_after_admission=time.monotonic()-started, client_restarted=False,
                server_restarted=True, post_recovery_icmp='PASS'))
        if args.recovery:
            # Exercise native Linux monitor/drop/re-add with the same two
            # per-interface remote destinations, without restarting a VPN.
            previous=stats
            for failed in [('wan_1',),('wan_0',),('wan_0','wan_1')]:
                for interface in failed:run(ns(0,['ip','link','set',interface,'down']))
                time.sleep(2)
                remaining=subprocess.run(ns(0,['ping','-c','3','-i','.2','-W','1','10.233.0.1']),capture_output=True,text=True,timeout=8)
                for interface in failed:run(ns(0,['ip','link','set',interface,'up']))
                deadline=time.monotonic()+20
                while time.monotonic()<deadline:
                    restored=json.loads(run(ns(1,['python3','-c',stats_code])).stdout)
                    # A fully disconnected peer cannot deliver CONNECTION_CLOSE.
                    # Native server sessions can remain until their idle timer.
                    # Inspect the newest authenticated session, retain old ones
                    # as history, and prove delivery after recovery separately.
                    current=min(restored.get('clients',[]),key=lambda c:c['connected_sec'],default={})
                    active=[p for p in current.get('paths',[]) if p['state_label']=='active']
                    if len(active)==2:break
                    time.sleep(.5)
                else:raise RuntimeError('native paths did not recover: '+str(restored))
                run(ns(0,['ping','-c','4','-i','.2','-W','1','10.233.0.1']))
                assert server_process.poll() is None and client_process.poll() is None
                if len(failed)==1:
                    assert remaining.returncode==0,remaining.stdout
                    # Surviving path counters must stay monotonic: an entirely
                    # new connection with newly numbered paths is not failover.
                    old={p['path_id']:p for c in previous['clients'] for p in c['paths']}
                    assert any(p['path_id'] in old and p['bytes_tx']>=old[p['path_id']]['bytes_tx']
                               for p in active), (previous,restored)
                recoveries.append(dict(disconnected=list(failed),during_outage_ping=remaining.stdout,
                                       restored_native_status=restored,processes_restarted=False))
                previous=restored
        report.update(status='PASS', samples=samples, encrypted_udp_bytes_by_dscp=counts,
                      recoveries=recoveries,
                      native_lane_statistics=lane_stats,
                      encrypted_bytes_in_each_traffic_interval=measured,
                      remote_ips=sorted(destinations), native_status=stats,
                      limits='No congestion ON/OFF comparison, no physical unplug, '
                      'no OMR integration in this isolated test.')
    except Exception as error:
        report['error'] = type(error).__name__+': '+str(error)
    finally:
        for process in reversed(children):
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try: process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL); process.wait()
        for f in files: f.close()
        for name in namespaces:
            subprocess.run(['ip', 'netns', 'del', name], capture_output=True)
        import shutil
        shutil.rmtree(private)
    (out/'report.json').write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps(report, indent=2), flush=True)
    return report['status']!='PASS'


if __name__ == '__main__':
    raise SystemExit(main())
