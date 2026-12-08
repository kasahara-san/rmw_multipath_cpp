"""Narrow UPnP/NAT ingress for an authenticated routed OMR server path.

This is a root-enrolled port mapper, not a relay or VPN.  It exposes only the
discovery and transport ports already owned by the peer-network/OMR services,
and forwards transport traffic to the existing OMR Server namespace.
"""
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree


SERVICE = 'urn:schemas-upnp-org:service:WANIPConnection:1'


class RoutedIngress:
    def __init__(self, settings, server_links, state):
        required = {'interface','description_url','internal_address','namespace_address',
                    'host_bridge','lease_seconds','ports'}
        if not isinstance(settings,dict) or set(settings)!=required:
            raise ValueError('invalid routed server ingress delegation')
        for key in ('interface','host_bridge'):
            if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}',settings[key]):
                raise ValueError('invalid routed ingress interface')
        self.internal=ipaddress.IPv4Address(settings['internal_address'])
        self.namespace=ipaddress.IPv4Address(settings['namespace_address'])
        if self.internal.is_link_local or self.internal.is_loopback or not self.namespace.is_private:
            raise ValueError('invalid routed ingress address')
        parsed=urlsplit(settings['description_url'])
        gateway=ipaddress.IPv4Address(parsed.hostname or '')
        if parsed.scheme!='http' or not gateway.is_private or parsed.username or parsed.password:
            raise ValueError('UPnP description must be an uncredentialed private HTTP URL')
        lease=settings['lease_seconds']
        if type(lease) is not int or not 120<=lease<=3600:
            raise ValueError('UPnP lease must be 120..3600 seconds')
        ports=[]
        if not isinstance(settings['ports'],list) or not 1<=len(settings['ports'])<=8:
            raise ValueError('routed ingress needs one to eight explicit ports')
        for row in settings['ports']:
            if (not isinstance(row,dict) or set(row)!={'protocol','port','target'} or
                    row['protocol'] not in ('TCP','UDP') or row['target'] not in ('host','namespace') or
                    type(row['port']) is not int or not 1024<=row['port']<=65535):
                raise ValueError('invalid routed ingress port')
            ports.append(dict(row))
        if len({(r['protocol'],r['port']) for r in ports})!=len(ports):
            raise ValueError('duplicate routed ingress port')
        self.settings=settings;self.links=server_links;self.state=Path(state)
        self.ports=ports;self.control_url=None;self.external=None
        self.renew_at=0;self.kernel_signature=None

    def soap(self, action, arguments=()):
        if self.control_url is None:
            raw=urlopen(self.settings['description_url'],timeout=4).read(262145)
            if len(raw)>262144:raise ValueError('UPnP description is too large')
            root=ElementTree.fromstring(raw)
            service=next((node for node in root.iter()
                if node.tag.endswith('service') and any(child.tag.endswith('serviceType') and
                    child.text==SERVICE for child in node)),None)
            if service is None:raise RuntimeError('gateway has no WANIPConnection service')
            value=next(child.text for child in service if child.tag.endswith('controlURL'))
            self.control_url=urljoin(self.settings['description_url'],value)
        def escape(value):
            return (str(value).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;')
                    .replace('"','&quot;').replace("'",'&apos;'))
        body=('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
              's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:'+action+
              ' xmlns:u="'+SERVICE+'">'+''.join('<'+k+'>'+escape(v)+'</'+k+'>' for k,v in arguments)+
              '</u:'+action+'></s:Body></s:Envelope>')
        request=Request(self.control_url,data=body.encode(),headers={
            'Content-Type':'text/xml; charset="utf-8"','SOAPAction':'"'+SERVICE+'#'+action+'"'})
        raw=urlopen(request,timeout=4).read(65537)
        if len(raw)>65536:raise ValueError('UPnP response is too large')
        return ElementTree.fromstring(raw)

    def kernel(self):
        signature=(self.settings['interface'],str(self.internal),str(self.namespace),
                   self.settings['host_bridge'],tuple((r['protocol'],r['port'],r['target']) for r in self.ports))
        if signature==self.kernel_signature:return
        subprocess.run(['sysctl','-q','-w','net.ipv4.ip_forward=1'],check=True,timeout=4)
        table='rmw_multipath_routed'
        exists=subprocess.run(['nft','list','table','ip',table],capture_output=True,timeout=4).returncode==0
        script=''
        if not exists:
            script += ('add table ip '+table+'\n'
                'add chain ip '+table+' prerouting { type nat hook prerouting priority dstnat; policy accept; }\n'
                'add chain ip '+table+' forward { type filter hook forward priority -1; policy accept; }\n')
        script += 'flush chain ip '+table+' prerouting\nflush chain ip '+table+' forward\n'
        for row in self.ports:
            if row['target']!='namespace':continue
            proto=row['protocol'].lower();port=row['port']
            script += (f'add rule ip {table} prerouting iifname "{self.settings["interface"]}" '
                f'ip daddr {self.internal} {proto} dport {port} counter dnat to {self.namespace}\n')
            script += (f'add rule ip {table} forward iifname "{self.settings["interface"]}" '
                f'oifname "{self.settings["host_bridge"]}" ip daddr {self.namespace} {proto} dport {port} counter accept\n')
        script += (f'add rule ip {table} forward iifname "{self.settings["host_bridge"]}" '
            f'oifname "{self.settings["interface"]}" ip saddr {self.namespace} ct state established,related counter accept\n')
        subprocess.run(['nft','-f','-'],input=script,text=True,check=True,timeout=5)
        self.kernel_signature=signature

    def reconcile(self):
        now=time.time();self.kernel()
        if now>=self.renew_at:
            root=self.soap('GetExternalIPAddress')
            value=next((node.text for node in root.iter() if node.tag.endswith('NewExternalIPAddress')),None)
            address=ipaddress.IPv4Address(value or '')
            if (address.is_private or address.is_link_local or address.is_loopback or
                    address.is_multicast or address.is_unspecified):
                raise RuntimeError('UPnP gateway did not report a public IPv4 address')
            for row in self.ports:
                self.soap('AddPortMapping',[
                    ('NewRemoteHost',''),('NewExternalPort',row['port']),
                    ('NewProtocol',row['protocol']),('NewInternalPort',row['port']),
                    ('NewInternalClient',self.internal),('NewEnabled',1),
                    ('NewPortMappingDescription','rmw_multipath authenticated OMR path'),
                    ('NewLeaseDuration',self.settings['lease_seconds'])])
            self.external=address;self.renew_at=now+self.settings['lease_seconds']/2
        return dict(status='FRESH',observed_at=now,expires_at=min(self.renew_at,now+10),
            interface=self.settings['interface'],internal_address=str(self.internal),
            external_address=str(self.external),namespace_address=str(self.namespace),
            ports=self.ports,scope='Exact UPnP mappings and host DNAT; transport delivery measured separately')

    def close(self):
        subprocess.run(['nft','delete','table','ip','rmw_multipath_routed'],capture_output=True,timeout=4)

