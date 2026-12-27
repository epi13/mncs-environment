# Gen-10 Native MNCS Environment Bootstrap and Operation

`mncs-environment` is implemented in pure MNCS (`src/env/*.mncs` and `native/mncs/environment/*.mncs`) with zero maintained host-language source files.

## Native Modules

- `src/env/session.mncs` — deterministic session/intent identity derivation (`mncs.std.sha256.v1` + `mncs.std.hex.v1`), lifecycle state machine (`active`, `checkpointed`, `handed_off`, `completed`, `failed`), and automatic disposable scratch cleanup on completion/failure (retained on checkpoint/handoff).
- `src/env/workspace.mncs` — project selection precedence (explicit definition > local `.mncs/environment.json` > read-only orientation), Git linked-worktree vs registered non-Git local project (`mncs-alpine`) handling, symlink boundary refusal, and repository observation transitions (`unchanged`, `content_changed`, `checkout_changed`, `unavailable`).
- `src/env/claims.mncs` — Rights & Provenance preflight coordination, isolated linked-worktree claim-free eligibility vs claim-gated `main` and whole-tree Doctor, live expiry, CAS-protected handoff transfer, and worktree retirement eligibility.
- `src/env/ambience.mncs` — readiness classification (`ready`, `degraded`, `blocked`), bounded entry-context compaction, and projection freshness/epoch invalidation.
- `src/env/github_lifecycle.mncs` — machine-readable GitHub development & integration lifecycle assessment (canonical repo/branch binding, sync & badge-drift detection, publication vs integration vs revision-bound verification invariants, fail-closed unknown state, and concrete next-action guidance).
- `src/env/orchestrator.mncs` — end-to-end operational composition integrating `mncs-environment`, `mncs-platform`, `mncs-vm`, and `mncs-stdlib`, including Fabric worker placement and CLI command parsing.

## Standalone Bootstrap & Measurements

Compiling `mncs.environment.orchestrator.v1::env_enter_and_preflight` via Gen-10 (`stage3.elf` -> transitional C11 -> `gcc -O2`) produces a **30,392-byte** standalone native ELF with **2,680 KiB** peak RSS and **0.71 ms/call** latency (**1,415.0 calls/s**).
