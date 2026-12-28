# Pressure reconciliation

The session supplies a trusted inventory and a separately obtained Commons
snapshot. Run in a scoped structured workspace with distinct input and
output files and a sibling Stdlib checkout.

```sh
"$MNCS" run-app native-applications/pressure-sync.json \
  --grant-structured snapshot --step-budget 20000000 -- \
  inventory.json commons.json plan.json
```

Supply exactly three paths. Short or extra argument lists and a destination
identical to either input return exit 2 with `args` before snapshot access.

The inventory has schema_version `mncs.pressures/1` and a nonempty
`sources` array of up to 128 entries. Each source carries `repository`,
`path`, `identity`, a 40-digit Git `revision` and a 64-digit `sha256`.
Use lowercase hex and the exact revision that supplied the report. For
Environment rows the hash covers compact, sorted-key JSON with ASCII escapes.
The first three fields form the key. Duplicate input keys invalidate the run.

The Commons input has schema_version `mncs.commons/1`, its Git `revision`,
up to 128 `observations` and up to 256 `visible` pressure IDs from the
regenerated view. Project one authoritative head per key, excluding
superseded history. Each head contains the full `source`, the Commons
`pressure` ID, and an `accepted` boolean for registry admission. This
boolean says nothing about whether a pressure is resolved. Supply only
the relevant view slice for the reporting repository.

The `mncs.plan/1` output includes `commons_revision`, `sources`, the
`current` count and a parallel fixed-size `decisions` array.

| Code | Session action |
| --- | --- |
| 0 | Current. Skip submission. |
| 1 | Missing. Submit through Commons authority. |
| 2 | Revision or content changed. Refresh the observation. |
| 3 | Rejected. Inspect the rejection before retrying. |
| 4 | Missing view entry. Revalidate the Commons projection. |
| 5 | Conflicting heads or view entries. Resolve ambiguity. |
| 6 | Unused capacity beyond the source count. |

Exit 0 means all supplied rows match. Exit 5 publishes a plan with pending
work. For any other exit discard the output, including old plans at that
path. Reopen Commons after publication and compare again before declaring
success. Identical snapshots produce identical plans.

This binding compares supplied projections. The session still owns
collection, authentication, coverage, submission and scheduling. The
binding has no Git, process or publication authority over Commons.
