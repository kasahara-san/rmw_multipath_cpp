"""Derive internal class ports and DSCP from the existing YAML class definitions."""
import hashlib,json,re

# Linux CAKE diffserv8 tins 6..0; reserve network-control tin 7.
# Source: Linux v6.8 net/sched/sch_cake.c, diffserv8[].
DSCP={1:46,2:16,3:18,4:34,5:0,6:10,7:1}


def allocate(classes,pool,occupied=(),previous=None):
    if not isinstance(pool,dict):raise ValueError('port pool must be a mapping')
    start=pool.get('start',28000);end=pool.get('end',28999)
    if type(start) is not int or type(end) is not int or not 1024<=start<=end<=65535 or end-start<31:
        raise ValueError('port pool requires at least 32 unprivileged ports')
    if set(pool)-{'start','end'}:raise ValueError('unsupported port pool setting')
    used=set(occupied);result={};previous=previous or {}
    for name,c in classes.items():
        if 'port' in c:
            port=c['port']
            if type(port) is not int or port in used:raise ValueError('configured port conflicts with another reservation')
            used.add(port);result[name]=port
    for name,c in sorted(classes.items()):
        if name in result:continue
        signature=json.dumps([name,c.get('priority'),c.get('reliability'),c.get('mode')],separators=(',',':'))
        candidate=previous.get(name)
        if type(candidate) is not int or not start<=candidate<=end or candidate in used:
            candidate=start+int(hashlib.sha256(signature.encode()).hexdigest()[:8],16)%(end-start+1)
            for offset in range(end-start+1):
                port=start+(candidate-start+offset)%(end-start+1)
                if port not in used:candidate=port;break
            else:raise ValueError('approved port pool exhausted')
        used.add(candidate);result[name]=candidate
    return result


def normalize(data):
    classes=data.get('classes',{})
    if not isinstance(classes,dict) or not all(isinstance(c,dict) for c in classes.values()):return
    automatic=any(isinstance(c,dict) and ('port' not in c or 'dscp' not in c) for c in classes.values())
    network=data.get('network',{})
    if not isinstance(network,dict):return
    automatic=automatic or network.get('automatic_classification',False)
    if automatic:
        network=data.setdefault('network',{})
        network['automatic_classification']=True
    if automatic or 'port_pool' in network:
        ports=allocate(classes,network.get('port_pool',{}))
    if automatic:
        network=data.setdefault('network',{})
        network.setdefault('link_class_selection',True)
        for name,c in classes.items():
            c.setdefault('port',ports[name])
            if c.get('priority') in DSCP:c['dscp']=DSCP[c['priority']]
    protocols=network.get('protocols',{})
    if not isinstance(protocols,dict) or set(protocols)-{'mptcp','mpquic'}:raise ValueError('protocols supports mptcp and mpquic')
    for protocol,settings in protocols.items():
        if not isinstance(settings,dict) or set(settings)-{'scheduler','congestion_control'}:raise ValueError('invalid protocol settings')
        if any(not isinstance(v,str) or not re.fullmatch(r'[a-z0-9_]+',v) for v in settings.values()):raise ValueError('invalid protocol scheduler/congestion control')
    if protocols and any(any(k in c for k in ('scheduler','transport_congestion_control')) for c in classes.values()):
        raise ValueError('use one common scheduler/congestion control per protocol')
