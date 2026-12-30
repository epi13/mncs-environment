# Gen-10 Live Native Environment Operational Convergence

This document records the Gen-10 transition of `mncs-environment` from source-level pure-MNCS convergence (`f94c2f6`) to **live operational daily-use execution** over real OS filesystem and process effects (`--grant-fs`, `--grant-process`, `mncs-gen10 run-app`), consuming the authoritative operational capabilities established in `mncs-platform` (`88eb5e0`).

## 1. New Live Operational Modules & Daily-Use Entry Point

- **`src/environment/live_ops.mncs`** (`mncs.environment.live_ops.v1`):
  - **Milestone A — Live Workspace Discovery & Entry**: `discover_live_workspace()` inspects real granted directories (supporting both Git repos and non-Git Alpine native workspaces without requiring Git), checks `project.json`, `project-view.json` freshness, `provider.bound`, `README.md`, `sample_suite.mncs`, `env-session.dat`, and `env-checkpoint.dat`. `env_live_enter()` enforces read-only vs authorized mutation preflight and durably persists `env-session.dat` (`ES01:ACTIVE:0001`) via `mncs.platform.fs_durable.v1`.
  - **Milestone B — Durable Checkpointing & Cold Continuation**: `env_live_checkpoint()` persists framed `EC01:STEP:00000<d>` records with `fs_sync_at` barriers; `env_live_continue()` recovers session and checkpoint across OS process termination, advances the step durably, and refuses stale or corrupt replay (`refusal_code=3`).
  - **Milestone C — Integrated Maintenance & Verification**: `env_live_maintain_and_verify()` regenerates stale `project-view.json` (preserving `README.md`), repairs `provider.bound` (`ProviderUnbound(2) -> Healthy(0)`), discovers `sample_suite.mncs`, invokes real `mncs-gen10 test` via `mncs.platform.process_live.v1` (explicit argv, zero shell), verifies exit status and captured stdout, and durably writes `test-receipt.json`.
- **`src/environment/knowledge_store.mncs`** (`mncs.environment.knowledge_store.v1`):
  - **Milestone D — Integrated Durable Knowledge**:
    - **Atlas** (`atlas-journal.log`, `AT` magic): durable append & cold-process recovery.
    - **Commons** (`commons-pressures.log`, `CM` magic): duplicate-pressure prevention (`commons_submit_pressure_dedup` returns `status=1` on duplicate, keeping store at 16 B / 1 record).
    - **RAVEL** (`ravel-experience.log`, `RV` magic): persists validated negative knowledge (`RV01:SKIP:FAIL01`) and enables a subsequent cold OS process (`ravel_consult_experience`) to skip repeating an unsuccessful investigation (`should_skip_failed_strategy=true`).
- **`programs/mncs_env_cli_live.mncs` & `apps/mncs-env-live.json`**:
  - **Milestone E — Daily-Use Native `run-app` CLI**: supports `enter`, `status`, `checkpoint`, `resume`, and `knowledge` over real `--grant-fs` workspaces, returning structured JSON on stdout.
- **`tests/native/live_ops_tests.mncs`**: added to the native test suite (**6 / 6 suites, 19 / 19 tests PASS**).

## 2. 16-Step Live End-to-End Integration Measurements (Non-Git Alpine-Style Workspace)

| Operation | Measured Latency | Observed Real OS Effects / Disk State |
| --- | ---: | --- |
| Cold `mncs-env-live -- status` | `2,625 ms` | `project_valid=true`, `needs_maintenance=true`, `non_git=true` |
| Unauthorized mutation refusal (`env_live_enter(true, false)`) | — | `admitted=false`, `refusal_code=2`, disk untouched |
| Authorized `mncs-env-live -- enter` | `761 ms` | `env-session.dat` = `ES01:ACTIVE:0001` (`sync_barriers=2`) |
| Integrated `env_live_maintain_and_verify` | `706 ms` | **129 real OS effects**, `241,373` steps, `sync_barriers=6`: `project-view.json` regenerated, `README.md` preserved, `doctor: 2 -> 0`, `mncs-gen10 test` `exit_code=0` (`413 ms`), `test-receipt.json` `verdict=pass` |
| Warm `mncs-env-live -- status` (post-maintenance) | `605 ms` (**4.3× faster**) | `project_valid=true`, `projection_fresh=true`, `provider_bound=true` (Peak RSS `77,420 KiB` including `mncs-gen10` runtime) |
| Integrated `mncs-env-live -- knowledge` | `672 ms` | `atlas-journal.log` (`AT01:ENV:ENTRY01`), `commons-pressures.log` (`16 B`, duplicate prevented), `ravel-experience.log` (`RV01:SKIP:FAIL01`) |
| Cold-process RAVEL reuse (`ravel_consult_experience`) | — | `experience_found=true`, `should_skip_failed_strategy=true`, `records=1` |
| `checkpoint` (Process 1) -> `resume` (Process 2) | `608 ms` (resume) | `env-checkpoint.dat` advanced `EC01:STEP:000001` -> `EC01:STEP:000002` (`sync_barriers=2`) |
| Stale replay refusal (Process 3 replaying step 1) | — | `recovered=false`, `refusal_code=3`, `cur_step=2` |

## 3. Installed Legacy Operational Dependency Audit (Preserved Untouched Pending Compiler Transport)

- **3 active legacy systemd user services**: `mncs-commons.service`, `mncs-control-tunnel.service`, `mncs-fabric-controller.service` (`0.2.0a31`).
- **14 legacy `~/.local/bin/mncs*` wrappers/binaries** (e.g., `mncs`, `mncs-commons*`, `mncs-fabric`, `mncs-forge*`, `mncs-harness*`, `mncs-lsp` 8.77 MB Rust, `mncs-rp`, `mncs-test-evidence`, `mncs-worker-discover`), alongside active native `mncs-gen10`.
- **6 legacy `~/.local/share/mncs-*` state/venv directories**: `mncs-atlas`, `mncs-commons`, `mncs-control-mcp`, `mncs-environment`, `mncs-fabric`, `mncs-lab`.
- **Remaining compiler/runtime blockers** (owned by the dedicated compiler agent): incremental streaming stdio / event polling (resident LSP/MCP daemons), TCP/Unix/TLS sockets (resident Fabric controller & Commons Agent Node), and compiled backend `HostCall`/effect lowering (`mncs-compiler/src/compiler/c11_backend_policy.mncs`).

## Atlas archive binding

The knowledge command now reads the Atlas handoff under the filesystem
grant. It no longer writes the three demonstration records described in
the historical measurements above. Use the Atlas archive instructions
at [Atlas 2d2fbd1](https://github.com/epi13/mncs-atlas/blob/2d2fbd1/docs/NATIVE_ARCHIVE.md)
and include the Atlas src and Doc native library roots when resolving
the live Environment app. The resolver also needs the platform modules,
Environment live_ops, stdlib and Test as described there.

When atlas.commit is present, enter and resume check the Atlas packet
before changing session state. They return the historical Markdown packet
or the sealed JSON correction. Knowledge is read-only. Missing or invalid
knowledge exits with code 6. Without a binding, enter and resume retain
their session JSON output. Consumers expecting the old knowledge success
flags must migrate explicitly. This binding assumes a trusted single-writer
workspace containing the corresponding Atlas project and operator-supplied
Test evidence. It does not deploy a service or change installed sessions.

Rollback by using the previous CLI checkout with an independent workspace.
Preserve the archive and original Test reports for recovery.

## Continuation and publication boundary

Control supplies the authenticated owner at entry. The native session consumes a
Rights decision bound to the exact session, intent, generation, owner, actor and
consumer. Only the provider may construct this projection. A change of consumer
does not change ownership. A different principal needs explicit delegation.
Discovery has no principal binding. Never infer one from a consumer label.
An unbound historical record needs a verified owner association from Control.
Terminal records remain evidence for a new session. They cannot issue handoffs.
Persist the returned transition only under the same generation fence.

The single-writer CLI initializes an absent checkpoint. An exact repeat returns
the existing record with zero new sync barriers. A pending stage, changed step
or corrupt record refuses initialization. Preserve it for reconciliation.
After a lost resume response, inspect the durable step before requesting any
further transition. Do not reinitialize an advanced workspace.

The CLI grant is scoped to its filesystem workspace. Running it does not
recover an installed Control session or issue a Rights grant. Operational
adoption requires the installed provider to supply the authenticated binding
and publish the fenced transition through Store.
