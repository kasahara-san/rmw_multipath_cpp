#!/usr/bin/env python3
"""Verify reply DSCP when a recently closed TCP tuple is reused.

The enrolled peer firewall must permit this source/port first. Connections
carry no application bytes or Shadowsocks credentials. tcpdump stays out of
promiscuous mode. Run once against the old rules and once after migration.
"""
import argparse
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import time


def synacks(path):
    data=path.read_bytes();endian='<' if data[:4]==b'\xd4\xc3\xb2\xa1' else '>'
    assert struct.unpack_from(endian+'I',data,20)[0]==1
    offset=24;rows=[]
    while offset+16<=len(data):
        sec,usec,size,_=struct.unpack_from(endian+'IIII',data,offset)
        offset+=16;frame=data[offset:offset+size];offset+=size
        if len(frame)<54 or frame[12:14]!=b'\x08\x00' or frame[23]!=6:continue
        ip=frame[14:];tcp=ip[(ip[0]&15)*4:]
        if len(tcp)>=20 and tcp[13]&0x12==0x12:
            rows.append(dict(dscp=ip[1]>>2,time=sec+usec/1e6))
    return rows


def main():
    p=argparse.ArgumentParser()
    for name in ('interface','source','peer'):p.add_argument('--'+name,required=True)
    p.add_argument('--port',type=int,required=True)
    p.add_argument('--expected',nargs='+',type=int,required=True)
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args()
    if os.geteuid():raise PermissionError('packet capture requires root')
    socket.inet_pton(socket.AF_INET,a.source);socket.inet_pton(socket.AF_INET,a.peer)
    assert len(a.expected)==2
    a.output.mkdir(parents=True,exist_ok=True)
    report=dict(status='FAIL',scope=__doc__,requested=[46,1],expected=a.expected)
    sockets=[];capture=None;log=None
    def connection(port):
        s=socket.socket();sockets.append(s)
        s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        s.setsockopt(socket.SOL_SOCKET,socket.SO_LINGER,struct.pack('ii',1,0))
        s.setsockopt(socket.SOL_SOCKET,socket.SO_BINDTODEVICE,a.interface.encode()+b'\0')
        s.settimeout(3);s.bind((a.source,port));return s
    try:
        first=connection(0);port=first.getsockname()[1];report['reused_source_port']=port
        log=(a.output/'capture.log').open('w')
        capture=subprocess.Popen(['tcpdump','--immediate-mode','-p','-n','-U','-i',a.interface,'-s','160',
            '-w',str(a.output/'synacks.pcap'),'src','host',a.peer,'and','tcp','src','port',str(a.port),
            'and','dst','port',str(port)],stdout=log,stderr=subprocess.STDOUT)
        time.sleep(.3)
        intervals=[]
        for index,dscp in enumerate((46,1)):
            s=first if index==0 else connection(port)
            s.setsockopt(socket.IPPROTO_IP,socket.IP_TOS,dscp<<2)
            started=time.time();s.connect((a.peer,a.port));time.sleep(.1);s.close()
            intervals.append((started,time.time()));time.sleep(.1)
        capture.send_signal(signal.SIGINT);capture.wait(timeout=5)
        rows=synacks(a.output/'synacks.pcap');report['observed_synacks']=rows
        received=[]
        for started,ended in intervals:
            values={r['dscp'] for r in rows if started<=r['time']<=ended}
            assert len(values)==1,values
            received.append(next(iter(values)))
        report['reply_classes']=received
        assert received==a.expected,(received,a.expected)
        report['status']='PASS'
    except Exception as error:report['error']=str(error)
    finally:
        for s in sockets:s.close()
        if capture and capture.poll() is None:capture.send_signal(signal.SIGINT);capture.wait(timeout=5)
        if log:log.close()
        (a.output/'report.json').write_text(json.dumps(report,indent=2)+'\n')
    print(report['status'],report.get('reply_classes'),report.get('error',''),flush=True)
    return report['status']!='PASS'


if __name__=='__main__':raise SystemExit(main())
