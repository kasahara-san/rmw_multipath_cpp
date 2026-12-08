"""Root-boundary validator for privileged backend requests (internal schema 2).

The user-facing schema is config.py (schema 3).  backend.py re-validates the
class/network fields of each request with this stricter internal schema.
"""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import re
import yaml

PRIORITIES = {1:'real_time',2:'interactive_high',3:'interactive_low',4:'data_high',5:'data',6:'data_low',7:'background'}
MESSAGES = ['put','delete','query','reply','declare_subscriber','declare_queryable',
            'liveliness_token','liveliness_query','declare_liveliness_subscriber']
CAPABILITIES = {
    'tcp_single': dict(backend='direct', reliable='tcp',best_effort='udp',class_flows=True),
    'quic_single': dict(backend='mqvpn', reliable='quic_stream',best_effort='quic_datagram',class_flows=True),
    'mpquic': dict(backend='mqvpn', reliable='quic_stream',best_effort='quic_datagram',class_flows=True),
    'mptcp': dict(backend='omr_mptcp', reliable='mptcp',best_effort=None,class_flows=True,
                 limitation='Reliable WAN only. Explicit compatibility acknowledgement is required for Best Effort ROS rules.'),
}


class PolicyError(ValueError):pass


def _with_upstream_defaults(kind, overrides):
    """Use the canonical config serialized by the pinned official Zenoh parser."""
    result=json.loads((Path(__file__).parent/'defaults'/(kind+'.json')).read_text())
    def merge(target,patch):
        for key,value in patch.items():
            if isinstance(value,dict) and isinstance(target.get(key),dict):merge(target[key],value)
            else:target[key]=copy.deepcopy(value)
    merge(result,overrides)
    return result


def validate(data):
    if not isinstance(data,dict) or data.get('schema_version') != 2:
        raise PolicyError('policy schema_version must be 2')
    from .classification import normalize
    try:normalize(data)
    except (ValueError,TypeError) as error:raise PolicyError(str(error)) from error
    if data.get('mode') not in CAPABILITIES:raise PolicyError('unsupported transport mode')
    allowed_root={'schema_version','mode','logical_domain','sites','classes','rules','network','display','visualization','deployment','allow_reliable_wan_for_best_effort','rmw'}
    if set(data)-allowed_root:raise PolicyError('unsupported policy fields: '+','.join(sorted(set(data)-allowed_root)))
    rmw=data.get('rmw',{})
    if not isinstance(rmw,dict) or set(rmw)-{'history_query_timeout_ms','default_query_priority','service_timeout_ms','action_result_timeout_ms'}:raise PolicyError('unsupported RMW settings')
    if type(rmw.get('history_query_timeout_ms',5000)) is not int or not 100<=rmw.get('history_query_timeout_ms',5000)<=60000:raise PolicyError('RMW history query timeout must be 100..60000 ms; separate from Service/Action timeout')
    if type(rmw.get('default_query_priority',1)) is not int or not 1<=rmw.get('default_query_priority',1)<=7:raise PolicyError('default_query_priority must be 1..7')
    for key in ('service_timeout_ms','action_result_timeout_ms'):
        if type(rmw.get(key,10000)) is not int or not 1<=rmw.get(key,10000)<=3600000:raise PolicyError('RMW '+key+' must be 1..3600000 ms')
    display=data.get('display',{})
    if not isinstance(display,dict) or set(display)-{'title'} or not isinstance(display.get('title',''),str) or len(display.get('title',''))>160:raise PolicyError('display accepts a title string only')
    viz=data.get('visualization')
    if viz is not None:
        if not isinstance(viz,dict) or set(viz)-{'enabled','api','protocol','interval_seconds','robots','paths','display','transport_state_file','monitor_file'}:raise PolicyError('invalid optional visualization settings')
        if type(viz.get('enabled',True)) is not bool:raise PolicyError('visualization.enabled must be boolean')
        from urllib.parse import urlparse
        endpoint=urlparse(viz.get('api',''))
        if endpoint.scheme not in {'http','https'} or not endpoint.hostname:raise PolicyError('visualization requires an API URL')
        interval=viz.get('interval_seconds',1)
        if type(interval) not in (int,float) or not math.isfinite(interval) or not .2<=interval<=5:raise PolicyError('invalid visualization interval')
        if not isinstance(viz.get('robots'),list) or not 1<=len(viz['robots'])<=64:raise PolicyError('visualization requires 1..64 robots')
        ids=set()
        for robot in viz['robots']:
            if not isinstance(robot,dict) or set(robot)-{'id','position_topic','position_type','position_fields','position_timeout_seconds','stamp_field','frame_field','frame_id','payload_topics'}:raise PolicyError('unsupported robot visualization settings')
            name=robot.get('id')
            if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',name) or name in ids:raise PolicyError('invalid or duplicate visualization robot id')
            ids.add(name)
            if not re.fullmatch(r'/[A-Za-z_][A-Za-z0-9_/]*',robot.get('position_topic','')):raise PolicyError('invalid position Topic')
            if len(robot.get('position_fields',['pose.position.x','pose.position.y','pose.position.z']))!=3:raise PolicyError('position_fields requires x,y,z')
        for path in viz.get('paths',[]):
            if not isinstance(path,dict) or set(path)!={'id','interface'} or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}',path['interface']):raise PolicyError('invalid visualization path')
    sites=data.get('sites',{})
    if len(sites)!=2:raise PolicyError('this release connects exactly two sites')
    for name,site in sites.items():
        if not isinstance(site,dict) or set(site)-{'ros_domain','local_socket','wan_address','wan_addresses','listen_addresses','backend_role','router_id','flow_addresses'}:raise PolicyError('unsupported site settings')
        if not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}',name):raise PolicyError('invalid site id')
        if type(site.get('ros_domain')) is not int or not 0<=site['ros_domain']<2**32-1:raise PolicyError('invalid ROS domain')
        if not isinstance(site.get('local_socket'),str) or not Path(site['local_socket']).is_absolute():raise PolicyError('local_socket must be absolute')
        if len(site['local_socket'].encode())>90:raise PolicyError('local_socket is too long for the private Unix gateway/control sockets (maximum 90 UTF-8 bytes)')
        if not isinstance(site.get('wan_address'),str) or any(x in site['wan_address'] for x in '/;#?\n'):raise PolicyError('invalid WAN address')
        if site.get('backend_role','local') not in {'local','external'}:raise PolicyError('invalid backend role')
        flows=site.get('flow_addresses',{})
        if not isinstance(flows,dict):raise PolicyError('flow_addresses must be a mapping')
        for klass,addresses in flows.items():
            if klass not in data.get('classes',{}) or not isinstance(addresses,dict) or set(addresses)-CAPABILITIES.keys():raise PolicyError('invalid class flow address')
            if any(not isinstance(v,str) or not re.fullmatch(r'[A-Za-z0-9_.:%-]+',v) for v in addresses.values()):raise PolicyError('invalid class endpoint address')

        for field in ('wan_addresses','listen_addresses'):
            values=site.get(field,{})
            if not isinstance(values,dict) or set(values)-CAPABILITIES.keys():raise PolicyError('invalid mode-specific addresses')
            for value in values.values():
                addresses=value if field=='listen_addresses' else [value]
                if not isinstance(addresses,list) or not addresses:raise PolicyError('listen addresses must be a nonempty list')
                for address in addresses:
                    if not isinstance(address,str) or not re.fullmatch(r'[A-Za-z0-9_.:%-]+',address):raise PolicyError('invalid WAN endpoint address')
    if len({s['local_socket'] for s in sites.values()})!=2:raise PolicyError('site sockets must be distinct')
    if type(data.get('logical_domain')) is not int or not 0<=data['logical_domain']<2**32-1:raise PolicyError('invalid logical domain')
    network=data.get('network',{})
    if not isinstance(network,dict):raise PolicyError('network must be a mapping')
    allowed_network={'sites','priority_control','bandwidth_mbps','management_interfaces','peers','qos_interfaces','scheduler','congestion_control','class_isolation','handshake_timeout_ms','link_class_selection','port_pool','protocols','automatic_classification','peer_discovery'}
    def check_network(value,per_site=False):
        if not isinstance(value,dict) or set(value)-(allowed_network-{'sites'} if per_site else allowed_network):raise PolicyError('unsupported network settings')
        if value.get('class_isolation','strict') not in {'shared','strict'}:raise PolicyError('class_isolation must be shared or strict')
        if type(value.get('link_class_selection',False)) is not bool:raise PolicyError('link_class_selection must be boolean')
        if type(value.get('automatic_classification',False)) is not bool:raise PolicyError('automatic_classification must be boolean')
        if 'peer_discovery' in value:
            from .peer_discovery import validate_settings
            try:validate_settings(value['peer_discovery'])
            except (ValueError,KeyError,TypeError) as error:raise PolicyError(str(error)) from error
        if type(value.get('handshake_timeout_ms',5000)) is not int or not 1000<=value.get('handshake_timeout_ms',5000)<=60000:raise PolicyError('WAN handshake_timeout_ms must be 1000..60000; this is not a ROS Action/Nav2 Service timeout')
        if type(value.get('priority_control',True)) is not bool:raise PolicyError('priority_control must be boolean')
        bandwidth=value.get('bandwidth_mbps',100)
        if type(bandwidth) not in (int,float) or not math.isfinite(bandwidth) or bandwidth<=0:raise PolicyError('invalid link bandwidth')
        for field in ('management_interfaces','qos_interfaces'):
            if field in value and (not isinstance(value[field],list) or any(not isinstance(i,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}',i) for i in value[field])):raise PolicyError('invalid interface list')
        for peer in value.get('peers',[]):
            if not isinstance(peer,dict) or set(peer)!={'interface','address'}:raise PolicyError('peer requires interface and address')
            if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}',str(peer['interface'])) or not re.fullmatch(r'[A-Za-z0-9_.:%-]+',str(peer['address'])):raise PolicyError('invalid peer probe')
        for field in ('scheduler','congestion_control'):
            if field in value and (not isinstance(value[field],str) or not re.fullmatch(r'[a-z0-9_]+',value[field])):raise PolicyError('invalid backend '+field)
    check_network(network)
    if set(network.get('sites',{}))-sites.keys():raise PolicyError('unknown network site')
    for value in network.get('sites',{}).values():check_network(value,True)
    deployment=data.get('deployment')
    if deployment:
        if set(deployment)!={'coordinator_site','peer_site','url','token_file','ssh'} or deployment['coordinator_site'] not in sites or deployment['peer_site'] not in sites or deployment['coordinator_site']==deployment['peer_site']:raise PolicyError('invalid peer deployment')
        ssh=deployment['ssh']
        if set(ssh)-{'user','address','identity_file','known_hosts_file','host_key_alias'} or not {'user','address','identity_file','known_hosts_file'}<=ssh.keys():raise PolicyError('invalid pinned SSH deployment')
        if not re.fullmatch(r'[a-zA-Z0-9_.-]+',ssh['user']) or not re.fullmatch(r'[A-Za-z0-9_.:%-]+',ssh['address']):raise PolicyError('invalid SSH endpoint')
        for field in ('identity_file','known_hosts_file'):
            if not Path(ssh[field]).is_absolute():raise PolicyError('SSH paths must be absolute')
        from urllib.parse import urlparse
        url=urlparse(deployment['url'])
        if url.scheme!='http' or url.hostname not in {'127.0.0.1','::1','localhost'}:raise PolicyError('peer API must be loopback behind pinned SSH')
        if not Path(deployment['token_file']).is_absolute():raise PolicyError('token path must be absolute')
    classes=data.get('classes',{})
    class_selection=network.get('link_class_selection',False)
    if not 1<=len(classes)<=(32 if class_selection else 7):raise PolicyError('at most 32 explicit link classes (legacy priority selection: seven); user priorities remain 1..7')
    slots=set();ports=set()
    for name,c in classes.items():
        if not isinstance(c,dict):raise PolicyError('class must be a mapping')
        unsupported=set(c)-{'priority','reliability','port','dscp','express','maximum_frequency_hz','bandwidth_limit_mbps','congestion_control','queue_size','mode','allowed_paths','scheduler','transport_congestion_control','redundancy','redundancy_scope','reinjection'}
        if unsupported:raise PolicyError('unsupported class fields: '+','.join(sorted(unsupported)))
        effective_mode=c.get('mode',data['mode'])
        if effective_mode not in CAPABILITIES:raise PolicyError('unsupported class mode')
        paths=c.get('allowed_paths',[])
        if not isinstance(paths,list) or len(paths)!=len(set(paths)) or len(paths)>8 or any(not isinstance(v,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,63}',v) for v in paths):raise PolicyError('invalid class allowed_paths')
        if type(c.get('redundancy',False)) is not bool:raise PolicyError('redundancy must be boolean')
        if c.get('redundancy'):raise PolicyError('MQVPN 0.19.2 RAW UDP duplication breaks the Zenoh UDP handshake (duplicate InitSyn); use stream reinjection or an available backend scheduler instead')
        if c.get('reinjection','off') not in {'off','deadline','idle'}:raise PolicyError('unsupported reinjection')
        if c.get('redundancy_scope','client_upload')!='client_upload':raise PolicyError('MQVPN 0.19.2 packet redundancy supports client_upload only')
        if c.get('redundancy') and c.get('redundancy_scope')!='client_upload':raise PolicyError('acknowledge redundancy_scope: client_upload; server UDP duplication is unsupported')
        if c.get('redundancy') and effective_mode!='mpquic':raise PolicyError('packet redundancy is only provided by MQVPN MPQUIC')
        if c.get('redundancy') and c['reliability']!='best_effort':raise PolicyError('MQVPN redundant mode protects the client UDP upload lane; use reinjection for streams')
        if c.get('reinjection','off')!='off' and effective_mode not in {'quic_single','mpquic'}:raise PolicyError('reinjection requires MQVPN')
        for setting in ('scheduler','transport_congestion_control'):
            if setting in c and (not isinstance(c[setting],str) or not re.fullmatch(r'[a-z0-9_]+',c[setting])):raise PolicyError('invalid transport selector')
        if effective_mode=='tcp_single' and any(k in c for k in ('scheduler','transport_congestion_control')):raise PolicyError('Direct has no scheduler or congestion selector')
        if type(c.get('express',False)) is not bool:raise PolicyError('express must be boolean')
        if 'queue_size' in c and (type(c['queue_size']) is not int or not 1<=c['queue_size']<=16):raise PolicyError('Zenoh 1.10.1 WAN queue_size must be 1..16 batches')
        if c.get('congestion_control','block' if c.get('reliability')=='reliable' else 'drop') not in {'block','drop'}:raise PolicyError('unsupported congestion control')
        if not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}',name):raise PolicyError('invalid class id')
        if type(c.get('priority')) is not int or c['priority'] not in PRIORITIES or (c['priority'] in slots and not class_selection):raise PolicyError('class priorities must be in 1..7; duplicate priorities require explicit link class selection')
        slots.add(c['priority'])
        if c.get('reliability') not in {'reliable','best_effort','inherit'}:raise PolicyError('invalid WAN reliability')
        if type(c.get('dscp')) is not int or not 0<=c['dscp']<=63:raise PolicyError('invalid DSCP')
        if type(c.get('port')) is not int or not 1024<=c['port']<=65535 or c['port'] in ports:raise PolicyError('ports must be distinct and unprivileged')
        ports.add(c['port'])
        for key in ['maximum_frequency_hz','bandwidth_limit_mbps']:
            value=c.get(key)
            if value is not None and (type(value) not in (int,float) or not math.isfinite(value) or value<=0):raise PolicyError('invalid '+key)
        if effective_mode=='mptcp' and c['reliability'] in {'best_effort','inherit'} and data.get('allow_reliable_wan_for_best_effort') is not True:
            raise PolicyError('MPTCP does not implement datagram Best Effort; choose QUIC/UDP or explicitly acknowledge reliable-WAN compatibility')
    independent=any(c.get('allowed_paths') or c.get('mode',data['mode'])!=data['mode'] for c in classes.values()) or any(s.get('flow_addresses') for s in sites.values())
    for c in classes.values():
        if not class_selection and c.get('bandwidth_limit_mbps') is not None and sum(other['dscp']==c['dscp'] for other in classes.values())>1:
            raise PolicyError('independent class bandwidth policing requires a distinct DSCP for each limited class')
    if independent and network.get('class_isolation','strict')!='strict':
        raise PolicyError('per-class backends, path selection and tunnel addresses require network.class_isolation: strict')
    rules=data.get('rules',[])
    if not isinstance(rules,list):raise PolicyError('rules must be a list')
    seen=set()
    for rule in rules:
        if not isinstance(rule,dict):raise PolicyError('rule must be a mapping')
        unsupported=set(rule)-{'kind','name','class','from','to','allow','bidirectional','timeout_ms'}
        if unsupported:raise PolicyError('unsupported rule fields: '+','.join(sorted(unsupported)))
        if type(rule.get('bidirectional',False)) is not bool:raise PolicyError('bidirectional must be boolean')
        if 'timeout_ms' in rule and (type(rule['timeout_ms']) is not int or not 1<=rule['timeout_ms']<=3600000):raise PolicyError('timeout_ms must be an integer in 1..3600000')
        if 'timeout_ms' in rule and rule.get('kind')=='topic':raise PolicyError('Topic does not have an RPC timeout')
        if rule.get('kind') not in {'topic','service','action'}:raise PolicyError('invalid ROS communication kind')
        name=rule.get('name','')
        if not isinstance(name,str) or not re.fullmatch(r'/(?:[A-Za-z_][A-Za-z0-9_]*)(?:/[A-Za-z_][A-Za-z0-9_]*)*',name):raise PolicyError('use a resolved, exact ROS name')
        identity=(rule['kind'],name)
        if identity in seen:raise PolicyError('duplicate ROS policy rule')
        seen.add(identity)
        if type(rule.get('allow',True)) is not bool:raise PolicyError('allow must be boolean')
        if rule.get('class') not in classes:raise PolicyError('unknown communication class')
        if rule.get('from') not in sites or rule.get('to') not in sites or rule['from']==rule['to']:raise PolicyError('invalid communication direction')
        if rule['kind'] in {'action','service'} and classes[rule['class']]['reliability'] not in {'reliable','inherit'}:raise PolicyError('RPC requires a reliable WAN class')
    return data


def load(path):return validate(yaml.safe_load(Path(path).read_text()))


def expand_rules(data):
    """Action names expand to ROS-standard 3 Services + 2 Topics."""
    result=[]
    for rule in data['rules']:
        if not rule.get('allow',True):continue
        pairs=[(rule['from'],rule['to'])]
        if rule.get('bidirectional',False):pairs.append((rule['to'],rule['from']))
        for source,target in pairs:
            row=dict(rule,source=source,target=target)
            if rule['kind']!='action':result.append(row);continue
            for suffix in ('send_goal','cancel_goal','get_result'):
                result.append(dict(row,kind='service',name=rule['name']+'/_action/'+suffix))
            for suffix in ('feedback','status'):
                result.append(dict(row,kind='topic',name=rule['name']+'/_action/'+suffix,source=target,target=source))
    return result
