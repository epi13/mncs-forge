# MNCS Forge

<!-- MNCS:generated:begin -->
## Project entry

Forge owns controlled candidate/evidence workflow and assurance search; it does not own MNCS semantics, Commons pressure status, or promotion authority.

```bash
bin/mncs-forge artifact-inspection-tests --step-budget 128000000 --format json
```

```bash
bin/mncs-forge boundary-admission-tests --step-budget 128000000 --format json
```

```bash
bin/mncs-forge continuous-contract-tests --step-budget 128000000 --format json
```

```bash
bin/mncs-forge obligation-isolation-tests --step-budget 128000000 --format json
```

```bash
bin/mncs-forge orchestrator-integration-tests --step-budget 128000000 --format json
```

```bash
bin/mncs-forge workflow-tests --step-budget 128000000 --format json
```

Declared capabilities (declarations do not establish execution health):

- `artifact-inspection/1` — native-assurance (experimental)
- `assurance-workflow/1` — native-assurance (experimental)
- `boundary-admission/1` — native-assurance (experimental)
- `continuous-trigger-routing/1` — native-assurance (experimental)
- `obligation-isolation/1` — native-assurance (experimental)
- `orchestrator-integration/1` — native-assurance (experimental)

Semantic sources and ownership: `.mncs/projections.json`.
<!-- MNCS:generated:end -->

MNCS Forge is an experimental, non-normative CLI for
machine-native development and evidence control. It makes project authority, candidate lineage,
declared checks, provider capabilities, evidence gaps, selection, freeze, and evaluator-mode
boundaries explicit.

> Forge is not required for MNCS conformance, an accredited certification system, a source of
> independent evaluation or protected custody, or a universal program analyzer.

Version `0.1.0a2` is a reference experiment. Local results do not promote MNCS, MNCDS, RFCs, or
case studies. Status aggregation is `FAIL > UNKNOWN > PASS`; absent, stale, unsupported, or
unavailable evidence remains `UNKNOWN`.

## What Forge does

- exposes one project-scoped control plane through a CLI and local stdio MCP server;
- runs only declared argument-array workflows and Provider Protocol capabilities;
- records epochs, candidates, actions, results, selection, freeze, and evaluation lineage;
- keeps development and evaluator-mode authority separate;
- provides bounded machine-native micro-verifier discovery and execution; and
- delegates normative MNCS and MNCDS decisions to the public offline validators.

```mermaid
flowchart LR
  Codex[Codex / MCP client] --> Forge[Forge control plane]
  Human[CLI user] --> Forge
  Forge --> Providers[Declared providers and harnesses]
  Providers --> Records[Typed Store objects and ordered generation projection]
  Forge --> Records
  Records --> Validators[Offline MNCS / MNCDS validators]
```

Forge is orchestration, not analysis. Compilers, analyzers, benchmarks, mutation systems,
sanitizers, and runtime harnesses remain replaceable providers.

## Quick start

With Gen-10 on PATH and sibling Test and Stdlib checkouts, run
`bin/mncs-forge workflow-tests --format json`. The admission and orchestration
suites also need Fabric, Platform, Environment and VM. CI pins each revision.

The [CI workflow](.github/workflows/ci.yml) demonstrates register, evaluate,
verify-receipt and refresh with a disposable candidate. Missing evidence yields
UNKNOWN. A local PASS cannot grant promotion.

The legacy MCP wrapper, compiler VM task, minimal provider and EdgeStream
configuration depended on removed Python modules. Their historical definitions
and the Joern queries for those modules remain at revision f21f2b8.
The former differential oracle is unavailable and supplies no current evidence.
See [transport requirements](docs/codex-cli.md) before using older integration guides.

## Documentation

- [Documentation map](docs/README.md)
- [Architecture and trust boundaries](docs/architecture.md)
- [Security model and residual risks](docs/security.md)
- [Forge Cell execution assurance](docs/forge-cell.md)
- [Configuration](docs/configuration.md)
- [CLI and MCP interfaces](docs/interfaces.md)
- [Canonical operation registry](docs/operation-registry.md)
- [Provider Protocol integration](docs/provider-protocol.md)
- [Native application execution](docs/native-application-execution.md)
- [Machine-native micro-verifiers](docs/micro-verifiers.md)
- [Continuous development supervision](docs/continuous-development.md)
- [Query-driven micro-debugging](docs/micro-debugging.md)
- [Compiler evolution observations](docs/compiler-evolution.md)
- [MNCS-native Forge spine](docs/mncs-native-spine.md)
- [Selective MNCS development loop](docs/mncs-development-loop.md)
- [Evidence and identity model](docs/evidence-model.md)
- [Lifecycle state machine](docs/lifecycle.md)
- [Transactional local storage](docs/storage.md)
- [Development roadmap](ROADMAP.md)
- [Codex implementation queue](docs/codex-next-steps.md)
- [Forge Cell Codex queue](docs/codex-forge-cell-next-steps.md)
- [Micro-debugging Codex queue](docs/codex-micro-debugging-next-steps.md)

## Current development priority

The next release should stabilize the internal architecture before adding more verifier types or
additional sandbox backends. Distributed execution should consume `mncs-fabric` rather than a second
Forge fleet. The verifier lifecycle now has one explicit service, and persistent evidence now crosses a
frozen typed, versioned boundary with deterministic legacy migration. Explicit state transitions
derive from typed Store history, authorized record changes commit through one recoverable
generation boundary, and the compatibility facade delegates to explicit services
through typed storage, execution, and identity ports. CLI and MCP dispatch now share one typed
operation registry and deterministic interface inventory. Declared workflow and verifier-provider
execution both persist identity-bound receipt bindings that reference the experimental MNCS
execution-receipt envelope without claiming sandbox, independence, or custody.

Forge now includes a sandbox-capable rootless Podman runner (ADR 0016) selected through an optional
`[runner]` configuration section. It enforces network isolation, a read-only root filesystem and
workspace mount, declared writable mounts, and digest-resolved image identity; availability probes
fail closed rather than downgrading assurance claims. Execution assurance is a first-class typed
record (ADR 0017): `execution.assurance.assess` evaluates receipt bindings against requested
properties fail-closed so a functional `PASS` can never imply isolation or custody, and Forge Cell
document validation is available read-only through the shared registry. Compiler-candidate
validation evidence is now bound to exact artifact identities; substituted or copied validation
cannot promote a candidate.

Remaining work for the stable local Forge milestone: an adversarial study of the Podman runner
path, challenge-bound assessment freshness, and Fabric-backed replication seams. Query-driven
micro-debugging retains its architecture, versioned reference vocabulary, and separate
implementation queue; runtime sessions remain future work.

Compiler experiment persistence accepts both the original language compilation-study record and the
new language-owned bounded experiment result. Forge can compare realization requests, backend and
typed artifact identities, and copied validator observations while leaving experiment status,
semantic legality, assurance, and conformance under their declared owners.

Compiler experiment persistence accepts both the original language compilation-study record and the
new language-owned bounded experiment result. Forge can compare realization requests, backend and
typed artifact identities, and copied validator observations while leaving experiment status,
semantic legality, assurance, and conformance under their declared owners.

Licensed under Apache-2.0.

## Resident Environment provider

Environment can compose Forge through checkout-owned status, reconciliation,
stop, and work invocation descriptors. See [the resident provider contract](docs/RESIDENT_PROVIDER.md)
for bounded readiness, selected runtime identity, Linux process ownership,
and asynchronous startup.
