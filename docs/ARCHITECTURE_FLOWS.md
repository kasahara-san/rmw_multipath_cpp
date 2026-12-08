# Architecture and data flows

The final schema is version 3. Each PC runs one user Zenoh Router and an
independent root-enrolled OMR role. The control role is always OMR Server and a
robot role is always OMR Router. Roles are validated from JSON5 and are never
elected from connectivity.

```mermaid
flowchart LR
  A[ROS 2 nodes\nrmw_multipath_cpp peers] <--> R1[One local Zenoh Router]
  R1 -->|default-deny allowed keys| S[OMR Server]
  S <-->|MPTCP plus shared MPQUIC| O[OMR Router]
  O --> R2[One robot Zenoh Router]
  R2 <--> B[ROS 2 nodes\nrmw_multipath_cpp peers]
```

Local RMW sessions connect to the Router over a private Unix socket and may use
same-PC gossip/direct peer links. Only the Router owns WAN endpoints. The WAN
ACL is applied at both Router edges, so a remote peer cannot bypass it by
entering an application session directly.

## MPTCP and MPQUIC

```mermaid
flowchart TB
  K[Allowed ROS key] --> C{Policy class}
  C -->|Reliable command| Q1[MPQUIC TCP class]
  C -->|Best Effort state/image| Q2[MPQUIC UDP class]
  C -->|Reliable history or bulk| M[MPTCP TCP class]
  Q1 --> Q[One shared MQVPN/XQUIC process and TUN]
  Q2 --> Q
  Q --> O[OMR physical path scheduler]
  M --> O
  O --> P1[Ethernet / Wi-Fi / LTE / 5G / mesh path]
  O --> P2[Second independent path]
```

MQVPN/XQUIC implements MPQUIC inside the OMR-owned resource. MPTCP and MPQUIC
are not reimplemented in the RMW. One shared MPQUIC resource serves all MPQUIC
classes for one remote PC. Class ports, DSCP and backend choice come from the
single JSON5 policy.

Guard v25 keeps Declare and Interest protocol state on the reliable control
class. Every explicit data class owns independent sequence and defragmentation
state. Classed Push, Request and Response messages carry complete unscoped key
expressions; request/interest correlations are keyed by the remote transport
peer so reply and final traffic stays on the selected class. ACL teardown
consumes only undeclarations corresponding to declarations that ACL denied.
The internal class ID is local metadata reconstructed from the endpoint and is
never encoded in a Zenoh wire priority or ROS message.

Reserved routing-context 0 is recovered only for the directly connected
Router face. Locally sourced data can use that verified face during LinkState
convergence; remote-source reflection cannot use the fallback. A class failure
first retries the configured WAN endpoints in the existing Zenoh session. If a
remote client is replaced one-for-one and the native client count therefore
stays at one, the listener compares the complete TCP/UDP locator generation
and rebuilds its peer once. It then rebuilds the owning native WAN peer
transport and asynchronously verifies all class links. This keeps
face/mapping/sequence state consistent while preserving the Router process
during a bounded transition.

## Action flow

An Action rule expands to SendGoal, CancelGoal and GetResult Services plus
Feedback and Status Topics. The request and response directions are generated
from the Action client/server roles. Payload-free Zenoh finals are correlated
to the originating request/interest class. Goal UUIDs and ROS Action semantics
remain owned by rcl/rmw/Nav2; timeout configuration does not synthesize Goal
success.

## Discovery and recovery

```mermaid
flowchart LR
  N[Linux interface appears] --> X{Excluded management NIC?}
  X -->|yes| I[Ignore]
  X -->|no| A[mTLS peer observation]
  A --> F[Fresh candidate plus physical ID]
  F --> O[Register with enrolled OMR resource]
  O --> L[Router class links usable]
  L --> Z[ROS delivery measured separately]
```

Candidate, VPN, Router link and ROS delivery states have timestamps and expiry.
Authenticated path selection uses a 12-second lease; native MPQUIC active_paths
is session/configuration state and is not treated by itself as physical
liveliness.
The Router starts before or after OMR. A monitor applies the enrolled intent and
reconnects missing WAN class links; it does not restart ROS applications.
Configuration apply is fingerprinted and transactional. Invalid or undelegated
intent is rejected and the last applied state remains active.

## Optional measurement flow

The optional module joins a fresh position observation with ROS serialized
goodput and interface counters. It stores timestamped rows in SQLite, exports
CSV and posts revision-aware history to OperaSimVR. It reports ROS Goodput,
interface Throughput, RTT/loss and capacity as separate concepts and creates no
dummy base station. When disabled, no subscriber, database or HTTP process is
created.
