# Entry and readiness contract

## Arrival

Use the authenticated `mncs_environment` tool. To recover after a lost response,
send `continuation` with the original project and campaign ID first. If it
returns one ready session, use its `selected_session_id`. For new work, supply
a distinct campaign ID. Here is an example for this repository.

```json
{
  "project": "mncs-environment",
  "operation": "enter",
  "arguments": {
    "definition": ".mncs/project-environment.json",
    "campaign_id": "cmp_example_ambience_review"
  }
}
```

Confirm the selected checkout, writable repositories and readiness. Select
a declared test from `capabilities.available`. The first page puts available
tests and verification executors from writable providers first, then other
available capabilities from those providers, then dependencies. Ordering is
stable within each group. When the page is truncated, request one binding
with `capabilities` and its exact `capability`, or page through the summary.
This ordering grants no additional authority. For example, call `verify`
with the returned `session_id` and `capability` set to
`mncs-environment:test/environment-ambience`. Check the provider result and
return code. A successful transport response with `deferred-coordination`
and a null return code means no test ran.

When isolation is required, prepare a clean registered proposal worktree.
For an already writable project, `scope_grant` takes `session_id`, `campaign_id`,
`repository` and `expected_authority_revision` from the current authority
revision. Use `workspace_checkout` for a workspace-relative sibling or
`checkout_path` for a repository-relative path. Supply only one, with no
absolute path or parent traversal. If required, use the approved reference
`campaign-writable-checkout:<campaign_id>:<repository>:<session_id>`.
On a generation conflict with `publication_completed: false`, refresh
`context` and recheck authority before retrying the same request.

To finish, use the operation and arguments in `actions.complete` from active
authenticated entry. The `complete` operation requires an outcome such as
`completed`. Check the returned checkpoint and claim release result.

### Compatibility CLI

The CLI examples below refer to the installed compatibility service. This
checkout no longer ships the launcher. Use the installed `mncs-env` command
with the intended state directory and backend. Selection precedence follows.

1. Explicit `--definition` and optional `--workspace`.
2. Closest `.mncs/environment.json`, walking ancestors up to the selected
   Git checkout or explicitly registered local-project boundary.
3. A read-only orientation definition for the nearest Git checkout, explicitly
   registered local project, explicit workspace, or current directory. No
   sibling scan or mutation grant is inferred.

With `--workspace`, definition discovery starts at that root and never inherits
an unrelated current project's configuration. Definition-relative
`workspace_root` resolves against the definition's directory. Campaign
definitions still require explicit workspace selection.

A project may declare `"working_checkout": "current"` to bind the project
containing its `.mncs/environment.json` or explicitly selected definition,
including a linked worktree or a registered local project without Git. Git
checkouts retain their common-directory identity. A local project must be
immediately inside its authorized workspace and have an explicit registration
in `.mncs/project.json`; Environment assigns no synthetic branch or commit.

For a non-Git project, the registration has this shape:

```json
{
  "repository": "mncs-alpine",
  "environment_registration": {
    "kind": "non-git-project",
    "identity": "mncs.local-project:mncs-alpine"
  }
}
```

The registration identity is stable across content changes. Environment
computes a bounded tree digest for observed content and detects symlink escapes,
special files, concurrent tree changes, nested project boundaries, and
conflicting selected project identities. A local project has a `project`
claim scope bound to its exact path and registration; a content refresh keeps
the project identity and refreshes the claim's observed digest. Git-only
capabilities are marked inapplicable when their declaration requires Git.
Merge, publish, delete, and retirement remain unavailable for non-Git work.
Provider source changes detected during a local read invocation produce a
`stale-provider-source` result and trigger Environment revalidation.
Ambient repository observation reuses the same bounded tree digest for local
projects. A content change emits `repository.content_changed` with the stable
project identity and before/after content digests, which invalidates the
declared coherence passes without creating branch or commit facts.
Moving a registered project preserves its project identity and content digest
while changing its checkout identity; Environment emits
`repository.checkout_changed` and revalidates the selected directory.
If the selected local directory disappears, changes registration identity, or
cannot be safely observed, Environment records `repository.unavailable`, keeps
the last verified catalogue as historical state, and marks the coherence pass
for full reconciliation.

`--state-dir` chooses persistence, defaulting to
`~/.local/share/mncs-environment`. Store is canonical; `--persistence file`
is the existing debug projection. Invalid definition/root/selection failures
occur before session creation or provider startup. Store failures identify
the provider and binding/recovery path; Environment never silently switches
persistence backends.

Inside an MNCS Control protected execution, the CLI uses Control's
authenticated Environment RPC transport automatically. Control keeps the
canonical Store path and file descriptors on the host side, admits only the
Environment CLI operations, and supplies a short-lived per-execution grant
bound to the scoped workspace. Direct Store filesystem writes remain
unavailable in the protected namespace. `env_status` and `system_status`
report whether the Control-owned transport is ready; direct CLI use outside
that execution reports a structured persistence error instead of switching
to file persistence.

## Claim discovery

Before invoking a bound operation, inspect its addressing and effect requirements:

```sh
mncs-env capabilities SESSION --preflight PROVIDER:CAPABILITY
```

`--effect-repository REPOSITORY` resolves an operation's declared consumer target
through the selected session. The existing capability action advertises this
option. The bounded advisory includes the provider/workspace roots, declared
effects, exact resolved worktree/branch scope, current availability and existing
authority evaluations, including claim conflicts and their supported next steps.
Missing typed effect context is explicit. It neither executes the provider nor
recovers, transfers or expands a claim. Authority checks retain their ordinary
observation events. Selection and bindings remain the recorded session context;
the timestamp does not turn that context into current execution permission.
Invocation still refreshes its selection and repeats every live admission and
locked checkout check. Reusing an earlier advisory cannot bypass changed state.

## Provider artifact cache

Each bound provider invocation receives `MNCS_PROVIDER_CACHE`, a directory
inside that invocation's session and capability artifact workspace. Providers
that cache generated artifacts should use this path instead of a home-directory
fallback. For canonical Store persistence, Environment restores the previous
capability cache before invocation and publishes the updated files afterward.
The artifact workspace rejects unsafe paths and is bounded to 256 files, 32 MiB
per file, and 64 MiB total.

`mncs-env claims SESSION` returns a bounded page of the latest held claim
record for each scope, including expired held records with `live: false` so
stale work remains discoverable. The default page contains at most 25 records
and reports its total, live count, and number of retained history records.
Released and superseded versions are available through `--history`, which
returns bounded claim-identity/version pages; versions are newest first
within each claim. Add `--claim-id` to scope that history to one exact claim.
Without `--history`, `--claim-id` reads the latest record for one exact claim.
`--repository` reads the bounded latest-record page and owner-liveness detail
for one repository. These read paths preserve the claim ledger and do not
change ownership.

Claims acquired without an explicit scope follow the session's selected
worktree and are nonexclusive. Repository-wide claims require an explicit
scope. An agent can propose changes in a distinct observed worktree without
acquiring a new claim. A shared-branch claim can remain relevant to
ref-changing work while local proposal edits use checkout isolation and do not
need ownership transfer. When ordinary acquisition encounters one exact
conflicting claim held
by the same authenticated operator, Control checks host liveness, fences the
old execution, and atomically transfers the claim into the selected scope.
This checkout-selection path keeps its process fence. For ordinary claim
acquisition, the existing liveness classifier may also supersede overlapping
claims it marks recoverable, in the same Store compare-and-swap as the new
claim. Terminal owners free all scopes; quietly stale or unknown owners may
be recovered only on nonexclusive scopes under the existing liveness
contract. Live, unreadable, or incomplete nonterminal owner state and quiet
exclusive scopes still fail closed. The
recovery event records the superseded claim versions; it does not assert that
an arbitrary host process was terminated or authorize a separate host-side
operation.

For an Environment-mediated provider effect against one exact, registered
worktree, the operation preflight can also supersede conflicting claims that
the same liveness classifier marks recoverable. It does this immediately as
part of the requested operation path, without creating a replacement
persistent owner claim, then refreshes claim state and repeats eligibility
before acquiring the checkout operation lock and checking eligibility again
under that lock. Active, uncertain, malformed, over-limit, and quiet exclusive
conflicts remain blocked. The recovery event points back to the authority
denial and names the superseded claim versions; each superseded claim also
retains that denial pointer in the same atomic claim transition. Invocation
provenance points forward to the recovery event. This covers
Environment-mediated provider effects only. Direct shell or Git mutations do
not pass through this operation boundary.

A `--paths` claim follows the session's selected, verified worktree by default;
the checkout and branch stay part of its identity. A local `write`, `mutate`,
or `verify` proposal can proceed in a distinct observed checkout even when an
existing claim covers overlapping paths on the same attached branch; the
preflight records that claim as coordination evidence. It does not need to
acquire or transfer that claim. Existing overlapping claims continue to
serialize claim acquisition on a shared branch. Git serializes ref writes, and
Environment requires operation-specific eligibility checks before
ref-changing execution or integration. Incomplete legacy checkout identity
remains conservative.
Writes to the same physical checkout still conflict on overlapping paths.
Use `--worktree` to select a different registered checkout. Use
`--repository-paths --paths` when a
repository-relative claim should intentionally describe a path across every
checkout. Such claims still coordinate with other claim requests, but do not
reserve isolated proposal worktrees for local edits; preflight records them as
coordination evidence. A checkout-bound worktree claim protects an overlapping
edit in the same checkout. Across distinct checkouts on one attached branch,
local proposal operations can record the overlap as advisory coordination
evidence, while claim acquisition and actions that can change the shared ref
remain constrained. Matching branch names in distinct Git common directories
do not share local refs. Older claims without common-directory identity remain
conservative. An unanchored
path claim requires that explicit flag, so a missing checkout cannot silently
create a repository-wide blocker.

Before acquiring a claim from the session's selected checkout, Environment
compares the live registered branch and HEAD with the session binding. If they
changed while the exact checkout and repository identities still match, it
revalidates capabilities and Rights in the same operation, then applies the
ordinary claim checks to the refreshed state. This handles a branch selection
or commit without a separate manual reconcile. It does not add repository
rights, transfer another session's claim, adopt dirty work, or bypass live
scope conflicts. The CLI leaves `branch` unspecified when it was not supplied,
so an entry-time branch value cannot become a stale precondition before that
refresh. An explicit `--branch` remains an exact precondition checked against
the live registered checkout. If checkout identity changes or revalidation
cannot establish a stable state, acquisition fails closed.

The refresh also applies when a claim names another linked worktree. The
session's selected checkout can anchor repository identity even when it is not
the requested claim target, so stale branch or HEAD metadata there is refreshed
before the independent target is verified. The explicit target branch remains
an exact live precondition.

Worktree claims preserve stable checkout and Git common-directory identities.
Several claims held by the same session for one exact checkout can therefore
compose that checkout once, while each claim continues to cover only its own
paths and overlapping claims from other sessions remain subject to conflict
checks. If a selected checkout projection is missing, claim acquisition may
reconstruct it from those live same-session claims through normal
revalidation; the claims do not confer rights beyond their recorded scopes.

When a base-intent checkout was previously composed from a live claim and that
claim is released, Environment may retain the same freshly verified checkout
as `observed-base-intent-checkout`. Its path, registered repository, and stable
Git identities must still match the prior selection; branch and HEAD are
refreshed from the live worktree. This keeps useful read context available and
lets ordinary claim acquisition continue after a branch advance. The
observation is not a claim, does not add mutation eligibility, and does not
adopt a foreign claim. New claims and mutations still pass their normal live
conflict, rights, and operation-specific checks. If stable identity cannot be
established, Environment removes the prior composed selection.

For a repository that is already writable in the campaign, `claims acquire`
can target a registered linked worktree directly with `--worktree` and an
optional `--paths` subset. This records ownership at that exact branch and
path scope without adding repository authority or displacing another claim.
It does not change the session's selected checkout. Use `scope_grant` when the
session must bind a different checkout; that broader selection still respects
all live claim conflicts. When whole-checkout selection conflicts but the
requested files are disjoint, a direct narrow claim can proceed if its exact
registered checkout and paths pass Environment's checks.

When a write preflight reports
`shared-checkout-needs-isolation-or-lease`, its machine-readable `next_step`
offers both `claims acquire` and an observed proposal worktree. Acquire a claim
only for the exact registered worktree and preflight scope (`--paths` when the
operation is path-scoped); when existing dirty or foreign work is intentionally
retained, acknowledge it with `--adopt` (explicit-adoption basis). This records
coordination ownership inside the session's existing writable repository and
does not add repository authority, change the selected checkout, or clear
unrelated dirty files. A proposal
worktree requires the session-bound Control worktree preparation capability.
If that capability is unavailable, use an exact claim only when the requested
scope and current claim checks permit it. Selecting a checkout in a different
repository still requires an exact owner-approved scope grant; an external
approval rejection remains in force and must not be retried with a fabricated
reference.

When a campaign already has write authority for a repository, Control may bind
one exact registered checkout in that same repository without a second
per-campaign approval token. Environment rechecks the campaign's existing
writable scope and records the checkout selection; this cannot add another
repository. Expanding a campaign to a new repository still requires an exact
owner-approved scope grant. The selected checkout remains subject to the
normal live-claim and Git-state checks for mutation.

The authenticated project continuation capsule may select one Environment
session for that short-lived grant. Control can then expose a narrow,
read-only `artifact-read` operation for the System Monitor resource sample.
Environment checks the session's current binding and invoke authority, selects
only the latest successful invocation record, verifies its immutable Store
bundle and exact file digest, and returns at most 1 MiB as base64 with the
Store reference and SHA-256. A failed latest invocation, an unselected or
different session, an unsupported Store read operation, or a non-read binding
does not expose an older artifact. This is a specific artifact consumer
contract, not a general Store object or path read interface.

On the host, the Control service receives write access only to the configured
canonical Store root. Its systemd boundary remains `ProtectSystem=strict`,
`ProtectHome=read-only`, and `NoNewPrivileges=yes`. Environment checkpoints,
claims, snapshots, Store-provider bootstrap records, Doctor evidence, and
coherence evidence use immutable Store records. Incremental repository
catalogues and cached owner-pass results are also Store evidence references;
older file-side cache references may be read during migration, while new
Store-backed writes never require `state_dir/sessions` access. The agent does
not receive a general path proxy or a filesystem grant to Store. Store-backed
entry locks also live under that configured root; file-debug locks remain
under their explicit state directory.

## Bounded workspace discovery

A repository root is a valid workspace and discovers itself, including linked
managed worktrees. An ordinary directory discovers immediate Git repositories
within existing directory and time limits. To select providers from a large
family directory without scanning unrelated work:

```json
{
  "name": "selected-development",
  "workspace_root": "../..",
  "workspace_scope": {
    "kind": "workspace",
    "repositories": ["mncs-environment", "mncs-language", "mncs-store"]
  },
  "intent": {
    "goal": "work on the selected environment",
    "repositories": ["mncs-environment"]
  }
}
```

Names select unique immediate Git checkouts or explicitly registered local
projects, at most 64; missing paths, symbolic links, and traversal are
rejected. This list declares the requested scope. Project registration,
optional Git metadata, and provider contracts remain authoritative for
identity, revisions, tools, and state. Selection persists into resume,
health, and reconciliation; bindings and toolchains use those exact roots.
Store routing is persisted for fresh-process continuation.

A selected consumer may also bind a capability it explicitly declares from a
clean direct workspace repository when that capability declares only the
`read` effect. Resolution uses the exact repository directory name first, then
bounded workspace discovery for an unambiguous case variant whose manifest
declares the exact repository identity. Environment records this as a read-only
dependency; the provider does not enter selected checkouts or gain mutation
scope.
Mixed-effect, write-effect, dirty, ambiguous, or symlinked providers are not
bound through this path. The resume revalidation report includes bounded
reason codes for consumed providers that were not bound.
The runtime binding also selects the Language compiler and embed library used
by Store. Explicit entry upgrades older package-only bootstrap metadata after
checking the same selected checkout, preserving session identity and history.
Read-only inspection never performs that upgrade; re-enter first when older
bootstrap metadata needs recovery.

For Store sessions, the small provider bootstrap record lives under
`store/environment/sessions/<session>/`; the former state-directory location
is read only as a migration source. It is not another persistence authority.

## Work reuse and continuation

Entry matches the canonical definition identity, resolved workspace root,
consumer identity, and consumer kind. One live match is resumed and revalidated.
Checkpointed work becomes active; its checkpoint and events remain intact.
Terminal and handed-off sessions are not implicitly reused. `--new-session`
explicitly creates independent work. Multiple matches return
`entry-session-ambiguous` and require `resume <session> --revalidate` or
independent entry. Changed definitions establish new work rather than silently
changing a prior session's authority. An authenticated campaign identity is
checked against all live sessions before creation. When no campaign identity
is supplied, a unique live campaign with the same authenticated principal,
work-intent identity, and workspace is discovered even if its definition
changed. A campaign may group independently scoped sessions in different validated
workspaces, as well as distinct repository intents in the same workspace.
Each entry resolves its own definition and rights; no authority is copied from
the previous session. A protected or otherwise read-only sibling checkout
selected as a toolchain input does not make that repository part of the prior
session's writable intent. Same-workspace, same-repository definition changes
still return `campaign-context-mismatch` with the recorded continuation. Duplicate
exact contexts remain ambiguous. Another principal's live campaign remains
protected across every workspace unless its owner issues a handoff.

A standalone Git repository is also a workspace. Its campaign checkout reference
uses the relative path `.` and remains selectable by exact session identity
from a fresh authenticated client. Older snapshots that omitted that reference
can be matched through their persisted root-repository observation against the
freshly verified registered checkout. This read selection adds no write rights.
Projects without a development definition enter read-only orientation; to develop,
select an owner-controlled project definition declaring the intended repository.
Orientation does not restrict later independently authorized campaign entry.

For routine agent continuation, `resume <session> --context` returns the
existing agent-facing context plus the bounded catchup capsule. It avoids
including the full binding inventory in that response. Plain `resume` remains
the detailed inspection path, including bindings and selected checkout facts;
`inspect` and `capabilities` remain available when that detail is needed.

## Durable task selectors

An authenticated caller may supply a stable `task_identity` to `enter` (CLI:
`--task-identity`). Environment hashes it with the authenticated principal,
exact Environment definition, and workspace, then stores one immutable
task-to-campaign binding through the selected Store. The external task identity
itself is not persisted. The selector only finds a campaign; normal principal,
rights, lifecycle, and claim checks still apply. The typed Control `env_enter`
MCP operation exposes optional `task_identity` and forwards it through the
authenticated Environment persistence transport. It selects a campaign but grants no rights or ownership.

On first use, Environment may adopt a prior campaign only when the authenticated
principal, Environment definition, workspace, registered checkout identity,
and live lifecycle together identify exactly one session. Environment then
binds the task selector to that campaign and session. Other campaigns on
independent registered checkouts do not interfere. A branch change does not
change the identity of the same registered checkout. If multiple live
sessions or campaigns match one exact checkout, an active exact-worktree claim
or a unique session checkpoint may identify the continuation. When neither
provides unique evidence, entry reports every conflicting identity and leaves
selection unresolved. A stale branch label alone cannot choose between
duplicates. An explicit campaign ID that conflicts with the unique
continuation is also rejected. If no prior continuation matches, Environment
derives a deterministic task campaign identity and binds it after session
creation. A retry after interrupted publication reads the immutable binding
back; a different campaign mapping conflicts. Later entries can pass only the
same stable task identity and resume its campaign without a session or
campaign ID. Independent work needs a different task identity and campaign. A
task selector cannot be combined with `--new-session`.

Entry and `reconcile` serialize per state directory and backend. A waiter
polls the kernel lock for up to 60 seconds for authenticated Store entry.
Reconciliation and other entry paths default to 15 seconds. On exhaustion
`entry-busy` reports the backend, elapsed wait, budget, and
`publication_completed: false` for that waiter. The holder may still publish.
Retry with the same identity and arguments. The lock releases on process exit.
Provider reconciliation must be idempotent across consumers and state directories.

The first discoverable entry snapshot is active and includes its full transition
history. A retry after a lost response can therefore resume the same work.
Campaign selection indexes live membership across owners and checkouts. Owner,
checkout, and live claim filters run against current candidates on every call.
Selection reuses a verified binding directory only for the same Store handle
and generation, with bounded delta replay or full reindex as fallback.

The `entry.timing_ms` response separates lock wait, persistence open, session
selection and creation or reuse, and ambient reconciliation with context
projection. The lock-held measurement ends when the response is assembled.
It excludes handle close, serialization, and transport. These timings are
observations about the current request and convey no authority.

### Completion after Git publication

For worktrees explicitly registered by the session, completion checks the Git
administrative identity, checkout path, and branch recorded at registration.
The session may commit and publish through Git. Completion still needs a clean,
merged checkout and no conflicting live claim. It checks the exact observed
HEAD again at removal and uses that tip for conditional branch deletion.
An absent registration identity, replaced checkout, or failed Git mutation
leaves the checkout recorded as retained. Branch removal has its own result.
Unregistered checkouts remain outside this cleanup scope.

## Context and actions

Entry returns `mncs.environment.entry-context/1`: identities, lifecycle,
consumer, configuration source, state directory/backend, workspace root,
bounded project and capability summaries, authority, toolchain observation,
readiness, recovery operations, and whether prior work was reused.
Each listed available capability includes its opaque `binding_id` so later
authenticated context-response evidence can be correlated to that exact
session binding. Presence in this response does not establish consumer receipt,
discovery, or successful use.
For the bounded unknown-capability count, entry also reports how many
provider-declared evidence references are present and how many lack a callable
address. The counters are declaration-level hints, not verified implementation
ownership or file integrity; `unknown_provider_declaration_scan_complete` and
`unknown_provider_declarations_omitted_count` expose coalescing truncation.
Exact provider paths remain in the detailed capability and environmental
capability projections so the first-use context does not inline reference
lists.
When a campaign matches the authenticated continuation authority, the
response also includes a compact campaign capsule with prior Environment
sessions, checkpoints, claims, repository checkout identities, branch heads,
delivery state, and unresolved pressures. It is reconstructed from
Environment and Git records; a consumer label by itself does not authorize
continuation.

When present, `latest_checkpoint` gives its durable identity, sequence,
timestamp, bounded progress text, and a bounded pending-work list plus its full
item count. `foreign_claims` lists held claims in the selected Store, including
the exact claim identity and version, owner session and consumer, effective
lease expiry, and a bounded scope summary. A held status describes the Store
lease; `effective_expires_at` applies the current lease bound. Process liveness
is established through Control's host-side claim recovery protocol, not inferred
from Environment session activity. Ordinary acquisition can recover one exact
same-operator overlap after Control fences the owner and proves its execution
has stopped. Workspace-related claims
are ordered first, followed by other claims in the selected Store, so a
protected checkout outside the current namespace remains visible.
`workspace_related` marks that projection. Worktree checkout paths are omitted
from the capsule, while the claim identity remains the durable reference to
that exact scope. Claim summaries include counts and truncation flags when
claims are present, so the consumer can request full inspection when needed.

Campaign evidence pointers and delivery reports can be published with the
Environment checkpoint command. Git evidence binds a stable identity to a
repository, full commit, and repository-relative artifact path, with an
optional SHA-256. An explicitly registered non-Git project uses
`version_control: "none"`, its stable `project_identity`, the selected
whole-tree `content_digest`, a repository-relative artifact path, and a
required artifact SHA-256; no Git commit is synthesized. Environment checks
that the exact registered project is selected, its identity and tree digest
still match, and the bounded artifact read is safe and content-matched before
publishing the reference. Content changes and unsafe paths fail closed.
Delivery reports name repository branches, commits, and remote refs.
Environment stores the supplied records in the immutable checkpoint with the
authenticated principal and consumer that supplied them; delivery statuses
remain recorded claims, not verification of remote state. A subsequent entry
reconstructs the campaign projection from that checkpoint if the session
snapshot was not updated before a process interruption.

The entry context exposes `actions.environmental_capability_projection.argv`
for the newest transport-bounded page and
`actions.environmental_capability_history_projection.argv` for an on-demand
historical scan. The latter reads at most four pages of eight campaign
references each (32 references total); the projection still bounds observation
reads and response size. The CLI uses compact JSON if indentation would exceed
that response bound. Use its page cursors and coverage fields to determine what
history was actually examined. A missing pressure in a bounded view does not
establish that it is absent from older campaign evidence.

The entry context also exposes `actions.session_activity_projection.argv` for
the selected session's bounded event, resource, diagnostic, and verification
evidence, and `actions.session_resource_samples_projection.argv` for a compact
resource-only view. Use these when the combined capability analysis summarizes
activity detail to preserve campaign evidence within its response budget. Both
actions read the same authenticated session records and do not create a
separate telemetry store.

For a focused view of declared service readiness, ambient owner-pass execution,
and linked verification evidence, use
`actions.session_service_accountability_projection.argv`. It keeps the same
session and event-page context while omitting unrelated resource and binding
details. Unknown service opportunities and unmeasured agent intervention
burden remain explicit.

## Environmental capability intelligence

The read-only `campaign-state-inspection/2` capability also includes an
on-demand `environmental_capability` projection when its response budget
permits. It correlates committed observation records with their target work
and recording context, summarizes pressure hypotheses and recurrence evidence,
and links recorded changes to verification and later observations. Check the
projection's `status`, source counts, and exact evidence references before
interpreting a result. `not-present-in-projection` means a record is outside
the current evidence page, not that it is absent from campaign history.

For the current session's capability delivery, use
`actions.environmental_capability_projection.argv` and inspect
`session_activity.capability_delivery.binding_evidence_summary` when
`bindings_truncated` is true. The summary preserves bounded availability,
context-response, use, and attribution counts when response compaction removes
the per-binding rows. Check its event-window status: missing Environment
invocation records do not account for activity through other interfaces, and
context inclusion does not establish receipt or discoverability. See
[`PROJECTIONS.md`](PROJECTIONS.md#environmental-capability-interpretation) for
the field definitions and limits.

Read the authorized session's evidence pages with `campaign-state`; follow
`next_evidence_offset` until it is `null` when a complete campaign review is
needed:

```sh
mncs-env campaign-state "$SESSION" \
  --evidence-offset 0 --evidence-limit 8
```

Use the same session identity and the returned offset for the next page. The
projection is computed for that page, so related records may need to be read
from a later page. Its `source.evidence_page_offset`, `source.evidence_page_limit`,
`source.previous_evidence_offset`, and `source.next_evidence_offset` repeat the
cursors for the page analyzed, so an agent reading only the projection can
continue in either direction. A compact `partial`
projection keeps bounded summaries and exact references; query the page
containing a relationship to inspect its linked observations together.
Improvement relations include exact evidence references for verified and
follow-up observations when those records are in the projected page; otherwise
their `not-present-in-projection` status remains page-local.

Session activity correlates Environment capability invocations with
authenticated Control read-only operations such as session inspection,
campaign-state reads, Store checks, and claim listings. Each direct operation
record carries its operation and outcome, a hashed request identity, the
authenticated Control principal and grant, an opaque local process identity
when available, and repository/environment context. Raw arguments and
responses are not copied. Control records its dispatch elapsed time, including
time waiting for that session's request lock; this is not total agent execution
time. Model identity, token use, resource consumption, and cache accounting
remain unavailable. Capture is bounded to 256 read-operation records per
session, matching the recent event-tail reconciliation bound. The projection
reports the capture count, current limit, and whether the limit has been
reached. A session persisted at an older limit resumes capture after the first
successful read under the expanded bound and clears its stale limit flag.
Calls rejected after the bound are not persisted as activity records. A
bounded request index supports retries even after the event leaves the recent
tail, and the recent tail can repair a snapshot update interrupted after event
publication. Repeated read-operation failures appear as investigation
candidates with exact event references. They describe
repetition only in that session's selected event window; cross-session
recurrence is not yet derived, and these candidates do not establish cause or
a confirmed environmental defect. Projection attribution requires the
recorded principal and environment/campaign/intent context to match the
selected authenticated session. Canonical Store-backed recent-event
projections read at most 256 verified event payloads; the current Store
generation's binding metadata is still scanned to select that page. When the
selected event window is incomplete, `session_activity.source.next_event_before_sequence`
can be passed to `projections <session> --interpret environmental-capability
--session-event-before-sequence <cursor>` to inspect the preceding bounded
page. Each historical page is explicitly partial and reports whether an older
page remains.

The same page exposes bounded `authority_denials` with the denied action,
repository when it can be matched to observed checkout facts, a normalized
reason class, and the source event reference. Raw target paths and free-form
reason text are omitted. Repeated denial patterns in one session window appear
as `authority_denial_candidates`; they identify an interaction to inspect but
do not establish that a denial was inappropriate or that the environment
caused it. Historical overlapping-claim denials retain their structured
`claim_conflict` evidence where recorded; missing historical blockers and
scopes remain `not-recorded` and are not inferred. New overlapping-claim
conflicts are recorded as coordination deferrals, with bounded blocker and
repository-relative scope evidence plus an actionable `next_step`. They appear
in `session_activity.coordination_deferrals`, not as policy denials. Neither
the historical denial records nor new deferrals establish that a concurrency
condition was unnecessary or what happened after the decision. New authority
denials and integration preflights
include campaign and WorkIntent identities when available; projections retain
these references without copying objective prose. Older records remain
explicitly unlinked rather than being assigned the current objective. Absolute
checkout targets are attributed only
through observed checkout paths. Merge and publish decisions require writable
repository authority and an exact operation scope; an agent's persistent claim
is not required. Overlapping claims remain visible as coordination evidence,
but they do not establish a persistent exclusive right to block integration.
Actual conflicts are left to the repository operation's native concurrency
protection, such as a fast-forward-only merge and a non-forcing push. The
preflight does not reserve the scope or guarantee that the operation will
succeed.

Retirement uses a narrower consistency boundary because it deletes a branch or
worktree. If authority evaluation returns `defer` for a missing exact-scope
lease, the CLI reports `coordination-deferred` with the evaluator's
`required_coordination`, `coordination_status`, and `next_step`. This is not an
owner-approval request, and no retirement operation has run. A policy `deny`
and an explicit `escalate` remain separate outcomes.

Local proposal writes and verification can proceed without a persistent
claim when the request identifies an exactly observed, attached non-main
worktree separate from the repository root. An isolated proposal worktree can
be used for local `write` or `mutate` even when the session has no
repository-wide write scope. This eligibility does not authorize command
execution, merge, or publish; merge and publish still require writable
repository scope and an exact operation scope. When the request names the
repository and the session has selected a checkout, Environment refreshes that
selected checkout and uses it as the proposal scope; callers do not need to
repeat an absolute worktree path or supply a claim ID. The repository root
keeps its existing clean-state or claim requirements. A path-scoped claim only
covers write preflights whose requested paths fall within that claim; a
whole-checkout preflight is broader than a path-scoped claim. Environment
reports that mismatch directly and recommends narrowing the operation scope or
extending the same session's claim. This is a coordination defer, not a request
for approval or a transfer. A repository-wide claim remains visible as
coordination context but does not reserve every proposal branch; claims naming
the same checkout, overlapping paths, or the same attached branch still
block. Retirement requires writable repository rights and an exact target;
the retirement adapter checks target state and applicable live claim
conflicts. Each accepted proposal
preflight is recorded as `authority.proposal-eligible`; when an absolute target
or selected proposal checkout is freshly inspected, the event also records
bounded checkout identity, branch, HEAD, and working-tree status at preflight.
It records eligibility and a local preimage, not an executed edit or its
outcome, and records whether repository write scope was present at proposal
time. Merge and publish always require a fresh writable scope and exact
operation preflight.

For a proposal in an unselected worktree, pass its explicit worktree scope
without acquiring a claim:

```sh
mncs-env authority "$SESSION" --action write \
  --target mncs-environment \
  --scope-json '{"kind":"worktree","checkout":"/workspace/mncs-environment/.worktrees/change","branch":"campaign/change","exclusive":false}'
```

Environment verifies that exact checkout is currently registered and still on
the named branch, then records its fresh HEAD and working-tree state with the
proposal eligibility event. The worktree need not be selected or present in an
earlier workspace projection. This remains a non-executing eligibility check:
it creates no claim, grants no repository rights, and does not perform the
proposed edit.

For up to four unique recorded blocker claim IDs, the projection also performs
a bounded targeted read of current claim records and exposes a separate
`current_claim_state` observation. Its `observed_at`, current claim version,
owner relationship, and existing liveness verdict describe projection time;
they do not reconstruct denial-time state, establish that the denial was
appropriate, or authorize claim recovery. Missing, invalid, unreadable, and
over-limit lookups remain explicit. The original event evidence is unchanged.
Canonical Store owner-liveness checks read at most 256 recent event payloads;
if that tail is incomplete and contains no owner activity, the state stays
unresolved and claim recovery fails closed.
`session_activity.claim_recoveries` projects bounded `lease.recovered-and-acquired`
events with the new claim and superseded claim versions. This records that the
claim transition completed; it does not claim later development work succeeded.

Authority decisions distinguish integration eligibility from coordination
state. A claim never grants writable repository authority: protected-scope and
writable-scope policy is evaluated before claim overlap, so an old or foreign
claim cannot make an otherwise ineligible write appear to be a coordination
problem. When a writable session is blocked by an overlapping claim, the event
records that authorization is eligible while shared-mutation coordination is
blocked; this does not require an ownership transfer. A claim remains a bounded
coordination lease used to protect shared mutable state. Merge and publish need
an exact destination scope and writable repository authority, but do not
require a persistent claim. With an observed
checkout, evaluate the operation directly:

```sh
mncs-env authority "$SESSION" --action merge \
  --target "$CHECKOUT"
```

To evaluate a different registered destination while addressing the repository
by its logical name, pass the exact operation scope directly:

```sh
mncs-env authority "$SESSION" --action merge \
  --target mncs-environment \
  --scope-json '{"kind":"worktree","checkout":"/workspace/mncs-environment/.worktrees/change","branch":"campaign/change","exclusive":false}'
```

`--scope-json` and `--claim-id` are mutually exclusive. The explicit scope is
revalidated against the registered checkout and branch; it neither creates a
claim nor changes writable repository authority.

When the target is the repository name, Environment resolves its destination
from the session's selected checkout or a unique matching workspace root. If
neither is projected, it may use the registered checkout containing the
session's `.mncs` definition. The destination is checked against the repository
identity and refreshed before evaluation; a cached branch is not treated as a
lease. An explicit operation scope continues to enforce its named branch.

The check refreshes claim holders and the observed checkout, records any
overlapping claim scopes as coordination evidence, and records the decision.
It does not reserve the scope; the repository operation must enforce its own
concurrent ref update. Supplying `--claim-id` is optional and uses only a live
claim owned by the selected session. Claims remain available to describe
concurrent work and coordinate ordinary writes, delegated work, and retirement;
they do not grant merge or publish eligibility. Missing operation scope reports
`required_coordination: operation-scope` only when Environment cannot resolve
one registered destination from those sources; an explicit operation scope can
then be supplied without asking for another agent's claim or owner approval.
Coordination-only prerequisites return `verdict: defer` and emit
`authority.coordination-deferred`; they do not emit an authority escalation.
The bounded `session_activity.coordination_deferrals` view exposes sanitized
scope, required coordination, next step, objective references, and event
provenance without copying local target paths or free-form reasons. Protected
repositories, claim fences, and repositories outside the campaign's writable
authority remain blocking conditions. Foreign overlap claims still block
ordinary mutations; they are advisory for merge and publish, where Git's
ref-update checks enforce concurrent integration. `retire` and `delegate`
retain scoped coordination requirements; `delete` remains owner-approval gated.

Observation source summaries keep registration status separate from
`content_integrity_status`. A selected source blob is marked
`content-integrity-verified` only after its committed Git content matches the
recorded digest; an observation already verified by the projection is marked
`record-integrity-verified-in-projection`. When the session has explicit
workspace read authority and a complete workspace-root scan, a pointer outside
the selected checkouts may be verified using one bounded discovery for its
named repository under that root. This does not select the checkout or grant
write authority; a matching digest is reported as
`workspace-read-only-content-integrity-verified`. Pointers without that
authority or a uniquely resolved in-root checkout remain
`outside-selected-session` and are not read. Compact projections retain up to
four source pointers per observation and their integrity status; the exact
observation evidence reference can be used to inspect the complete source list.
The projection source reports unique valid pointer and verified/not-verified
counts; source blob reads are limited to 512 KiB each, share the eight-second
projection budget, and are capped at 32 source pointers per page. Workspace
discovery shares that deadline and is limited to two seconds per repository.

Campaign metadata updates use optimistic concurrency. Copy the
`campaign_state_checkpoint_id` from the current capsule into
`--campaign-base-checkpoint`, or use `none` before the first campaign metadata
publication. The evidence JSON is a bounded window of at most 128 references
in append order. When new evidence overflows that window, only the oldest
prefix may roll off; immutable prior campaign-state checkpoints retain each
evicted reference in the digest-linked history. Existing identities cannot be
rebound or reordered; references roll off only as new ones are appended.
New first-party JSON observation references under
`evidence/environmental-capability/` must include `sha256`, so the capability
projection can verify the committed record bytes before interpreting them.
Older digestless references remain readable as history but cannot be
integrity-verified. Generic campaign references may omit a digest. For example:

```sh
mncs-env checkpoint "$SESSION" --progress "delivery verified" \
  --campaign-base-checkpoint chk_current \
  --campaign-evidence-json '[{"identity":"ev_env_delivery","repository":"mncs-environment","commit":"FULL_GIT_COMMIT","path":"evidence/delivery.json"}]' \
  --campaign-delivery-json '{"status":"delivered","repositories":[{"repository":"mncs-environment","branch":"main","head":"FULL_GIT_COMMIT","status":"pushed","remote_ref":"origin/main","remote_head":"FULL_GIT_COMMIT","evidence_identity":"ev_env_delivery"}]}'
```

The campaign-state command returns the newest evidence page and its total
count. The `--evidence-offset` and `--evidence-limit` options read older
bounded pages; the response includes the page offset, truncation state, and
next offset. Version 2 campaign checkpoints store only each publication's
new evidence segment and a digest link to the preceding campaign state, so
history remains reconstructible without copying the full ledger into every
checkpoint.

`actions.*.argv` is directly executable and preserves the current interpreter,
CLI path, state root, backend, and session. It works from another directory and
with paths containing spaces. `next_commands` contains the canonical next
action: reconciliation for blocking requirements, capability discovery for
usable work. It does not prescribe repeated reconciliation for unaddressed
optional provider contracts.

`status`/`context` are historical snapshots, labeled `observation: snapshot`.
`inspect` exposes complete binding, authority, continuation, and event state.
`health` checks current workspace availability, executable permissions,
bound toolchain presence, and declared provider probes, labeled
`observation: live`. Health does not participate, write session events,
start services, acquire claims, or advance cursors. Probe capabilities must
be explicitly addressed and declare only read effects.

## Readiness and reconciliation

Readiness describes the selected workspace and definition's requirements,
independently of durable session lifecycle:

| State | Meaning |
| --- | --- |
| `ready` | Discovered substrates are available and declared provider probes satisfy their contracts. |
| `degraded` | Required checks pass, but optional capabilities/services are unavailable, or no callable capabilities were found. |
| `blocked` | A required capability/service or complete workspace observation is unavailable. |

The first-use `capabilities.availability_attention` view makes the selected
binding snapshot's operational gaps inspectable without another query. It lists
at most eight explicitly unavailable bindings with their capability/provider
identities, stable reason code, observation time, verification basis, and
bounded dependency resolution facts such as the missing repository and
required environment variable. Free-text reasons and filesystem paths are
omitted. `unavailable_bindings_omitted_count` reports bindings beyond that
limit. Unknown bindings remain distinct: the context aggregates their bounded
reason-code counts without listing each binding, and reports unknown bindings
that have no reason code. Use the `capabilities` or `health` action for the
full binding view. These values come from the selected session snapshot;
`readiness.observation` indicates whether the snapshot was revalidated.

Substrate availability is explicitly labeled; it does not prove a compiler's
semantic correctness or that a service is resident. Unaddressed provider
contracts remain discoverable with stable diagnostic codes. Fingerprints
never authorize invocation. Reconciliation rediscovers bindings, so deleted,
restored, added, and changed provider descriptors are reflected in ordinary
sessions as well as campaigns. Incomplete scans preserve prior complete facts.

Providers can be composed declaratively:

```json
{
  "required_capabilities": ["provider:status"],
  "services": [
    {
      "identity": "provider:resident-service",
      "required": true,
      "probe": {"capability": "provider:status", "argv": []},
      "reconcile": {
        "capability": "provider:reconcile",
        "argv": [],
        "effect_target": {"repository": "selected-consumer"}
      },
      "response_schema": "provider.service-status/1",
      "ready_when": {"/state": "ready", "/workspace_identity": "expected-workspace"}
    }
  ]
}
```

Referenced capabilities must come from provider declarations. Status is a
read-only JSON contract. `ready_when` contains JSON object pointer/value
comparisons; include provider/workspace identity where applicable to prevent
trusting a service for a different workspace. The response schema must match.
Environment preserves selected fields, observation times, stable diagnostic
codes, and recovery addressing; provider domain status stays provider-owned.

A service may declare `environment_from_service` to compose a runtime with an
earlier ready service's observed contract:

```json
"environment_from_service": {
  "MNLS_SERVICE_SOCKET": {
    "service": "mncs-language-service:resident-workspace",
    "pointer": "/provider_observed/event_transport/socket"
  }
}
```

The referenced service must precede the consumer in the declaration and be
ready. Environment resolves the JSON pointer separately for read probes and
recovery invocations; missing or stale source evidence blocks the dependent
provider from running. A `_JSON` variable may encode a bounded string list.
This lets Forge attach to the selected Environment LS stream without embedding
workspace paths in Forge configuration or starting a duplicate service.

Entry or explicit reconciliation probes first, delegates recovery only for
nonready services with a recovery declaration, then probes again. Ready
services are reused. A schema mismatch requires contract repair before
automatic recovery. Recovery uses normal session invocation, including
provider effects, claims, authority, and result/event provenance. A denied or
pending escalation cannot start a process. Environment never kills a PID,
removes a socket, or adopts foreign work as a startup workaround.

When reconciliation changes a selected consumer checkout instead of the
provider checkout, `effect_target` names that repository. Environment resolves
it to the exact checkout observed by the current session and checks applicable
proposal eligibility or claim scope before invocation; an isolated selected
non-main linked worktree can pass the fresh proposal eligibility check without
a persistent claim, while shared mutable targets retain their scoped lease
checks. Provider-supplied ambient paths are not accepted. Direct
`mncs-env invoke` calls can select the same boundary with
`--effect-repository <selected-repository>`.

Environment serializes provider mutations that resolve to the same checkout
with a kernel-scoped directory lock acquired before the fresh eligibility
check. The lock creates no file or persistent owner claim, waits at most 15
seconds, and releases after result publication or process exit. Its invocation
and completion events carry the operation identity, checkout identity, wait time,
and release outcome. A bounded wait timeout emits `effect.operation-deferred`
and launches no provider process. After acquiring the lock, Environment also
compares the initial and locked preflight fields; a changed checkout identity,
branch, or HEAD defers the provider and records both preflight events. Changes
in clean/dirty status alone do not block compatible uncommitted work. This
detects only changes visible in those bounded fields; overlapping edits within
an already-dirty tree may remain indistinguishable. The lock and
preflight do not fence direct shell or Git activity or resolve semantic
conflicts. Separate worktrees remain independently usable, while shared-main
and other protected mutations retain their existing scoped checks.

There are at most 16 service declarations. Each read probe has a three-second
limit, within a 15-second aggregate probe budget; recovery has ten seconds per
operation within a 20-second aggregate budget. A final probe pass verifies
recovery. Providers needing longer asynchronous startup should return bounded
state and converge on subsequent reconciliation.

Entry/health/reconcile return exit 5 for blocked readiness and still emit
structured context. Degraded readiness returns 0 so optional gaps do not
prevent work. Invalid inputs, persistence failures, ambiguous work, and busy
entry return 2 with JSON diagnostics. Status remains read-only even when the
historical observation is blocked.

## Boundaries and current gaps

Environment owns selection, composition, session continuity, observation,
and invocation transport. Providers own startup semantics, service identities,
health meaning, and process lifecycle. Rights and claims still govern writes.
The filesystem lock is bootstrap infrastructure, not workspace ownership.

Forge publishes resident status/reconciliation/stop/work descriptors. To require
that provider, enter with `--definition samples/forge-resident.environment.json`.
The sample selects Language Service explicitly and binds `.mncs/forge.toml`
from the selected Environment checkout. Ordinary local entry retains its
existing six-provider definition; Forge residency is an explicit requirement.
An unavailable required descriptor blocks; optional gaps remain degradation.
An isolated selected non-main provider worktree can use execute/write effects
after Environment freshly verifies its registration and proposal eligibility.
Shared mutable targets and whole-tree Doctor remediation retain their explicit
claim requirements.

Service `argv` also accepts `{"repository": "mncs-environment", "path":
".mncs/forge.toml"}` references. These resolve only through selected capability
roots, reject traversal/symlink escapes, and survive cwd changes and campaign
relocation. Missing selection is diagnostic; no sibling path is inferred.

`mncs-env retire <session> --repository <checkout> --inventory --dry-run`
emits a machine-readable inventory of local branches and registered worktrees.
It reuses the normal retirement checks, includes current claim holders, and
reports missing or out-of-scope checkout paths without pruning them. Inventory
is read-only; deletion still requires individually selected targets and a
separate retirement invocation.
For branches with unique patches, inventory also searches up to 4,096
canonical commits for a single-parent commit with the same merge base and tip
tree. A match is reported as a squash-merge candidate, remains non-retireable,
and requires merged-PR confirmation plus the explicit commit evidence below.
The bounded search reports whether its canonical history scan was complete.
Local retirement requires writable repository rights and an exact branch,
registered-worktree, or metadata-prune operation. A persistent claim is not
required; the retirement adapter verifies target safety and applies its
existing live-claim conflict checks before removing a worktree or local
branch. Prune only removes metadata for worktree directories already missing.

Squash-merged branches may retain commits that `git cherry` cannot match to
the single commit on the canonical branch. Supply
`--squash-merge-commit <full-sha>` with exactly one `--branch` or `--worktree`
target after verifying the merged pull request. Environment accepts the
evidence only when that commit is reachable from the canonical ref, has one
parent equal to the branch's merge base, and its final tree exactly matches
the branch tip. The commit SHA is recorded in the retirement intent and
receipt; an arbitrary tree match or an unverified branch remains protected.

When the authenticated Control bridge runs retirement from its owner namespace,
it supplies the exact protected-project-to-host-project path mapping. Environment
uses that mapping to match Git's registered path while retaining the original
registration in inventory. For linked worktrees whose `.git` pointers name the
protected `/workspace` alias, Environment runs status and Git-native removal in
a nested bubblewrap with that one project mounted writable, system tools and
configuration read-only, and network, home, Store, and unrelated projects
unavailable. Status includes ignored files so retirement preserves local
outputs as well as tracked and untracked changes. If the restricted namespace
cannot be established or Git cannot verify the checkout, retirement remains
unknown and preserves the worktree metadata.

Provider diagnostics, selected identity, observed identity, and recovery remain
structured in service observations. Reconciliation preserves the provider JSON
response; transport success is separate from subsequent verified readiness.
Readiness also retains a schema-valid provider failure report when the process
exits nonzero: the process status, provider status/reason, and bounded component
evidence stay visible, while the service remains unavailable. Empty stderr does
not hide a provider's structured stdout diagnosis.

Health rechecks the selected reference/compiler/runtime checkout revision,
branch, and recorded clean state, including on a reusable Doctor-epoch path.
Revision or worktree drift marks the execution selection stale and blocks
compatibility until Environment reconciliation durably rebinds and verifies
the providers. Missing checkout provenance stays unproven; health does not
silently promote the current checkout into the session's selected identity.
Forge owns live challenge, process birth/pidfd control, runtime artifact identity,
Language stream validation, and asynchronous startup. Environment owns none of
those internal rules. See Forge's `docs/RESIDENT_PROVIDER.md`.
The selected Stage-0, next-generation compiler and VM now expose embedded
provider-owned receipts over compiled source/dependency inputs, build
configuration, toolchain executable identities and the resulting executable
digest. Doctor compares each receipt with the selected executable before
declaring compiler/VM compatibility. These are local build observations, not
independent attestations; the old `MNCS-TOOLING-9E7E149C94D9` pressure is
narrowed to external attestation and reproducible-build verification rather
than missing local producer identity.

Python remains the process/Git/Store/file transport substrate; native MNCS
capabilities are invoked through the same session binding interface.

An unwritable state location reports `entry-state-unwritable` with the explicit
`--state-dir` recovery action. Environment does not silently select a new state
store. Keep the chosen state directory in subsequent actions to preserve work.

Store publishes its own local Environment definition and adaptive operation
descriptors. See selected Store `docs/provider.md`; Environment only composes
those operations. `scripts/adaptive_store_proof.py` provides a real consumer
proof from entry through physical inventory evolution, selective retrieval and
durable handoff.

## Concurrent session mutations

Store-backed session snapshots are immutable revisions. Two participating
commands that loaded the same revision can race; Store refuses differing
contents instead of overwriting committed state. Environment reports
`session-snapshot-conflict` with the session and revision. For an invocation,
`capability_may_have_run` is true: inspect durable events and invocation
artifacts before retrying. Serialize mutating commands for one session;
read-only inspection can run independently. Entry's reuse lock does not
serialize every subsequent participant. Safe concurrent snapshot convergence
and durable invocation receipts remain Environment responsibilities.

New claim leases accept 1 to 168 hours (default 24). A continuing owner
reacquires its exact scope to renew it. Older records retain their original
expiry in history, while an overlong lease stops blocking at acquisition plus
168 hours; inspectors expose that effective deadline. Session activity alone
does not renew a claim. A recoverable stale or terminal-owner scope is
automatically superseded during acquisition; live or unresolved ownership is
never silently taken. The new holder and superseded history publish in one
generation with `recovered_from` provenance. Release and explicit transfer
publish their related claim versions in one generation as well. Acquisition
and recovery publish their ownership transition in one generation, so an
interrupted recovery leaves either the prior owner or the admitted successor.
Retry identities let
a caller read back an outcome after losing the response. Transfer preserves the
source claim's lease start and deadline instead of restarting the lease; the
owning session event records when the transfer was observed. This keeps the
immutable claim batch identical when the same request is retried after an
interrupted Store publication.

## Session-owned disposable workspaces

Use `mncs-env scratch <session> --allocate <label>` for temporary experiment
builds. It returns a private path under the selected Environment state directory.
For example, pass that path as `CARGO_TARGET_DIR` to a build. Repeating the label
reuses its registered workspace; reopening the session preserves the allocation.
The entry context exposes the exact command through `actions.scratch`.

These directories are explicitly disposable. Publish logs, receipts and other
durable results outside scratch before completing or failing the session.
Checkpoint and handoff preserve scratch. Completion and failure automatically
remove matching owned workspaces, including allocations interrupted between
filesystem creation and snapshot publication. `mncs-env scratch <session>` lists
the recorded paths, and `--clean` retries cleanup, including for terminal sessions.
A completion retry also retries deferred scratch cleanup.

Environment allocates the paths itself; this interface cannot adopt arbitrary
existing directories. It checks private directory ownership, the allocation
marker and recorded filesystem identity, and preserves replaced paths, symlinks,
unrecognized state and workspaces still used by observable Linux processes.
Process inspection is an additional observation, not a process fence: callers
must stop owned jobs before ending the session. A deferred/preserved cleanup is
returned as `scratch_cleanup.pending` and remains recorded for retry.

Scratch allocation does not schedule builds or define compiler/cache semantics.
It owns the lifetime of local disposable storage. Forge and other producers
continue to own their execution and artifact contracts. Historical unregistered
build directories require a separate audited cleanup; the allocator never
silently classifies them as disposable.

## Selecting response detail

The established expanded JSON remains the default for CLI and Python consumers.
For lossless inspection with repeated observations represented once:

```bash
mncs-env resolve --definition .mncs/environment.json --compact
mncs-env workspace --root /path/to/workspace --repository mncs-environment --compact
mncs-env inspect SESSION --section workspace --compact
mncs-env inspect SESSION --section bindings --compact
mncs-env capabilities SESSION --capability PROVIDER:CAPABILITY
```

`--compact` adds `representation: shared-json-pointers`. Repeated worktree
inventories, checkout observations and toolchain provenance use `{"$ref":
"#/..."}` references to an equal observation in that same document. These are
RFC 6901 pointers (including `~0`/`~1` escaping), not external files or new
persistent records. Resolve a pointer against the whole response; its target
retains the observed revision, checkout identity and provider source reference.
No operational information is dropped. Omit `--compact` for fully expanded
records. The option is explicit so consumers expecting nested lists or dictionaries
continue to receive their established representation.

`inspect --section` selects workspace, bindings, authority, readiness or a bounded
recent event page before assembling unrelated inspection details or loading full
event history. Unqualified `inspect` retains its detailed historical contract.
Capabilities can be selected by capability identity or binding ID; a missing
identity is an error rather than an empty successful result.

Global `status` retains its historical session-ID inventory. `status --summary`
returns its count without IDs; `status --limit 25 --offset 0` returns a bounded
page with a continuation offset. Neither hydrates historical session snapshots.
Use project entry/continuation to select authenticated work; an inventory ID is
not permission to resume another owner's session. Recorded context and readiness
remain historical observations; `health SESSION` performs live read-only probes.

## First-contact navigation and authority boundaries

For protected MCP entry, select an existing authenticated continuation before
creating independent work. The bridge assigns the consumer and prefers the
project-owned `.mncs/project-environment.json`; standalone CLI discovery selects
`.mncs/environment.json`. Inspect `configuration.source` and `work_intent` to
understand which owner-controlled definition was selected. This distinction is
reported, not resolved by changing repository authority or silently combining
provider sets. An explicit standalone definition can match the protected entry.

`projects` prioritizes selected writable checkouts and selected provider
checkouts, then other root repositories, before historical linked worktrees.
`project_count` remains the complete checkout-inventory count for compatibility;
`projects_truncated` tells the consumer to use `actions.workspace` for all rows.
Unknown checkout cleanliness remains null, not an invented clean result.

`actions.capability_summary` (or `capabilities SESSION --summary`) returns at most
25 binding summaries by default, including available, unavailable and unknown
states with their recorded reasons. `--limit` (1..100) and `--offset` traverse the
same snapshot. `--capability ID` returns the full original binding and provenance;
`--preflight ID` gives operation-specific effect/claim advice. The unqualified
capabilities command and its existing action remain the expanded list. Normal
nonblocking entry now suggests the summary action instead of expanding every
binding. Nothing in the summary authorizes an invocation.

MCP retains Environment's existing bounded configuration, continuation, action
and availability-attention fields. It keeps its established string capability
list while adding the original bounded binding summaries and accurate total/
omission counts. Explicit `inspect` section/compact requests pass through without
being compacted a second time into a context that loses the requested details.
The same authenticated selected-session and RPC positional checks still apply.

Environment composes authority, readiness and session lifecycle. Atlas supplies
ecosystem orientation; Language Service supplies semantic observations; Forge
owns retained execution and Doctor owns diagnostic policy. Repository commit
frequency or generated-file age does not establish provider abandonment. The
real Atlas context capability is exercised by the existing vertical proof.
