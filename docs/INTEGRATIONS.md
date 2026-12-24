# MNCS Integration Map

This document describes expected integration direction. It does not transfer semantic ownership into `mncs-environment`.

## Principle

Environment should expose a coherent view of MNCS by binding to authoritative services and artifacts. If a required machine-readable contract does not yet exist, that is an integration pressure on the owning repository—not permission to recreate the missing subsystem here.

## Realized today

Capability discovery consumes repository-owned
`family-semantic-contracts-v1.json` and `.mncs/project.json` manifests from
selected checkouts. Explicit invocation descriptors and the small documented
bootstrap spelling table provide addressing. Source fingerprints are evidence,
never a guessed command. Unaddressed capabilities remain discoverable with a
provider-owned recovery diagnostic. Test and verification inventory commands
are bound with their declared effects and exact toolchain paths. Manifest test
commands may bind multiple `command.toolchains` variables; Environment
resolves each against the selected checkout closure, passes those paths to the
test process, and retains the read-only checkout provenance. Missing or
unsafe toolchain declarations leave that test capability unavailable.

Provider invocations receive the selected Language compiler and embed paths.
When `mncs-stdlib` is selected, Environment revalidates its registered checkout
and revision before exporting `MNCS_STDLIB_ROOT` and its `library` directory as
`MNCS_LIBRARY_ROOT`. If no valid Stdlib checkout is selected, the existing
selected Language `library` path remains the fallback.

Definitions may compose read-only JSON status capabilities and mutating
reconciliation capabilities using the [entry contract](ENTRY.md). Environment
verifies the declared provider schema and readiness fields; the provider owns
startup, process identity, duplicate suppression, and recovery semantics.

Ambient observation accepts explicitly registered non-Git projects through
the workspace owner's bounded local-tree identity. It records project and
content identities, emits `repository.content_changed` on a verified content
advance, and routes that event through the declared coherence passes. It does
not invoke Git or synthesize branch, revision, or publication state for those
projects. A missing, renamed, or unsafe selected directory emits
`repository.unavailable` and preserves the last verified catalogue as stale
history until a fresh selected checkout can be verified. When the same
registered project is selected at a new path, Environment emits
`repository.checkout_changed` while preserving its project and content
identities.

The vertical proof invokes Atlas's real context capability. Test invokes
`mncs.test-result/1` through its selected provider; VM-suitable tests use the
direct `mncs-compiler` artifact producer and selected `mncs-vm` runtime, while
Stage-0 remains an independent reference lane where available. Store backs
durable session and claim objects; explicit selections persist Store package
routing for fresh processes.

Forge now publishes checkout-owned resident status/reconciliation/stop/work
invocation descriptors. The required-resident sample composes them through the
same generic service model. Status preserves selected versus live startup
provenance and verifies the native supervisor's current Language stream;
reconciliation is asynchronous and provider-owned. Neither Forge commands nor
PID/socket rules are embedded in Environment. See [entry](ENTRY.md) and Forge's
resident provider contract for responsibilities and Linux platform bounds.

The default development environment binds the Forge project root through its
selected `mncs-reference-studies` checkout and routes that exact root to Forge's
resident status and reconciliation capabilities. Forge resolves its own
configuration with its bounded workspace resolver; Environment neither embeds
an ambient config path nor interprets Forge configuration.

## Expected relationships

| MNCS area | Environment needs from it | Environment must not own |
| --- | --- | --- |
| `mncs-language` | Stage-0 bootstrap/reference identity and independent semantic oracle where supported | succession to next-generation compiler authority before it is earned |
| `mncs-compiler` | verified SSA producer, canonical VM artifact emission, build/source provenance | language semantics, VM execution semantics |
| `mncs-vm` | canonical artifact admission, bounded execution/session, runtime identity and observations | compiler lowering or language semantic authority |
| Commons | shared identities/contracts/types that are genuinely cross-system | a duplicate private type universe |
| Forge | build/verification capability bindings, build state/events, produced artifact references | build semantics or verification policy |
| RAVEL | plan identities, plan state, obligations, admission-relevant state/events | planning semantics or canonical plan construction |
| Actions | executable action/provider capabilities and results/events | action-family semantics or provider execution logic |
| Control | control-plane capability and lifecycle/event integration | orchestration/control policy |
| Automation | scheduled/triggered work capability and resulting events | automation scheduler semantics |
| Memory | durable memory/context references required by a session | memory storage/retrieval semantics |
| Store | durable object/state references and revisioned retrieval | generic persistence semantics |
| Rights / Provenance | rights claims, license evidence, provenance identities and records | rights decisions or provenance policy |
| Debug | structured diagnosis capabilities/results | diagnosis policy and debugging semantics |
| Doctor | health/readiness capabilities/results | system-health policy |
| Atlas | ecosystem/repository/service knowledge and discoverable topology | Atlas knowledge ownership or dashboard state |
| Test | test capability, results, executable verification references/events | testing semantics already owned by test machinery |
| Models / Learn | consumer/model capability discovery where relevant | model architecture, training, or learning semantics |

Names above describe the intended MNCS project family and may evolve. Integration code should bind through stable contracts/identities rather than assume filesystem adjacency or hard-code repository internals.

## Integration patterns

### Capability discovery

A provider should ideally expose enough structured information for Environment to construct a `CapabilityBinding` without provider-specific prompt instructions.

Preferred properties:

- stable provider identity,
- stable capability identity,
- contract/schema identity or revision,
- invocation/addressing information,
- authority requirements,
- availability/health information,
- result and event contracts,
- provenance hooks.

### Event integration

A provider that can change the admissibility or state of active work should expose typed events or a durable change feed.

Environment should avoid requiring every consumer to poll raw Git state, parse logs, or repeatedly query unrelated services to notice meaningful transitions.

### Session correlation

Where useful, capability invocations should carry a session/provenance correlation handle. This allows service-owned results and events to be associated with a session without making the provider dependent on Environment's internal implementation.

### Generation-fenced claim acquisition

For a claim that must be admitted only against a caller-observed canonical
Store state, read the current generation with
`mncs-env store --session <session-id> --generation`, then pass it to
`mncs-env claims <session-id> --acquire <repository> --expected-store-generation <generation>`. The guarded command
opens the Environment session without first publishing a resume event, binds
the generation to its stable request identity and claim provenance, then uses
the Store owner's atomic generation CAS for publication. A stale precondition
or a race at publication returns `publication-conflict` with
`publication_completed: false` and a stage identifying where it was detected.
Retry only after reading the new canonical generation and reconciling the
request; replaying the same request identity returns its prior admitted claim.

This option requires canonical Store persistence. The file-backed debug
projection has no canonical Store generation and is rejected for guarded
acquisition. Environment retains its authority and scope checks, and callers
do not receive Store paths or descriptors.

### Exact claim release

Release one of the caller's held claims by its stable claim ID:

```text
mncs-env claims <session-id> --release-claim <claim-id>
```

This targets that exact claim in the caller's session. It does not release a
claim held by another session or grant any additional repository or mutation
rights. `--release <repository>` remains available to release the caller's
held claims for one repository; combine it with `--claim-id <claim-id>` when
selecting one claim through that form.

### Artifact and state references

Prefer stable, revisioned references:

```text
session -> plan reference -> RAVEL-owned plan
session -> compiler artifact reference -> compiler/runtime-owned artifact
session -> memory reference -> Memory-owned record
session -> rights grant reference -> Rights-owned authority
```

Avoid:

```text
session -> copied plan semantics
session -> copied compiler metadata with no revision identity
session -> private shadow memory
session -> local reimplementation of rights decisions
```

### Rights and provenance context

The versioned binding contract is defined in
[`rights-context-binding-1.schema.json`](rights-context-binding-1.schema.json).

An Environment definition may bind one Rights manifest and one governance
profile by workspace-relative references. The Rights provider validates and
projects the selected records into a bounded
`mncs.rights-provenance.agent-context/1` view at session admission. Environment
stores that projection and the exact input digests; it does not duplicate
license or provenance decision logic.

The binding is the authority source for the projected Rights context. A
manifest, license file, dependency metadata, or governance profile cannot name
its own issuer or expand policy scope. Rights declarations and evidence remain
separate from operational agent guidance. Unknown ownership, origin, license
terms, or compatibility stay reviewable and do not block entry by themselves.

Session `canonical_governance` is a separate transition input. Environment pins
its normalized digest at WorkIntent entry and rejects later attempts to add,
remove, or replace the policy through intent attachment. Governed handoff and
acceptance use the Rights transition ledger and Environment's fixed session
lifecycle graph, with responsibility required at both transitions. The current
integration does not resolve grant issuers against an independent trust anchor
or refresh revocation and supersession state at acceptance. Its receipt chain
is therefore durable transition history over the bound records, not an
independent issuer-authenticity proof.

On revalidation, unchanged digests reuse the current context identity. A
changed manifest or profile creates a new identity and a replayable
`rights.context.changed` event. The compact view contains source references,
known term summaries, current unknowns, and actionable findings; the full
manifest and lineage remain available through Rights-owned records.

## Atlas versus Environment

Atlas answers ecosystem questions such as what projects/services exist, their relationships, and the broader state of MNCS.

Environment uses that knowledge to construct the particular working world required by a session.

A useful shorthand:

```text
Atlas:       What exists and how is the ecosystem shaped?
Environment: What does this consumer need to see and use right now?
```

A future Atlas dashboard may render active Environment sessions, but it should not require a second dashboard-specific session model.

## RAVEL / Control / Actions / Automation versus Environment

Environment carries intent and exposes capability. It does not decide every step of execution.

Conceptually:

```text
WorkIntent
    |
    v
EnvironmentSession
    |
    +-> planning/admission through RAVEL/control-plane machinery
    +-> execution through Actions/Forge/compiler/etc.
    +-> recurring/triggered continuation through Automation where appropriate
    |
    <- typed results/events return to session
```

The exact execution path is owned by those systems and may change without changing the fundamental Environment contract.

## Integration pressures recorded

The foundation campaign recorded the pressures it hit in
`pressures/registry.json` (also manageable via `mncs-env pressures`).
Each names the owning repository, evidence, desired contract, effect,
and workaround. New pressures follow the same shape.

## Integration pressures to expect (as found)

Early implementation deliberately discovered and recorded pressures such as:

- capabilities that lack stable semantic identities,
- services that are callable only through CLI/process conventions,
- results that exist only as unstructured logs,
- events that cannot be replayed after consumer downtime,
- state that lacks revision identity,
- authority that cannot be projected at sufficient granularity,
- repository/worktree ownership that cannot distinguish concurrent agents,
- artifacts that cannot be durably referenced across machines/processes.

Those findings are valuable outputs. Do not hide them with Environment-specific semantic substitutes.

## Adaptive Store consumer

Store publishes `adaptive-*` invocation descriptors and a provider-owned local
Environment definition. Select that definition explicitly for adaptive work, or
enter from the Store checkout/subdirectory. Store owns intent encoding, ranking,
codec transformation, integrity, block closure, plans and physical inventory
publication. Environment supplies exact selected runtime paths, effect authority
and session artifact transport; it contains no Store selection policy.

`python3 scripts/adaptive_store_proof.py` exercises actual Environment context,
provider inventory, and durable state as tagged regions in Store. It proves
fresh-process inspection/selective retrieval with an unrelated chunk absent,
exact reconstruction, generation-bound physical evolution, subdirectory reuse
and checkpoint/resume/handoff. See selected Store `docs/provider.md` and
`adaptive-representations` description for discoverable request fields.

Selected Store persistence also suppresses ambient `MNCS_STORE_ARTIFACT` during
retained session opening. A raw precompiled override cannot bypass selected
source/compiler artifact preparation; standalone Store callers retain their
explicit bootstrap override. The caller environment is restored after opening.

Store-backed capability invocations receive a private temporary artifact
directory. Environment restores that capability's last bundle from an
immutable, content-addressed Store record keyed by session, capability, and
binding, then publishes the bounded result through the strict Store record
provider operation. Providers receive no Store path or descriptor. File-backed
debug sessions keep their explicit state-directory sidecar behavior. Symlinks,
special files, and output trees beyond the file, depth, and byte limits are
rejected before a completion event is recorded.

Selected Store preparation and invocations share a derived artifact cache under
`STATE_DIR/provider-cache/mncs-store`. Environment supplies writable transport
storage; Store owns source/compiler-bound keys and validates cache contents.
This avoids repeated cold compilation when a sandbox cannot write the home
cache. It introduces no registry or readiness assertion independent of Store.

### Signed effect observations

An operator may configure MNCS_RELATIONS_CONFIG in the service process.
Session.check consults the Rights provider for otherwise eligible write,
mutate, execute, retire, delete, merge, publish, delegate and verify actions.
The request binds the authenticated participant, session ID, observed checkout,
normalized scope, target, revision and action. Missing evidence defers work.
No signed verdict can remove an existing protected scope or coordination block.
See mncs-rights-provenance/docs/signed-provider.md for provisioning and the
replica format. The provider extra is needed for this binding and its signed
integration test. Agents cannot supply this setting through work intent.

### Participant and resource continuity

Control supplies the authenticated principal. A consumer label alone cannot
resume another principal's campaign. A new principal needs the current
owner's receiver-bound handoff. Existing claims retain their recorded history.

For registered non-Git project scopes, supply the project, manifest, checkout
and content identities. Environment derives the existing /2 compatibility
field git_common_directory_identity from repository and project identity.
A contradictory value is rejected. Content changes do not rename the resource.

For current claim queries, read effective_status alongside live. A recorded
held lease can be expired or have an unknown deadline. The current page
reports expired_count across all pages. No release event is synthesized.

An absolute, observed clean main checkout root uses the resolved repository's
write scope for local write/mutate eligibility. A different checkout's clean
state cannot establish eligibility. Integration and retirement keep their
own exact-scope checks.
