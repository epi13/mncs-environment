# Gen-10 Native MNCS Environment Bootstrap and Operation

`mncs-environment` is implemented in pure MNCS (`src/environment/*.mncs` and `native/mncs/environment/*.mncs`) with zero maintained host-language source files.

## Native Modules

- `src/environment/session.mncs` — deterministic session/intent identity derivation (`mncs.std.sha256.v1` + `mncs.std.hex.v1`), lifecycle state machine (`active`, `checkpointed`, `handed_off`, `completed`, `failed`), and automatic disposable scratch cleanup on completion/failure (retained on checkpoint/handoff).
- `src/environment/workspace.mncs` — project selection precedence (explicit definition > local `.mncs/environment.json` > read-only orientation), Git linked-worktree vs registered non-Git local project (`mncs-alpine`) handling, symlink boundary refusal, and repository observation transitions (`unchanged`, `content_changed`, `checkout_changed`, `unavailable`).
- `src/environment/claims.mncs` — Rights & Provenance preflight coordination, isolated linked-worktree claim-free eligibility vs claim-gated `main` and whole-tree Doctor, live expiry, CAS-protected handoff transfer, and worktree retirement eligibility.
- `src/environment/ambience.mncs` — readiness classification (`ready`, `degraded`, `blocked`), bounded entry-context compaction, and projection freshness/epoch invalidation.
- `src/environment/github_lifecycle.mncs` — machine-readable GitHub development & integration lifecycle assessment (canonical repo/branch binding, sync & badge-drift detection, publication vs integration vs revision-bound verification invariants, fail-closed unknown state, and concrete next-action guidance).
- `src/environment/orchestrator.mncs` — end-to-end operational composition integrating `mncs-environment`, `mncs-platform`, `mncs-vm`, and `mncs-stdlib`, including Fabric worker placement and CLI command parsing.

## Standalone Bootstrap & Measurements

Compiling `mncs.environment.orchestrator.v1::env_enter_and_preflight` via Gen-10 (`stage3.elf` -> transitional C11 -> `gcc -O2`) produces a **30,392-byte** standalone native ELF with **2,680 KiB** peak RSS and **0.71 ms/call** latency (**1,415.0 calls/s**).

## Repeating operational qualification

Start with the projected test command in the [repository overview](../README.md).
The Environment library root is `src` for consumers including Doctor and Fabric.
Use the Platform checkout that contains `src/platform/fs_durable.mncs`.
For each report require a PASS verdict, a positive passed count equal to
the available count and no fallback. Preserve the artifact digest and elapsed
time separately. Compiler admission alone is insufficient.

The native-entry CI job exercises the granted filesystem with Atlas after
running the suites. Use a disposable single-writer directory. Never point the
fixture at live session storage. The default status and explicit status packets
report detection of the project prefix, projection and binding markers, session
and checkpoint framing, and suite discovery. These markers cannot establish
schema validity or provider reachability. The old project_valid field has been
replaced by project_detected. A valid checkpoint can still be stale.

Resume requires step 1 and advances to step 2. Exit 5 includes the reason.
Inspect the original checkpoint and session before replacing either. Only
checkpoint again when the current work is known to be authoritative. The EC01
format has one decimal digit and cannot advance beyond 9. It carries no
principal or repository identity. Use authenticated Control for ownership,
multi-writer coordination and cross-agent handoff.

The ambience tests cover whole-packet and per-layer limits. Consumers must
check valid before applying modes. An impossible budget requires a smaller
input or a revised limit. Live verification accepts the trusted native Test
text header only for a nonempty selection and requires receipt readback.

### Claim handoff

The native `transfer_claim` operation now takes the authenticated caller
session hash and current wall-clock milliseconds after the new expiry.
The caller must bind these from the authority and clock. Never accept either
from an untrusted handoff payload. Refresh the slot and generation after
reacquisition. Expired slots can be reused with an incremented generation.
A transfer that would split overlapping exclusive scopes is refused.
This table is the native decision model. The installed Control service
continues to own its live claims.

## Authenticated bindings and evidence

The five session and workspace contracts use the installed `mncs-env`
console entry point on the Control service PATH. Keep its revision aligned
with the verified operational source selected by Control. A source-only
checkout has no launcher. Without an installation these contracts remain
unavailable. The native single-writer CLI is not a session authority.

Check the selected source with Control's `environment-source status`.
Verify that the resolved executable belongs to that checkout before invoking
it. Query workspace readiness and require a complete scan. For session
operations use the authenticated Environment interface with an exact session.
The PATH lookup indicates substrate availability only.

Registered test commands request the bounded native Test text report.
Require provider exit zero, an untruncated PASS and nonempty complete selection.
The independent command in the overview requests full JSON for artifact
digests, fallback checks and diagnostic evidence. Redirect large reports to
an evidence file before returning a summary. Use a sibling proposal checkout
for test execution so relative library roots identify the same dependencies.

## Platform selection

The two registered tests that import Platform call the native
`apps/platform-verify.json` application. The `live-ops` and `orchestrator`
selectors invoke only their fixed suites. The `source` selector prints the
resolved library directory for the overview recipe. The direct recipe also
accepts an explicit trusted `MNCS_PLATFORM_SRC` directory. The registered
commands always revalidate the Git selection.

The application uses the Gen-10 process provider and the launcher's bounded
PATH to invoke Git and mncs-gen10 with separate grants and argument vectors.
It reads the local main registration from the sibling mncs-platform repository.
A detached or dirty primary can coexist with a usable main checkout beneath
its .worktrees directory. The selector checks the physical root, common Git
directory, revision and clean Platform source and manifest. Unrelated changes
are preserved. It performs no pull, checkout, copy, reset or branch update.

Missing, unsafe or dirty selections refuse verification. A short Git process
can exit before the provider records readiness. For a zero exit without a
success flag and with complete streams, the application retries that read up
to 63 times. It accepts only an explicit success. The compiler runs once.
The application checks for a nonempty native PASS selection and rechecks
the checkout and revision before returning the receipt. A missing process
provider, lookup failure, truncated receipt or changed checkout cannot establish
a passing result. These observations cannot rule out changes reverted between
the two checks.

On hosts without the managed process provider, use the direct recipe with an
explicit trusted Platform source directory. That path verifies native suites
without claiming managed checkout selection or process containment.
