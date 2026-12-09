# Documentation index

## Current specification

- [`IMPLEMENTATION_SPECIFICATION.txt`](IMPLEMENTATION_SPECIFICATION.txt): implemented behavior.
- [`COMMUNICATION_SPEC_FOR_AI_20261208.md`](COMMUNICATION_SPEC_FOR_AI_20261208.md): detailed current communication specification, written as a prompt for an AI explainer (Japanese).
- [`MULTI_ROBOT_SPEC_FOR_AI_20261208.md`](MULTI_ROBOT_SPEC_FOR_AI_20261208.md): the change that lets one control PC serve several robots, written as a prompt for an AI explainer (Japanese).
- [`ARCHITECTURE_FLOWS.md`](ARCHITECTURE_FLOWS.md): ROS, policy, Router, backend, and recovery flows.
- [`architecture.mmd`](architecture.mmd): reusable Mermaid architecture source.
- [`AUTOMATIC_PORT_CONTROL.txt`](AUTOMATIC_PORT_CONTROL.txt): delegated class-port negotiation.
- [`COMMON_PROTOCOL_CONTROL.txt`](COMMON_PROTOCOL_CONTROL.txt): MPTCP/MPQUIC scheduler and congestion-control selection.
- [`FOUR_PATH_IMPLEMENTATION_20261207.txt`](FOUR_PATH_IMPLEMENTATION_20261207.txt): interface-bound bootstrap and routed (DHCP/UPnP) paths.
- [`COMPARISON.txt`](COMPARISON.txt): comparison with other RMW and bridge approaches.
- [`DEPENDENCIES.txt`](DEPENDENCIES.txt): dependencies, versions, and licenses ([`licenses/`](licenses/), SBOM files).
- [`LIMITATIONS.txt`](LIMITATIONS.txt): constraints and unverified behavior.

## Validation

- [`OMR_VERIFICATION_20261208.md`](OMR_VERIFICATION_20261208.md): two-PC OpenMPTCProuter verification (Japanese).
- [`VALIDATION_RESULTS.txt`](VALIDATION_RESULTS.txt): status with PASS, FAIL, SKIP, NOT_RUN, and UNSUPPORTED distinctions.
- [`PERFORMANCE_EVALUATION_20261207.txt`](PERFORMANCE_EVALUATION_20261207.txt): controlled performance evaluation ([`qos-on-off.svg`](qos-on-off.svg)).
- [`REQUIREMENTS.tsv`](REQUIREMENTS.tsv): requirement traceability.

These documents were carried over from the development repository (`com_env/rmw_multipath`). Results that mention evidence directories refer to artifacts kept there; this repository's `evidence/` is generated locally and not tracked. The heatmap/visualization module, the IC120 sample, and the host-managed/Direct/single-path QUIC comparison drivers were removed from this package; statements about them in dated documents describe the earlier repository.
