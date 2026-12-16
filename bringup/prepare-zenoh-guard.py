#!/usr/bin/env python3
"""Prepare a pinned private Zenoh build. Original official checkouts stay clean."""
import difflib,hashlib,json,os,pathlib,re,shutil,subprocess,sys
ROOT=pathlib.Path(__file__).resolve().parents[1]
PINS={'zenoh-strict':('https://github.com/eclipse-zenoh/zenoh.git','1211779c3647f5a96713dade452c546a07823580'),'zenoh-c-strict':('https://github.com/eclipse-zenoh/zenoh-c.git','50303555c7afa636b12d3644c9f9a6e37537c6c3')}
base=ROOT/'.deps/zenoh-guard';base.mkdir(parents=True,exist_ok=True)
# The applied patch files are inputs too: editing one must regenerate the tree.
stamp=base/'prepare.sha256';signature=hashlib.sha256(pathlib.Path(__file__).read_bytes()+(ROOT/'bringup/zenoh-classes.py').read_bytes()+b''.join((ROOT/'patches'/name).read_bytes() for name in ('zenoh-unresponsive-transport.patch','zenoh-unixsock-client-name.patch','zenoh-replace-stale-transport.patch'))).hexdigest()
if stamp.exists() and stamp.read_text()==signature:
 for name,(_,pin) in PINS.items():
  path=ROOT/'.deps'/name
  assert subprocess.check_output(['git','-C',str(path),'rev-parse','HEAD'],text=True).strip()==pin
  assert not subprocess.check_output(['git','-C',str(path),'status','--porcelain'],text=True).strip()
 print(base/'zenoh-c/Cargo.toml');raise SystemExit(0)
previous_files={}
for relative in ('zenoh/io/zenoh-transport/src/unicast/universal/tx.rs','zenoh/zenoh/src/api/session.rs','zenoh/zenoh/src/net/runtime/orchestrator.rs','zenoh-c/Cargo.toml','zenoh-c/build-resources/opaque-types/Cargo.toml','zenoh-c/src/lib.rs'):
 path=base/relative
 if path.exists():previous_files[path]=(path.read_bytes(),path.stat().st_atime_ns,path.stat().st_mtime_ns)
previous_lock=(base/'zenoh-c/Cargo.lock').read_bytes() if (base/'zenoh-c/Cargo.lock').exists() else None
if previous_lock is None and (ROOT/'patches/zenoh-guard.Cargo.lock').exists():
 previous_lock=(ROOT/'patches/zenoh-guard.Cargo.lock').read_bytes()
for name,(url,pin) in PINS.items():
 path=ROOT/'.deps'/name
 if not (path/'.git').exists():
  subprocess.run(['git','clone','--depth','1','--branch','1.10.1',url,str(path)],check=True)
 assert subprocess.check_output(['git','-C',str(path),'rev-parse','HEAD'],text=True).strip()==pin
 assert not subprocess.check_output(['git','-C',str(path),'status','--porcelain'],text=True).strip()
 target=base/('zenoh-c' if name=='zenoh-c-strict' else 'zenoh')
 shutil.copytree(path,target,dirs_exist_ok=True,ignore=shutil.ignore_patterns('.git','target'))
transport=base/'zenoh/io/zenoh-transport/src/unicast/universal/tx.rs';original=transport.read_text()
helper='''    /// Multipath opt-in: never move a message to another priority class.
    /// Unrestricted local links retain upstream behavior. Reliable-WAN
    /// compatibility is explicit for selected priorities (e.g. MPTCP).
    fn select_guarded(
        elements: impl Iterator<Item = (Reliability, Option<PriorityRange>)>,
        reliability: Reliability,
        priority: Priority,
        reliable_compatibility: bool,
    ) -> Option<usize> {
        elements.enumerate().filter_map(|(i, (r, ps))| {
            if ps.as_ref().is_some_and(|ps| !ps.contains(&priority)) {return None;}
            if r != reliability && ps.is_some() && !reliable_compatibility {return None;}
            Some(((r != reliability) as u8, ps.as_ref().map_or(8, |ps| ps.len()), i))
        }).min().map(|(_, _, i)| i)
    }

'''
needle='    fn handle_push_result('
assert original.count(needle)==1
text=original.replace(needle,helper+needle,1)
needle='''        let Some(transport_link_index) = Self::select(
            transport_links.get_links().iter().map(|tl| {'''
replacement='''        static GUARDED: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
        static COMPATIBLE: std::sync::OnceLock<[bool; 8]> = std::sync::OnceLock::new();
        let guarded = *GUARDED.get_or_init(|| std::env::var("RMW_MULTIPATH_STRICT_LINKS").is_ok_and(|v| v == "1"));
        let compatible = COMPATIBLE.get_or_init(|| {
            let mut result = [false; 8];
            for value in std::env::var("RMW_MULTIPATH_RELIABLE_COMPAT_PRIORITIES").unwrap_or_default().split(',') {
                if let Ok(p) = value.parse::<usize>() {if p < 8 {result[p] = true;}}
            }
            result
        });
        let elements: Vec<_> = transport_links.get_links().iter().map(|tl| {'''
assert text.count(needle)==1;text=text.replace(needle,replacement,1)
needle='''            }),
            Reliability::from(msg.is_reliable()),
            msg.priority(),
        ) else {'''
replacement='''            }).collect();
        // Routing declarations are ordered state. With per-class sequence
        // spaces they must all use the one reliable control link; spreading
        // them over class links can deliver a resource/token declaration
        // before its routing-context declaration and corrupt the ROS graph.
        let data_message = matches!(&msg.body,
            zenoh_protocol::network::NetworkBodyMut::Push(_) |
            zenoh_protocol::network::NetworkBodyMut::Request(_) |
            zenoh_protocol::network::NetworkBodyMut::Response(_));
        // ResponseFinal has no payload or key expression. It closes Router
        // query state and therefore uses the same ordered reliable control
        // link as declarations, independently of the payload class.
        let selection = if guarded && data_message {
            Self::select_guarded(elements.iter().cloned(), Reliability::from(msg.is_reliable()), msg.priority(), compatible[msg.priority() as usize])
        } else if guarded {
            Self::select_guarded(elements.iter().cloned(), Reliability::Reliable,
                    Priority::Control, false)
                .or_else(|| Self::select(elements.iter().cloned(),
                    Reliability::from(msg.is_reliable()), msg.priority()))
        } else {
            Self::select(elements.iter().cloned(), Reliability::from(msg.is_reliable()), msg.priority())
        };
        let Some(transport_link_index) = selection else {'''
assert text.count(needle)==1;text=text.replace(needle,replacement,1)
text=text.replace('Message dropped because the transport has no links: {}','Message dropped because the transport has no eligible priority/reliability link: {}')
tests='''
    #[test]
    fn multipath_guard_does_not_fall_back_to_another_class() {
        let candidates = [(Reliability::Reliable, Some(priority_range!(0, 1))),
            (Reliability::BestEffort, Some(priority_range!(7, 7)))];
        assert_eq!(TransportUnicastUniversal::select_guarded(candidates.into_iter(), Reliability::BestEffort, Priority::try_from(2).unwrap(), false), None);
    }
    #[test]
    fn multipath_guard_does_not_silently_reliabilize_datagrams() {
        assert_eq!(TransportUnicastUniversal::select_guarded([(Reliability::Reliable, Some(priority_range!(2, 4)))].into_iter(), Reliability::BestEffort, Priority::try_from(2).unwrap(), false), None);
    }
    #[test]
    fn multipath_guard_explicit_mptcp_compatibility() {
        assert_eq!(TransportUnicastUniversal::select_guarded([(Reliability::Reliable, Some(priority_range!(2, 4)))].into_iter(), Reliability::BestEffort, Priority::try_from(2).unwrap(), true), Some(0));
    }
    #[test]
    fn multipath_guard_unrestricted_local_link_is_unchanged() {
        assert_eq!(TransportUnicastUniversal::select_guarded([(Reliability::Reliable, None)].into_iter(), Reliability::BestEffort, Priority::try_from(2).unwrap(), false), Some(0));
    }
    #[test]
    fn multipath_protocol_metadata_has_one_ordered_control_link() {
        let candidates = [(Reliability::BestEffort, Some(priority_range!(7, 7))),
            (Reliability::Reliable, Some(priority_range!(0, 1))),
            (Reliability::Reliable, Some(priority_range!(5, 5)))];
        assert_eq!(TransportUnicastUniversal::select_guarded(candidates.into_iter(),
            Reliability::Reliable, Priority::Control, false), Some(1));
    }
'''
position=text.rfind('\n}');text=text[:position]+tests+text[position:];transport.write_text(text)
patch=''.join(difflib.unified_diff(original.splitlines(True),text.splitlines(True),fromfile='a/io/zenoh-transport/src/unicast/universal/tx.rs',tofile='b/io/zenoh-transport/src/unicast/universal/tx.rs'))
(ROOT/'patches/zenoh-priority-guard.patch').write_text(patch)
session=base/'zenoh/zenoh/src/api/session.rs';before=session.read_text()
method='''    /// Schedule native WAN link recovery without blocking the management socket.
    /// Priority zero rebuilds the WAN peer transport, replaying graph/query
    /// declarations after loss of its ordered control channel. Local Unix
    /// transports remain connected. Other priorities recover only that class.
    #[doc(hidden)]
    pub fn multipath_close_priority_links(&self, value: u8) -> ZResult<usize> {
        if value > 7 {return Err("invalid multipath priority".into());}
        let priority = zenoh_protocol::core::Priority::try_from(value).unwrap();
        let runtime = self.runtime().static_runtime().ok_or("session has no static runtime")?;
        let mut scheduled = 0;
        for transport in runtime.manager().get_transports_unicast_blocking() {
            let links = transport.get_links()?;
            if value == 0 && links.iter().any(|link| matches!(link.dst.protocol().as_str(), "tcp" | "udp")) {
                scheduled += links.len();
                zenoh_runtime::ZRuntime::Application.spawn(async move {
                    if let Err(error) = transport.close().await {tracing::warn!("Multipath WAN peer recovery failed: {}", error);}
                });
                continue;
            }
            let selected: Vec<_> = links.into_iter().filter(|link| {
                matches!(link.dst.protocol().as_str(), "tcp" | "udp") &&
                link.priorities.as_ref().is_some_and(|range| range.contains(&priority))
            }).collect();
            scheduled += selected.len();
            if !selected.is_empty() {
                zenoh_runtime::ZRuntime::Application.spawn(async move {
                    for link in selected {
                        // Associated links and native timeout removal can
                        // invalidate a snapshot while it is being processed.
                        if !transport.get_links().unwrap_or_default().contains(&link) {continue;}
                        let result = transport.close_link(link.clone()).await;
                        if result.is_err() && transport.get_links().unwrap_or_default().contains(&link) {
                            tracing::warn!("Multipath class link recovery failed: {}", result.unwrap_err());
                        }
                    }
                });
            }
        }
        Ok(scheduled)
    }

    /// Restart the configured WAN endpoint connector tasks even when no
    /// transport currently exists. Local/listen endpoints are excluded.
    #[doc(hidden)]
    pub fn multipath_retry_wan_endpoints(&self) -> ZResult<usize> {
        use zenoh_config::ModeDependent;
        static WAN_RETRY_ACTIVE: std::sync::atomic::AtomicBool =
            std::sync::atomic::AtomicBool::new(false);
        let runtime = self.runtime().static_runtime().ok_or("session has no static runtime")?.clone();
        let groups = {
            let config = runtime.config().lock();
            config.connect().endpoints().get(runtime.whatami()).unwrap_or(&vec![]).clone()
        };
        let mut endpoints = Vec::new();
        for group in groups {endpoints.extend(group.flatten());}
        endpoints.retain(|endpoint| matches!(endpoint.protocol().as_str(), "tcp" | "udp"));
        // A recovery monitor can sample the same incomplete transport several
        // times before an endpoint's native retry period expires.  Starting a
        // new infinite connector on every sample creates duplicate links and
        // can fill max_links before the missing classes reconnect.  Exclude
        // exact connected locators and allow one outstanding recovery job per
        // Router process.  The job clears the gate only after every scheduled
        // endpoint has connected (or the runtime is cancelled).
        let connected = runtime.manager().get_transports_unicast_blocking().into_iter()
            .flat_map(|transport| transport.get_links().unwrap_or_default())
            .map(|link| link.dst.to_string()).collect::<std::collections::HashSet<_>>();
        endpoints.retain(|endpoint| !connected.contains(&endpoint.to_locator().to_string()));
        let scheduled = endpoints.len();
        if scheduled > 0 && WAN_RETRY_ACTIVE.compare_exchange(false, true,
                std::sync::atomic::Ordering::AcqRel,
                std::sync::atomic::Ordering::Acquire).is_ok() {
            let executor = runtime.clone();
            runtime.spawn(async move {
                if let Err(error) = executor.peers_connector_retry(endpoints, false).await {
                    tracing::warn!("Multipath configured WAN endpoint retry failed: {}", error);
                }
                WAN_RETRY_ACTIVE.store(false, std::sync::atomic::Ordering::Release);
            });
        } else if scheduled > 0 {
            return Ok(0);
        }
        Ok(scheduled)
    }

'''
needle='    pub(crate) fn runtime(&self) -> &GenericRuntime {';assert before.count(needle)==1
after=before.replace(needle,method+needle);session.write_text(after)
(ROOT/'patches/zenoh-session-link-control.patch').write_text(''.join(difflib.unified_diff(before.splitlines(True),after.splitlines(True),fromfile='a/zenoh/src/api/session.rs',tofile='b/zenoh/src/api/session.rs')))
orchestrator=base/'zenoh/zenoh/src/net/runtime/orchestrator.rs';before=orchestrator.read_text();orchestrator_original=before
needle='    async fn peers_connector_retry(\n';assert before.count(needle)==1
before=before.replace(needle,'    pub(crate) async fn peers_connector_retry(\n',1)
needle='''        if peers.contains(&endpoint) && zwrite!(session.endpoints).remove(&endpoint) {
            let runtime = session.runtime.clone();
            session.runtime.spawn(async move {
                let _ = runtime.peer_connector_retry(endpoint).await;
            });
        }'''
replacement='''        // Link locators retain priority/reliability metadata, but omit
        // endpoint-only transport config such as #dscp. Match the locator,
        // remove the originally configured endpoint, then retry that exact
        // endpoint with its DSCP config preserved.
        if let Some(configured) = peers.into_iter().find(|peer| peer.to_locator() == endpoint.to_locator()) {
            if zwrite!(session.endpoints).remove(&configured) {
                let runtime = session.runtime.clone();
                session.runtime.spawn(async move {
                    let _ = runtime.peer_connector_retry(configured).await;
                });
            }
        }'''
assert before.count(needle)==1;after=before.replace(needle,replacement)
orchestrator.write_text(after)
(ROOT/'patches/zenoh-dscp-link-reconnect.patch').write_text(''.join(difflib.unified_diff(orchestrator_original.splitlines(True),after.splitlines(True),fromfile='a/zenoh/src/net/runtime/orchestrator.rs',tofile='b/zenoh/src/net/runtime/orchestrator.rs')))
before=after
needle='''                let result = self
                    .manager()
                    .open_transport_unicast(peer.clone())'''
replacement='''                // Open the ordered control link before the other class
                // links. Otherwise initial OAM/declarations can switch TCP
                // streams while their sequence/mapping state is arriving.
                // Use the same gate during native reconnection, not only
                // during first Session creation. Local Unix links are exempt.
                let guarded = std::env::var("RMW_MULTIPATH_STRICT_LINKS").is_ok_and(|v| v == "1");
                let network_endpoint = matches!(peer.protocol().as_str(), "tcp" | "udp");
                let control_endpoint = peer.protocol().as_str() == "tcp" && peer.metadata()
                    .get(Metadata::PRIORITIES).and_then(|p| PriorityRange::from_str(p).ok())
                    .is_some_and(|p| p.contains(&zenoh_protocol::core::Priority::Control));
                if guarded && network_endpoint && !control_endpoint {
                    let ready = self.manager().get_transports_unicast().await.iter().any(|transport| {
                        transport.get_links().unwrap_or_default().iter().any(|link| {
                            link.dst.protocol().as_str() == "tcp" && link.priorities.as_ref()
                                .is_some_and(|p| p.contains(&zenoh_protocol::core::Priority::Control))
                        })
                    });
                    if !ready {
                        tasks.push(wait_next_peer_retry(peer, period, Duration::from_millis(100), cancellation_token.clone()));
                        continue;
                    }
                }
                let result = self
                    .manager()
                    .open_transport_unicast(peer.clone())'''
assert before.count(needle)==1;after=before.replace(needle,replacement);orchestrator.write_text(after)
(ROOT/'patches/zenoh-control-link-first.patch').write_text(''.join(difflib.unified_diff(before.splitlines(True),after.splitlines(True),fromfile='a/zenoh/src/net/runtime/orchestrator.rs',tofile='b/zenoh/src/net/runtime/orchestrator.rs')))
before = orchestrator.read_text()
needle = '''        let bind_addr = match iface {
            IpAddr::V4(_) => SocketAddr::new(IpAddr::V4(Ipv4Addr::UNSPECIFIED), 0),
            IpAddr::V6(_) => SocketAddr::new(IpAddr::V6(Ipv6Addr::UNSPECIFIED), 0),
        };'''
replacement = '''        // A multicast interface selection does not select the source of a
        // unicast HELLO reply. Opt in only for the physical pre-VPN scout
        // helpers, which run one responder per NIC with source policy routes.
        // Ordinary Zenoh sessions retain the upstream wildcard behaviour.
        let bind_addr = if std::env::var("RMW_MULTIPATH_SCOUT_SOURCE_BIND").is_ok_and(|v| v == "1") {
            SocketAddr::new(iface, 0)
        } else {
            match iface {
                IpAddr::V4(_) => SocketAddr::new(IpAddr::V4(Ipv4Addr::UNSPECIFIED), 0),
                IpAddr::V6(_) => SocketAddr::new(IpAddr::V6(Ipv6Addr::UNSPECIFIED), 0),
            }
        };'''
assert before.count(needle) == 1
after = before.replace(needle, replacement)
orchestrator.write_text(after)
(ROOT/'patches/zenoh-scout-source-bind.patch').write_text(''.join(difflib.unified_diff(
    before.splitlines(True), after.splitlines(True), fromfile='a/zenoh/src/net/runtime/orchestrator.rs',
    tofile='b/zenoh/src/net/runtime/orchestrator.rs')))
cargo=base/'zenoh-c/Cargo.toml';content=cargo.read_text();workspace=(base/'zenoh/Cargo.toml').read_text();overrides=[];resolved={}
for name,path in re.findall(r'(?m)^(zenoh[\w-]*)\s*=\s*\{[^\n]*path\s*=\s*"([^"]+)"',workspace):
 overrides.append(name+' = { path = "'+str((base/'zenoh'/path).resolve())+'" }')
 resolved[name]=str((base/'zenoh'/path).resolve())
assert len(overrides)>20
override_table='\n[patch."https://github.com/eclipse-zenoh/zenoh.git"]\n'+'\n'.join(overrides)+'\n'
def localize(value):
 for name,path in resolved.items():
  pattern=r'(?m)^('+re.escape(name)+r'\s*=\s*\{[^\n]*?)git\s*=\s*"https://github.com/eclipse-zenoh/zenoh.git"\s*,\s*branch\s*=\s*"release/1.10.1"'
  value=re.sub(pattern,lambda m:m.group(1)+'path = "'+path+'"',value)
 return value
content=localize(content)+override_table;cargo.write_text(content)
opaque=base/'zenoh-c/build-resources/opaque-types/Cargo.toml';opaque.write_text(localize(opaque.read_text())+override_table)
if previous_lock is not None:(base/'zenoh-c/Cargo.lock').write_bytes(previous_lock)
lib=base/'zenoh-c/src/lib.rs';original=lib.read_text();addition='''
/// Identifies the opt-in multipath priority/reliability link guard.
#[no_mangle]
pub extern "C" fn z_multipath_qos_guard_version() -> u32 { 25 }

/// Close one class's links through Zenoh's existing multilink API.
#[no_mangle]
pub extern "C" fn z_multipath_reconnect_priority(session: &z_loaned_session_t, priority: u8) -> i32 {
    use crate::transmute::RustTypeRef;
    match session.as_rust_type_ref().multipath_close_priority_links(priority) {
        Ok(count) => count as i32,
        Err(error) => {crate::report_error!("Multipath link reconnect failed: {}", error); -1}
    }
}

/// Close one reserved endpoint class, independently of user priority.
#[no_mangle]
pub extern "C" fn z_multipath_reconnect_class(session: &z_loaned_session_t, port: u16) -> i32 {
    use crate::transmute::RustTypeRef;
    match session.as_rust_type_ref().multipath_close_class_links(port) {
        Ok(count) => count as i32,
        Err(error) => {crate::report_error!("Multipath class reconnect failed: {}", error); -1}
    }
}

/// Retry every configured WAN connector even when no transport currently exists.
#[no_mangle]
pub extern "C" fn z_multipath_retry_wan_endpoints(session: &z_loaned_session_t) -> i32 {
    use crate::transmute::RustTypeRef;
    match session.as_rust_type_ref().multipath_retry_wan_endpoints() {
        Ok(count) => count as i32,
        Err(error) => {crate::report_error!("Multipath WAN endpoint retry failed: {}", error); -1}
    }
}
''';lib.write_text(original+addition)
(ROOT/'patches/zenoh-c-guard-version.patch').write_text(''.join(difflib.unified_diff(original.splitlines(True),(original+addition).splitlines(True),fromfile='a/src/lib.rs',tofile='b/src/lib.rs')))
subprocess.run(['patch','-p1','--batch','--forward','-i',str(ROOT/'patches/zenoh-unresponsive-transport.patch')],cwd=base/'zenoh',check=True)
subprocess.run(['patch','-p1','--batch','--forward','-i',str(ROOT/'patches/zenoh-unixsock-client-name.patch')],cwd=base/'zenoh',check=True)
import importlib.util
spec=importlib.util.spec_from_file_location('zenoh_classes',ROOT/'bringup/zenoh-classes.py');classes=importlib.util.module_from_spec(spec);spec.loader.exec_module(classes)
classes.apply(base/'zenoh',ROOT/'patches/zenoh-class-selection.patch')
subprocess.run(['patch','-p1','--batch','--forward','-i',str(ROOT/'patches/zenoh-replace-stale-transport.patch')],cwd=base/'zenoh',check=True)
(base/'PROVENANCE.json').write_text(json.dumps(dict(pins={name:dict(url=url,commit=pin) for name,(url,pin) in PINS.items()},guard_version=25,patches=['zenoh-priority-guard.patch','zenoh-session-link-control.patch','zenoh-dscp-link-reconnect.patch','zenoh-control-link-first.patch','zenoh-scout-source-bind.patch','zenoh-c-guard-version.patch','zenoh-unresponsive-transport.patch','zenoh-unixsock-client-name.patch','zenoh-class-selection.patch','zenoh-replace-stale-transport.patch'],upstream_congestion_fix=json.loads((ROOT/'patches/zenoh-unresponsive-transport-source.json').read_text()),wire_encoding_changed=False,private_link_sequence_semantics=True,compatibility='Class-selected WAN TCP/UDP peers require this matched SDK and RMW_MULTIPATH_CLASS_LINKS=1 on both ends; protocol Interest/Declare state stays on one reliable control link, configured WAN connector tasks can be retried without a Router restart after complete underlay loss, classed Push/Request/Response messages carry complete unscoped key expressions, request and interest correlations are keyed by the remote transport peer so reply/final traffic stays on its selected class, every endpoint class owns independent sequence and defragmentation state, ingress ACLs consume undeclarations for declarations they denied, missing default context 0 is recovered only from the directly connected Router face, local data may use that verified direct face while its LinkState tree is incomplete, an unhealthy endpoint class recovers its native WAN peer transport atomically and verifies global class-link restoration, and class metadata falls back to normal selection on local unscoped transports.'),indent=2))
for path,(content,atime,mtime) in previous_files.items():
 if path.read_bytes()==content:os.utime(path,ns=(atime,mtime))
stamp.write_text(signature)
print(base/'zenoh-c/Cargo.toml')
