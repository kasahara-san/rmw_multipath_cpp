#!/usr/bin/env python3
"""Count IPv4 class headers without inspecting payload contents."""
import collections,json,struct,sys
from pathlib import Path


def inspect(path,ports):
    raw=Path(path).read_bytes();endian='<' if raw[:4] in (b'\xd4\xc3\xb2\xa1',b'\x4d\x3c\xb2\xa1') else '>'
    linktype=struct.unpack_from(endian+'I',raw,20)[0]
    if linktype!=1:raise ValueError('requires Ethernet capture')
    offset=24;counts=collections.Counter()
    while offset+16<=len(raw):
        sec,usec,length,original=struct.unpack_from(endian+'IIII',raw,offset);offset+=16
        frame=raw[offset:offset+length];offset+=length
        if len(frame)<34 or frame[12:14]!=b'\x08\x00':continue
        header=14;ihl=(frame[header]&15)*4;protocol=frame[header+9];tos=frame[header+1]
        if protocol not in (6,17) or len(frame)<header+ihl+4:continue
        source,dest=struct.unpack_from('!HH',frame,header+ihl)
        port=dest if dest in ports else source if source in ports else None
        if port is not None:
            direction='to_listener' if dest in ports else 'from_listener'
            counts[(port,'tcp' if protocol==6 else 'udp',tos>>2,direction)]+=1
    return [dict(port=p,protocol=proto,dscp=d,direction=direction,packets=n) for (p,proto,d,direction),n in sorted(counts.items())]


def inspect_flows(path,ports):
    """Keep distinct encrypted TCP connections distinct, including tracker flows."""
    raw=Path(path).read_bytes();endian='<' if raw[:4] in (b'\xd4\xc3\xb2\xa1',b'\x4d\x3c\xb2\xa1') else '>'
    if struct.unpack_from(endian+'I',raw,20)[0]!=1:raise ValueError('requires Ethernet capture')
    offset=24;flows={}
    while offset+16<=len(raw):
        sec,usec,length,original=struct.unpack_from(endian+'IIII',raw,offset);offset+=16
        frame=raw[offset:offset+length];offset+=length
        if len(frame)<34 or frame[12:14]!=b'\x08\x00' or frame[23]!=6:continue
        ihl=(frame[14]&15)*4
        if len(frame)<14+ihl+4:continue
        source,dest=struct.unpack_from('!HH',frame,14+ihl)
        src='.'.join(map(str,frame[26:30]));dst='.'.join(map(str,frame[30:34]))
        if dest in ports:key=(dst,dest,src,source);direction='to_listener'
        elif source in ports:key=(src,source,dst,dest);direction='from_listener'
        else:continue
        row=flows.setdefault(key,dict(listener=f'{key[0]}:{key[1]}',connector=f'{key[2]}:{key[3]}',packets=collections.Counter()))
        row['packets'][(frame[15]>>2,direction)]+=1
    return [dict(listener=r['listener'],connector=r['connector'],headers=[dict(dscp=d,direction=direction,packets=n) for (d,direction),n in sorted(r['packets'].items())]) for _,r in sorted(flows.items())]


if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser();p.add_argument('--flows',action='store_true');p.add_argument('pcap');p.add_argument('ports',nargs='+',type=int);a=p.parse_args()
    print(json.dumps((inspect_flows if a.flows else inspect)(a.pcap,set(a.ports)),indent=2))
