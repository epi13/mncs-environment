# Native test receipt binding

The Environment application `native-applications/test-receipts.json`
executes a single native suite through an explicitly granted Gen-10 compiler
and saves its compact receipt with the obligation and non-source measurement.
It requires the compiler's `--format receipt` support (69764f9 or later)
and a process provider with containment. The live qualification used Linux
with a user systemd session and cgroup v2.

Run from the Environment checkout with a sibling Stdlib checkout. Supply an
absolute executable path in `MNCS` and relative structured artifact paths.

```sh
"$MNCS" run-app native-applications/test-receipts.json \
  --grant-structured receipts --grant-process "compiler=$MNCS" \
  --step-budget 20000000 -- "$MNCS" request.json current.json
```

The authorized session supplies a trusted request shaped like this example.
Replace the example identity with the actual measurement before execution.

```json
{
  "schema_version": "mncs.environment.test-request/1",
  "obligation": "mncs-test.self-suite",
  "non_source_identity": "sha256:<64 lowercase hexadecimal digits>",
  "suite": "../mncs-test/tests/self_suite.mncs",
  "test_library": "../mncs-test/native",
  "stdlib": "../mncs-stdlib/library",
  "prior": []
}
```

The non-source measurement must bind manifests, selection policy, verifier,
runtime, capability settings and other relevant inputs outside the suite
source closure. A trusted caller must establish the compiler grant and
the origin of this measurement. Hash equality alone cannot authenticate them.

Keep the returned packet digest and the packet's `receipt.evidence_id`
in the trusted session record. They identify different objects. The first
binds the typed Environment packet. The second binds the compiler's full
result bytes. This adapter retains the compact receipt only.

For a subsequent run, use a fresh output path and supply one prior
reference from the trusted record, for example

```json
{
  "path": "current.json",
  "packet_digest": "<previous stdout value including sha256 prefix>",
  "evidence_id": "sha256:<previous compiler result digest>"
}
```

Place that object inside the request's `prior` array. Never obtain the
expected digest by hashing an untrusted file at the point of reuse.
Keep input, output and prior paths distinct and protect the artifact
directory from concurrent writers. Each successful call executes the
suite. The adapter does not skip tests or decide reuse.

The published `compiler_pair` array can be copied unchanged to the
corresponding native Test measured-coherence obligation. The prior receipt
must carry that same evidence ID. Keep the existing host measurement.
Changed non-source inputs set `non_source_inputs_bound` to false, requiring
the host fallback. A first run produces no pair. A missing, mismatched
or altered prior packet fails the invocation. Consume outputs only after
success and preserve older packets on failure. A failed test or an
incomplete or truncated receipt cannot publish a passing pair.

The session controller must still retain the returned pin and supply it
on the next request. This binding does not change the older live workspace
summary or install a background publisher.
