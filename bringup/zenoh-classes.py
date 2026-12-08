#!/usr/bin/env python3
"""Private, wire-compatible class selection. Applied only to pinned SDK copies."""
from pathlib import Path
import difflib,re


def apply(base,patch_file):
 root=Path(base);original={}
 def change(relative,transform):
  p=root/relative;s=p.read_text();original.setdefault(p,s);p.write_text(transform(s))
 def replace(s,old,new,count=1):
  if s.count(old)!=count:raise ValueError(('class patch mismatch',old,s.count(old)))
  return s.replace(old,new)
 # This field is local routing metadata. NetworkMessage/codec and every
 # on-wire QoS bit remain unchanged, including user priorities 1..7.
 field='multipath_class: None,\n'
 for relative in ['commons/zenoh-protocol/src/network/mod.rs','zenoh/src/net/primitives/mux.rs','zenoh/src/net/tests/regions/mod.rs']:
  change(relative,lambda s:re.sub(r'(NetworkMessageMut \{\n)(\s*)',lambda m:m[1]+m[2]+field+m[2],s))
 change('commons/zenoh-protocol/src/network/mod.rs',lambda s:replace(s,
  "pub struct NetworkMessageMut<'a> {\n", "pub struct NetworkMessageMut<'a> {\n    pub multipath_class: Option<u16>,\n"))
 p=root/'commons/zenoh-protocol/src/network/mod.rs';s=p.read_text();i=s.index("impl NetworkMessageMut<'_>");s=s[:i]+s[i:].replace('multipath_class: None,','multipath_class: self.multipath_class,',1);p.write_text(s)
 change('commons/zenoh-config/src/qos.rs',lambda s:replace(s,'pub struct QosOverwrites {\n',
  'pub struct QosOverwrites {\n    /// Local endpoint class, never serialized into the network protocol.\n    pub multipath_class: Option<u16>,\n'))
 change('commons/zenoh-config/src/qos.rs',lambda s:replace(s,'pub enum QosOverwriteMessage {\n',
  'pub enum QosOverwriteMessage {\n    Reply,\n'))
 relative='zenoh/src/net/routing/interceptor/qos_overwrite.rs'
 p=root/relative;s=p.read_text();original.setdefault(p,s)
 s=replace(s,'    core::Priority,','    core::{Priority, WireExpr},')
 s=replace(s,'                QosOverwriteMessage::Query => filter.query = true,',
  '                QosOverwriteMessage::Query => filter.query = true,\n                QosOverwriteMessage::Reply => filter.reply = true,')
 s=replace(s,'        filter.qos = conf.qos;', '        filter.reply = conf.overwrite.multipath_class.is_some();\n        filter.qos = conf.qos;')
 needle='''        match &mut msg.body {
            NetworkBodyMut::Request(Request { ext_qos, .. }) => {'''
 s=replace(s,needle,'''        if let Some(class) = self.overwrite.multipath_class {
            // Class data links deliberately do not share sequence or
            // defragmentation state. Expand the selected data message so it
            // cannot depend on a resource declaration ordered on the control
            // link arriving first.
            let full_expr = ctx.full_expr(msg).map(str::to_owned);
            if let Some(full_expr) = full_expr {
                let wire_expr = WireExpr::empty()
                    .with_suffix(full_expr.as_str())
                    .to_owned();
                match &mut msg.body {
                    NetworkBodyMut::Push(push) => push.wire_expr = wire_expr,
                    NetworkBodyMut::Request(request) => request.wire_expr = wire_expr,
                    NetworkBodyMut::Response(response) => response.wire_expr = wire_expr,
                    _ => {}
                }
            }
            msg.multipath_class = Some(class);
        }

'''+needle)
 p.write_text(s)
 s=replace(s,'            NetworkBodyMut::Response(_) => {}',
  '            NetworkBodyMut::Response(Response { ext_qos, .. }) => {\n                self.overwrite_qos(QosOverwriteMessage::Reply, ext_qos);\n            }')
 p.write_text(s)
 relative='io/zenoh-transport/src/unicast/universal/tx.rs';p=root/relative;s=p.read_text();original.setdefault(p,s)
 needle='''        let selection = if guarded && data_message {'''
 replacement='''        // multipath_class is local Router metadata.  It selects a WAN
        // endpoint only while scheduling onto a transport that actually owns
        // priority-scoped network links.  A message received from WAN keeps
        // this metadata while the Router forwards it to a local ROS session;
        // applying the WAN port lookup to that Unix transport would drop the
        // message before it reached the application.
        let class_transport = guarded && transport_links.get_links().iter().any(|tl| {
            tl.link.config.priorities.is_some()
                && matches!(tl.link.link.get_dst().protocol().as_str(), "tcp" | "udp")
        });
        let selection = if class_transport && msg.multipath_class.is_some() {
            let class = msg.multipath_class.unwrap();
            static CLASS_COMPAT: std::sync::OnceLock<Vec<u16>> = std::sync::OnceLock::new();
            let compat = CLASS_COMPAT.get_or_init(|| std::env::var("RMW_MULTIPATH_RELIABLE_COMPAT_CLASSES")
                .unwrap_or_default().split(',').filter_map(|v| v.parse().ok()).collect());
            transport_links.get_links().iter().enumerate().filter_map(|(index, tl)| {
                // The listening port is an explicit local class identifier.
                // Use direction, never an arbitrary ephemeral source port.
                let locator = match tl.link.config.direction {
                    crate::unicast::link::TransportLinkUnicastDirection::Inbound => tl.link.link.get_src(),
                    crate::unicast::link::TransportLinkUnicastDirection::Outbound => tl.link.link.get_dst(),
                };
                let port = locator.address().as_str().rsplit_once(':').and_then(|(_, p)| p.parse::<u16>().ok());
                if port != Some(class) {return None;}
                let r = tl.link.config.reliability.unwrap_or(Reliability::from(tl.link.link.is_reliable()));
                // An explicit class port is stronger than the endpoint's
                // priority hint.  Correlated protocol finals can retain the
                // protocol control priority while still requiring this link.
                let mismatch = r != Reliability::from(msg.is_reliable());
                if mismatch && !compat.contains(&class) {return None;}
                Some(((mismatch as u8, index), index))
            }).min().map(|(_, index)| index)
        } else if guarded && data_message {'''
 s=replace(s,needle,replacement);p.write_text(s)

 # Preserve the selected class on receive as local-only metadata.  This lets
 # the Router return ResponseFinal and DeclareFinal on the same ordered link
 # as the corresponding incoming Request/Interest without changing Zenoh's
 # wire format.
 relative='io/zenoh-transport/src/unicast/universal/rx.rs';p=root/relative;s=p.read_text();original.setdefault(p,s)
 s=replace(s,'        #[cfg(feature = "shared-memory")] link: &TransportLinkUnicastRx,',
  '        link: &TransportLinkUnicastRx,',3)
 s=re.sub(r'(?m)^(\s*)#\[cfg\(feature = "shared-memory"\)\]\n\1link,',r'\1link,',s)
 needle='''        #[cfg(feature = "stats")]
        stats.inc_network_message(
            zenoh_stats::Rx,
            zenoh_protocol::network::NetworkMessageExt::as_ref(&msg),
        );'''
 replacement=needle+'''
        if std::env::var("RMW_MULTIPATH_CLASS_LINKS").is_ok_and(|v| v == "1") {
            let locator = match link.config.direction {
                crate::unicast::link::TransportLinkUnicastDirection::Inbound => link.link.get_src(),
                crate::unicast::link::TransportLinkUnicastDirection::Outbound => link.link.get_dst(),
            };
            if matches!(locator.protocol().as_str(), "tcp" | "udp") {
                msg.multipath_class = locator.address().as_str().rsplit_once(':')
                    .and_then(|(_, port)| port.parse::<u16>().ok());
            }
        }'''
 s=replace(s,needle,replacement);p.write_text(s)

 # Correlate request IDs with their receive class so ResponseFinal retains the
 # request link. Interest/Declare routing state remains on one reliable
 # control link; receive-side correlation only keeps its finals there too.
 relative='zenoh/src/net/primitives/mux.rs';p=root/relative;s=p.read_text();original.setdefault(p,s)
 s=replace(s,'use std::{\n    any::Any,\n    cell::OnceCell,\n    sync::{Arc, OnceLock},\n};',
 '''use std::{
    any::Any,
    cell::OnceCell,
    collections::HashMap,
    sync::{Arc, Mutex, OnceLock},
    time::{Duration, Instant},
};''')
 s=replace(s,'    core::Reliability,','    core::{Reliability, ZenohIdProto},')
 marker='''use crate::net::routing::{
    dispatcher::face::{Face, WeakFace},'''
 helpers='''
#[derive(Clone, Copy)]
struct MultipathCorrelation {
    class: u16,
    observed: Instant,
}

static MULTIPATH_CORRELATIONS: OnceLock<Mutex<HashMap<(String, u8, u32), MultipathCorrelation>>> = OnceLock::new();

pub(crate) fn remember_multipath_correlation(zid: ZenohIdProto, kind: u8, id: u32, class: u16) {
    let mut rows = MULTIPATH_CORRELATIONS.get_or_init(|| Mutex::new(HashMap::new())).lock().unwrap();
    let now = Instant::now();
    rows.retain(|_, row| now.duration_since(row.observed) < Duration::from_secs(600));
    rows.insert((zid.to_string(), kind, id), MultipathCorrelation {class, observed: now});
}

fn multipath_correlation(zid: ZenohIdProto, kind: u8, id: u32, remove: bool) -> Option<u16> {
    let mut rows = MULTIPATH_CORRELATIONS.get_or_init(|| Mutex::new(HashMap::new())).lock().unwrap();
    let key = (zid.to_string(), kind, id);
    if remove {rows.remove(&key).map(|row| row.class)} else {rows.get(&key).map(|row| row.class)}
}

'''
 s=replace(s,marker,helpers+marker)
 needle='''    fn send_interest(&self, ctx: RoutingContext<&mut Interest>) -> bool {
        let interest_id = ctx.msg.id;

        let mut msg = NetworkMessageMut {
            multipath_class: None,
            body: NetworkBodyMut::Interest(ctx.msg),
            reliability: Reliability::Reliable,
        };
        let mut ctx = RoutingContext {
            msg: (),
            full_expr: ctx.full_expr,
        };

        if self.interceptor.load().intercept(&mut msg, &mut ctx) {
            self.handler.schedule(msg).unwrap_or(false)'''
 replacement='''    fn send_interest(&self, ctx: RoutingContext<&mut Interest>) -> bool {
        let interest_id = ctx.msg.id;
        let final_interest = matches!(&ctx.msg.mode,
            zenoh_protocol::network::interest::InterestMode::Final);
        let correlated = final_interest.then(|| self.handler.get_zid().ok().and_then(|zid|
            multipath_correlation(zid, 2, interest_id, true))).flatten();

        let mut msg = NetworkMessageMut {
            multipath_class: correlated,
            body: NetworkBodyMut::Interest(ctx.msg),
            reliability: Reliability::Reliable,
        };
        let mut ctx = RoutingContext {
            msg: (),
            full_expr: ctx.full_expr,
        };

        if self.interceptor.load().intercept(&mut msg, &mut ctx) {
            if !final_interest {
                if let (Some(class), Ok(zid)) = (msg.multipath_class, self.handler.get_zid()) {
                    remember_multipath_correlation(zid, 2, interest_id, class);
                }
            }
            self.handler.schedule(msg).unwrap_or(false)'''
 if s.count(needle)!=2:raise ValueError(('class patch mismatch',needle,s.count(needle)))
 s=s.replace(needle,replacement,1)
 needle='''    fn send_declare(&self, ctx: RoutingContext<&mut Declare>) -> bool {
        let mut msg = NetworkMessageMut {
            multipath_class: None,'''
 replacement='''    fn send_declare(&self, ctx: RoutingContext<&mut Declare>) -> bool {
        let correlated = ctx.msg.interest_id.and_then(|id| self.handler.get_zid().ok().and_then(|zid|
            multipath_correlation(zid, 1, id, matches!(&ctx.msg.body, zenoh_protocol::network::DeclareBody::DeclareFinal(_)))));
        let mut msg = NetworkMessageMut {
            multipath_class: correlated,'''
 if s.count(needle)!=2:raise ValueError(('class patch mismatch',needle,s.count(needle)))
 s=s.replace(needle,replacement,1)
 needle='''    fn send_response(&self, msg: &mut Response) -> bool {
        let msg = NetworkMessageMut {
            multipath_class: None,'''
 replacement='''    fn send_response(&self, msg: &mut Response) -> bool {
        let correlated = self.handler.get_zid().ok().and_then(|zid|
            multipath_correlation(zid, 0, msg.rid, false));
        let msg = NetworkMessageMut {
            multipath_class: correlated,'''
 if s.count(needle)!=2:raise ValueError(('class patch mismatch',needle,s.count(needle)))
 s=s.replace(needle,replacement,1)
 needle='''    fn send_response_final(&self, msg: &mut ResponseFinal) -> bool {
        let msg = NetworkMessageMut {
            multipath_class: None,'''
 replacement='''    fn send_response_final(&self, msg: &mut ResponseFinal) -> bool {
        let correlated = self.handler.get_zid().ok().and_then(|zid|
            multipath_correlation(zid, 0, msg.rid, true));
        let msg = NetworkMessageMut {
            multipath_class: correlated,'''
 if s.count(needle)!=2:raise ValueError(('class patch mismatch',needle,s.count(needle)))
 s=s.replace(needle,replacement,1);p.write_text(s)

 relative='zenoh/src/net/primitives/demux.rs';p=root/relative;s=p.read_text();original.setdefault(p,s)
 s=replace(s,'use super::Primitives;','use super::{mux::remember_multipath_correlation, Primitives};')
 needle='''        if has_interceptor(&self.interceptor) {'''
 replacement='''        match &msg.body {
            NetworkBodyMut::Request(request) => if let Some(class) = msg.multipath_class {
                // Mux::handler.get_zid() identifies the remote transport
                // peer. Use the same identity here; `self.zid` is this
                // Router's own id and can never match the reply-side lookup.
                remember_multipath_correlation(self.face.state.zid, 0, request.id, class);
            },
            NetworkBodyMut::Interest(interest) => if let Some(class) = msg.multipath_class {
                remember_multipath_correlation(self.face.state.zid, 1, interest.id, class);
            },
            _ => {}
        }

        if has_interceptor(&self.interceptor) {'''
 s=replace(s,needle,replacement,1);p.write_text(s)
 # Every explicit endpoint class owns its transport sequence and defragmentation
 # state. Upstream multilink shares this state because it selects one link per
 # priority. Class routing deliberately selects several links for the same ROS
 # priority; shared state then creates a permanent hole if one class pipeline
 # reserves or drops a frame. Protocol state and correlated RPC traffic stay on
 # the reliable control class, so independent class sequence spaces are safe.
 relative='io/zenoh-transport/src/unicast/link.rs'
 change(relative,lambda s:replace(s,'pub(crate) struct TransportLinkUnicast {\n',
  'pub(crate) struct TransportLinkUnicast {\n    pub(crate) multipath_rx: Option<Arc<[crate::common::priority::TransportPriorityRx]>>,\n'))
 change(relative,lambda s:replace(s,'        config.batch.mtu = link.get_mtu().min(config.batch.mtu);\n        Self {\n',
  '        config.batch.mtu = link.get_mtu().min(config.batch.mtu);\n        Self {\n            multipath_rx: None,\n'))
 change(relative,lambda s:replace(s,'        TransportLinkUnicastRx {\n',
  '        TransportLinkUnicastRx {\n            multipath_rx: self.multipath_rx.clone(),\n'))
 change(relative,lambda s:replace(s,'pub(crate) struct TransportLinkUnicastRx {\n',
  'pub(crate) struct TransportLinkUnicastRx {\n    pub(crate) multipath_rx: Option<Arc<[crate::common::priority::TransportPriorityRx]>>,\n'))
 relative='io/zenoh-transport/src/unicast/universal/link.rs'
 change(relative,lambda s:replace(s,'        link: TransportLinkUnicast,\n        priority_tx: &[TransportPriorityTx],\n',
  '        mut link: TransportLinkUnicast,\n        priority_tx: &[TransportPriorityTx],\n        priority_rx: Option<Arc<[crate::common::priority::TransportPriorityRx]>>,\n'))
 change(relative,lambda s:replace(s,'        assert!(!priority_tx.is_empty());\n',
  '        assert!(!priority_tx.is_empty());\n        link.multipath_rx = priority_rx;\n'))
 relative='io/zenoh-transport/src/unicast/universal/transport.rs'
 needle='''        // Wrap the link
        let (link, ack, associated_link) = link.unpack();'''
 replacement='''        // Explicit endpoint classes need independent sequence and
        // defragmentation state. The upstream shared state is valid only while
        // one link is selected for each priority.
        let channels: ZResult<_> = (|| {
            let isolated = std::env::var("RMW_MULTIPATH_CLASS_LINKS").is_ok_and(|v| v == "1")
                && matches!(link.link.link.get_dst().protocol().as_str(), "tcp" | "udp");
            if !isolated { return Ok(None); }
            let mut tx = Vec::new();
            let mut rx = Vec::new();
            for _ in 0..Priority::NUM {
                let channel = TransportPriorityTx::make(self.config.sn_resolution)?;
                channel.sync(PrioritySn {reliable: self.config.tx_initial_sn,
                    best_effort: self.config.tx_initial_sn})?;
                tx.push(channel);
                let channel = TransportPriorityRx::make(self.config.sn_resolution,
                    self.manager.config.defrag_buff_size)?;
                channel.sync(PrioritySn {reliable: other_initial_sn,
                    best_effort: other_initial_sn})?;
                rx.push(channel);
            }
            Ok(Some((tx, Arc::<[TransportPriorityRx]>::from(rx))))
        })();
        let channels = match channels {
            Ok(channels) => channels,
            Err(error) => {
                let (l, asl) = link.fail();
                return Err((error, l, asl, close::reason::GENERIC));
            }
        };
        let priority_tx = channels.as_ref().map(|c| c.0.as_slice()).unwrap_or(&self.priority_tx);
        let priority_rx = channels.as_ref().map(|c| c.1.clone());
        // Wrap the link
        let (link, ack, associated_link) = link.unpack();'''
 change(relative,lambda s:replace(s,needle,replacement))
 change(relative,lambda s:replace(s,'TransportLinkUnicastUniversal::new(self, link, &self.priority_tx)',
  'TransportLinkUnicastUniversal::new(self, link, priority_tx, priority_rx.clone())'))
 change(relative,lambda s:replace(s,'TransportLinkUnicastUniversal::new(self, l, &self.priority_tx)',
  'TransportLinkUnicastUniversal::new(self, l, priority_tx, priority_rx.clone())'))
 relative='io/zenoh-transport/src/unicast/universal/rx.rs';p=root/relative;s=p.read_text()
 s=s.replace('&self.priority_rx[priority as usize]','&link.multipath_rx.as_deref().unwrap_or(&self.priority_rx)[priority as usize]')
 s=s.replace('&self.priority_rx[qos.priority() as usize]','&link.multipath_rx.as_deref().unwrap_or(&self.priority_rx)[qos.priority() as usize]')
 s=s.replace('&self.priority_rx[0]','&link.multipath_rx.as_deref().unwrap_or(&self.priority_rx)[0]')
 p.write_text(s)
 relative='zenoh/src/api/session.rs'
 method='''    /// Recover an endpoint class without closing same-priority siblings.
    /// Class ports are reserved at both peers; local Unix links are excluded.
    #[doc(hidden)]
    pub fn multipath_close_class_links(&self, port: u16) -> ZResult<usize> {
        if port < 1024 {return Err("invalid multipath class port".into());}
        let runtime = self.runtime().static_runtime().ok_or("session has no static runtime")?;
        let manager = runtime.manager().clone();
        let transports = manager.get_transports_unicast_blocking();
        let network_before = transports.iter().map(|transport|
            transport.get_links().unwrap_or_default().into_iter().filter(|link|
                matches!(link.dst.protocol().as_str(), "tcp" | "udp")).count()).sum::<usize>();
        let affected: Vec<_> = transports.into_iter().filter_map(|transport| {
            let links = transport.get_links().unwrap_or_default();
            let count = links.iter().filter(|link| {
                matches!(link.dst.protocol().as_str(), "tcp" | "udp") &&
                [&link.src, &link.dst].iter().any(|locator|
                    locator.address().as_str().rsplit_once(':')
                        .and_then(|(_, p)| p.parse::<u16>().ok()) == Some(port))
            }).count();
            (count > 0).then_some((transport, count))
        }).collect();
        let scheduled = affected.iter().map(|(_, count)| count).sum();
        if !affected.is_empty() {
            zenoh_runtime::ZRuntime::Application.spawn(async move {
                // A class link owns private sequence state, but its routing
                // face and expression mappings belong to the peer transport.
                // Rebuild that native unit atomically; rotating only a child
                // link can leave existing publishers on stale sequence/face
                // state even after the locator returns.
                for (transport, _) in affected {
                    if let Err(error) = transport.close().await {
                        tracing::warn!("Multipath endpoint peer recovery failed: {}", error);
                    }
                }
                for _ in 0..1200 {
                    tokio::time::sleep(std::time::Duration::from_millis(50)).await;
                    let links: Vec<_> = manager.get_transports_unicast().await.into_iter()
                        .flat_map(|transport| transport.get_links().unwrap_or_default()).filter(|link|
                            matches!(link.dst.protocol().as_str(), "tcp" | "udp")).collect();
                    let restored = links.iter().filter(|link|
                        [&link.src, &link.dst].iter().any(|locator|
                            locator.address().as_str().rsplit_once(':')
                                .and_then(|(_, p)| p.parse::<u16>().ok()) == Some(port))).count();
                    if links.len() >= network_before && restored >= scheduled {return;}
                }
                tracing::warn!("Multipath endpoint peer recovery did not restore every class link");
            });
        }
        Ok(scheduled)
    }

'''
 change(relative,lambda s:replace(s,'    pub(crate) fn runtime(&self) -> &GenericRuntime {',
  method+'    pub(crate) fn runtime(&self) -> &GenericRuntime {'))

 # Zenoh's upstream ingress ACL intentionally lets an undeclaration without
 # ext_wire_expr reach routing even when it denied the matching declaration.
 # Routing then emits an ERROR for every filtered ROS entity at node teardown.
 # Remember denied IDs per transport and consume exactly their matching
 # undeclarations; allowed declarations and undeclarations are unchanged.
 relative='zenoh/src/net/routing/interceptor/access_control.rs'
 p=root/relative;s=p.read_text();original.setdefault(p,s)
 s=replace(s,'use std::{any::Any, collections::HashSet, iter, sync::Arc};',
  'use std::{any::Any, collections::HashSet, iter, sync::{Arc, Mutex}};')
 s=replace(s,'''struct IngressAclEnforcer {
    policy_enforcer: Arc<PolicyEnforcer>,''','''struct IngressAclEnforcer {
    policy_enforcer: Arc<PolicyEnforcer>,
    blocked_declarations: Mutex<HashSet<(u8, u32)>>,''')
 s=replace(s,'''        let ingress_interceptor = Box::new(IngressAclEnforcer {
            policy_enforcer: self.enforcer.clone(),''','''        let ingress_interceptor = Box::new(IngressAclEnforcer {
            policy_enforcer: self.enforcer.clone(),
            blocked_declarations: Mutex::new(HashSet::new()),''')
 needle='''    fn intercept(&self, msg: &mut NetworkMessageMut, ctx: &mut dyn InterceptorContext) -> bool {
        let allowed = self.filter_message(msg, ctx);
        #[cfg(feature = "stats")]
        if !allowed {
            self.stats.observe_network_message_dropped_payload(
                super::stats_direction(InterceptorFlow::Ingress),
                msg,
            );
        }
        allowed
    }
}'''
 replacement='''    fn intercept(&self, msg: &mut NetworkMessageMut, ctx: &mut dyn InterceptorContext) -> bool {
        // (kind, id, is_undeclare). IDs are scoped to this transport, which
        // also scopes this interceptor instance.
        let declaration = match &msg.body {
            NetworkBodyMut::Declare(Declare { body: DeclareBody::DeclareSubscriber(v), .. }) => Some((0, v.id, false)),
            NetworkBodyMut::Declare(Declare { body: DeclareBody::UndeclareSubscriber(v), .. }) => Some((0, v.id, true)),
            NetworkBodyMut::Declare(Declare { body: DeclareBody::DeclareQueryable(v), .. }) => Some((1, v.id, false)),
            NetworkBodyMut::Declare(Declare { body: DeclareBody::UndeclareQueryable(v), .. }) => Some((1, v.id, true)),
            NetworkBodyMut::Declare(Declare { body: DeclareBody::DeclareToken(v), .. }) => Some((2, v.id, false)),
            NetworkBodyMut::Declare(Declare { body: DeclareBody::UndeclareToken(v), .. }) => Some((2, v.id, true)),
            _ => None,
        };
        let denied_undeclare = declaration.is_some_and(|(kind, id, undeclare)| {
            undeclare && self.blocked_declarations.lock().unwrap().remove(&(kind, id))
        });
        let allowed = !denied_undeclare && self.filter_message(msg, ctx);
        if let Some((kind, id, false)) = declaration {
            let mut blocked = self.blocked_declarations.lock().unwrap();
            if allowed { blocked.remove(&(kind, id)); } else { blocked.insert((kind, id)); }
        }
        #[cfg(feature = "stats")]
        if !allowed {
            self.stats.observe_network_message_dropped_payload(
                super::stats_direction(InterceptorFlow::Ingress),
                msg,
            );
        }
        allowed
    }
}'''
 s=replace(s,needle,replacement);p.write_text(s)

 # A Router's default sourced declaration uses routing context 0 for the
 # directly connected Router.  Zenoh normally learns that 0 -> peer ZID map
 # from LinkState.  On a long-lived multilink transport the mapping can be
 # absent after link churn while the transport face itself remains alive;
 # subsequent Subscriber/Token declarations are then rejected and only their
 # data class appears to stall.  Context 0 has an unambiguous safe fallback:
 # the ZID of the directly connected face.  Other contexts still require the
 # advertised mapping and retain the upstream error path.
 relative='zenoh/src/net/routing/hat/router/mod.rs'
 p=root/relative;s=p.read_text();original.setdefault(p,s)
 needle='''                None => {
                    tracing::error!(
                        "Received router declaration with unknown routing context id {}",
                        nodeid
                    );
                    None
                }'''
 replacement='''                None if nodeid == DEFAULT_NODE_ID => {
                    tracing::debug!(
                        "Recover directly connected Router default routing context from face ZID"
                    );
                    Some(face.zid)
                }
                None => {
                    tracing::error!(
                        "Received router declaration with unknown routing context id {}",
                        nodeid
                    );
                    None
                }'''
 s=replace(s,needle,replacement);p.write_text(s)

 # A default-context declaration recovered from a directly connected Router
 # is useful only if local publishers can also reach that face while the
 # LinkState tree is temporarily incomplete.  Fall back to the direct face
 # strictly for locally sourced data.  Remote-sourced traffic never takes
 # this path, which prevents reflection back to its ingress Router.
 relative='zenoh/src/net/routing/hat/router/pubsub.rs'
 p=root/relative;s=p.read_text();original.setdefault(p,s)
 needle='''                for sub in subs {
                    if let Some(sub_idx) = net.get_idx(sub) {
                        if net.trees[source as usize].directions.len() > sub_idx.index() {
                            if let Some(direction) =
                                net.trees[source as usize].directions[sub_idx.index()]
                            {
                                if net.graph.contains_node(direction) {
                                    if let Some(face) = this.face(tables, &net.graph[direction].zid)
                                    {
                                        tracing::debug!(dst = %face, dst.has_subscriber = true);
                                        route.insert(face.id, || {
                                            let wire_expr = expr.get_best_key(face.id);
                                            Direction {
                                                dst_face: face.clone(),
                                                wire_expr: wire_expr.to_owned(),
                                                node_id: source,
                                            }
                                        });
                                    }
                                }
                            }
                        }
                    }
                }'''
 replacement='''                for sub in subs {
                    let tree_face = net.get_idx(sub).and_then(|sub_idx| {
                        net.trees[source as usize]
                            .directions
                            .get(sub_idx.index())
                            .and_then(|direction| *direction)
                            .filter(|direction| net.graph.contains_node(*direction))
                            .and_then(|direction| this.face(tables, &net.graph[direction].zid))
                    });
                    let direct_face = (source == net.idx.index() as NodeId)
                        .then(|| net.get_link_from_zid(sub))
                        .flatten()
                        .and_then(|_| this.face(tables, sub));
                    if let Some(face) = tree_face.or(direct_face) {
                        tracing::debug!(dst = %face, dst.has_subscriber = true);
                        route.insert(face.id, || {
                            let wire_expr = expr.get_best_key(face.id);
                            Direction {
                                dst_face: face.clone(),
                                wire_expr: wire_expr.to_owned(),
                                node_id: source,
                            }
                        });
                    }
                }'''
 s=replace(s,needle,replacement);p.write_text(s)

 patches=[]
 for path,before in original.items():
  patches.append(''.join(difflib.unified_diff(before.splitlines(True),path.read_text().splitlines(True),
   fromfile='a/'+str(path.relative_to(root)),tofile='b/'+str(path.relative_to(root)))))
 Path(patch_file).write_text(''.join(patches))
