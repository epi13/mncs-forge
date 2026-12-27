# Gen-10 Native MNCS Forge Bootstrap and Operation

`mncs-forge` is implemented in pure MNCS (`src/forge/*.mncs`, `tests/native/*.mncs`, and retained pure-MNCS Forge modules under `native/forge/*.mncs`) with zero maintained host-language source files.

## Native Modules

- `src/forge/obligation.mncs` (`mncs.forge.obligation.v1`) — authoritative status dominance lattice (`FAIL > UNKNOWN > PASS`), strict separation of identity, provenance, authorization, capability availability/admission, integrity, and runtime enforcement, non-overridability of verifier `FAIL` by intentional-deviation declarations, candidate refresh epoch invalidation, evaluator-mode repair-feedback isolation, and reusable software/capability submission assessment.
- `src/forge/artifact.mncs` (`mncs.forge.artifact.v1`) — direct `MNCSVM01` bytecode header & structural verification, canonical SHA-256 content identity (`mncs.std.sha256.v1` + `mncs.std.hex.v1`), manifest version bounds, interrupted verification detection, and duplicate submission rejection.
- `src/forge/admission.mncs` (`mncs.forge.admission.v1`) — live boundary enforcement integrating `mncs-vm` (`CapabilityEnv`/`ProviderTable`), `mncs-platform` (`observe_and_admit`), `mncs-environment` (`preflight_effect`), `mncs-fabric` (capability-aware placement), and `mncs-stdlib` (`checked_arith` resource obligation bounds).
- `src/forge/orchestrator.mncs` (`mncs.forge.orchestrator.v1`) — end-to-end 6-repository native composition (`mncs-stdlib`, `mncs-vm`, `mncs-platform`, `mncs-environment`, `mncs-fabric`, `mncs-forge`), native CLI command parser, and standalone `forge_verify_and_admit` entry point.

## Standalone Bootstrap & Measurements

- **VM artifact**: `sha256:181202f3af2463514d9ce070eb7be109c9952c9a5da2c38806347638c01162b2` (4.490 s compile via Gen-10 `stage3.elf`).
- **Transitional standalone ELF** (`mncs.forge.orchestrator.v1::forge_verify_and_admit` via Gen-10 → transitional C11 → `gcc -O2`, 2.283 s):
  - Footprint: **38,792 bytes** (~37.9 KiB)
  - Peak RSS: **2,128 KiB** (~2.1 MiB)
  - Local admission latency: **0.57 ms/call** (**1,747.6 calls/s**)
- **Live distributed execution on `mncs-alpine`** (`collamore02-alpine`, capability-scheduled via `["os:linux", "arch:x86_64", "libc:musl", "tool:gcc", "python"]`):
  - Disposition / Outcome: `EXECUTED` / `PASS`
  - Execution record: `sha256:e52c1bf63cc018f123741629f2282a4d702d22cd7fa789a9783298b06c7b56a7`
  - Bundle identity: `276929001ada7cdb270c4855f3fe43a2b81d903e91f49717e6d962c2734a8479`
  - Remote duration: **6.701 s** (`16,804.7 ms` end-to-end including upload/dispatch/receipt, `728` bytes retained)

## Recorded Gen-10 Ecosystem Pressures

1. **Compiler 16-field / 16-parameter bound**: Verified in `mncs-compiler/src/compiler/decl.mncs:2617` (`iterate i up_to 16`) to be an incidental bounded-iteration compiler parser cap rather than an intentional MNCS language semantic limit. Routed to the active `mncs-compiler` conversion campaign.
2. **Live Fabric worker zero-toolchain execution boundary**: The live `epi13-local-harness` Fabric service (`0.2.0a31` running from `~/.local/share/mncs-fabric/venv`) currently enforces `argv[0] must be @python or an absolute executable path` and rejects unsigned relative ELF paths (`./forge_native.elf`), requiring live controller/worker transition to native `mncs-vm` direct `MNCSVM01` bytecode execution before GCC/Python-free remote worker execution is complete.
