# Documentation index

## Using it

| Document | Description |
|---|---|
| [`GUIDE.md`](GUIDE.md) | Architecture, setup in detail, wiring, several robots, commands, operations ([Japanese](GUIDE.ja.md)) |
| [`CONFIGURATION.md`](CONFIGURATION.md) | Every key of `config/node.json5` ([Japanese](CONFIGURATION.ja.md)) |

## Current specification

| Document | Description |
|---|---|
| [`IMPLEMENTATION_SPECIFICATION.txt`](IMPLEMENTATION_SPECIFICATION.txt) | Implemented behavior |
| [`COMMUNICATION_SPEC_FOR_AI_20261208.md`](COMMUNICATION_SPEC_FOR_AI_20261208.md) | Detailed current communication specification, written as a prompt for an AI explainer *(Japanese)* |
| [`MULTI_ROBOT_SPEC_FOR_AI_20261208.md`](MULTI_ROBOT_SPEC_FOR_AI_20261208.md) | Multi-robot architecture enabling one control PC to serve several robots, written as a prompt for an AI explainer *(Japanese)* |
| [`ARCHITECTURE_FLOWS.md`](ARCHITECTURE_FLOWS.md) | ROS, policy, Router, backend, and recovery flows |
| [`architecture.mmd`](architecture.mmd) | Reusable Mermaid architecture source |
| [`AUTOMATIC_PORT_CONTROL.txt`](AUTOMATIC_PORT_CONTROL.txt) | Delegated class-port negotiation |
| [`COMMON_PROTOCOL_CONTROL.txt`](COMMON_PROTOCOL_CONTROL.txt) | MPTCP / MPQUIC scheduler and congestion-control selection |
| [`FOUR_PATH_IMPLEMENTATION_20261207.txt`](FOUR_PATH_IMPLEMENTATION_20261207.txt) | Interface-bound bootstrap and routed (DHCP / UPnP) paths |
| [`COMPARISON.txt`](COMPARISON.txt) | Comparison with other RMW and bridge approaches |
| [`DEPENDENCIES.txt`](DEPENDENCIES.txt) | Dependencies, versions, and licenses ([`licenses/`](licenses/), SBOM files) |
| [`LIMITATIONS.txt`](LIMITATIONS.txt) | Constraints and unverified behavior |

## Validation

| Document | Description |
|---|---|
| [`OMR_VERIFICATION_20261208.md`](OMR_VERIFICATION_20261208.md) | Two-PC OpenMPTCProuter verification *(Japanese)* |
| [`VALIDATION_RESULTS.txt`](VALIDATION_RESULTS.txt) | Validation status with `PASS`, `FAIL`, `SKIP`, `NOT_RUN`, and `UNSUPPORTED` distinctions |
| [`PERFORMANCE_EVALUATION_20261207.txt`](PERFORMANCE_EVALUATION_20261207.txt) | Controlled performance evaluation ([`qos-on-off.svg`](qos-on-off.svg)) |
| [`REQUIREMENTS.tsv`](REQUIREMENTS.tsv) | Requirement traceability matrix |

> [!NOTE]
> These documents were carried over from the development repository (`com_env/rmw_multipath`). Results mentioning evidence directories refer to artifacts kept there; this repository's `evidence/` is generated locally and not tracked. The heatmap/visualization module, the IC120 sample, and the host-managed / Direct / single-path QUIC comparison drivers were removed from this package; statements about them in dated documents describe the earlier repository.
