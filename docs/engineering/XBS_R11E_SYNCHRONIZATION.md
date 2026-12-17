# R11E — synchronization (work in progress)

Scope: RD-006 through RD-008, without changing original acceptance cases.

The daemon signs a coherent event/status observation from its own in-memory state,
refreshes it at idle, and marks a stopped/recovery-required daemon as not live.
Legacy one-shot transitions retain one publication per semantic change. Native
transition IDs are retained across heartbeat publications. The companion persists
an observation with its exact key, sequence, digest and issued time, instead of
pairing arbitrary cached status with a separate report. The monitor processes
stable reads as well as changes. An authenticated live observation is required
for QS mutation and Tasker state satisfaction; fallback remains display-only.
The 120-second freshness limit applies to signed issuance, not only read time.
A signed Tasker condition can request a coalesced read without blocking its
broadcast; it returns UNKNOWN when it has no current verified state. Listening
tiles also request a bounded refresh with existing root grant; a tap refreshes
and checks the original action, and event stop requires explicit confirmation.
Tasker event fields use a matching bounded pass-through allowlist. Controller
receipts bind action and event (including default manual and quoted safe-off).
A locally interrupted mutating command is not a verified daemon cancellation.

Verification: Go daemon/bridge regression and pure JVM policy checks are feasible
locally. Android build, Room/SharedPreferences integration, real Tasker host,
SystemUI lockscreen behavior and device acceptance remain external. The bounded history and dispatch reconciliation below address intermediate observations and process death. No physical qualification is claimed.

## Bounded history and reconciliation

The HMAC covers the current observation and its bounded history in one atomically
replaced envelope. The ring retains at most 64 changed observations and 96,000
encoded bytes, additionally bounded by the envelope limit. The epoch, publication
sequence and eviction floor make lost history explicit; heartbeats do not create
transition records. Each retained record contains the historical profile state,
change identity and issuance timestamp. A verified new consumer baselines rather
than replaying arbitrary pre-attachment events. A known consumer resumes from its
persisted cursor, reports overflow/epoch gaps, and consumes retained transitions
in order. No history from an unverified envelope is dispatched.

The companion commits each consumed record, latest UI snapshot, cursor and
Tasker outbox in the same synchronous preference transaction. Historical Tasker
variables use the associated historical snapshot. Outbox entries bind to the
pinned host and key identity; pending entries resume, while a send interrupted
in the sending phase is recorded as unknown without replay. Submission is not
proof of Tasker execution. The last 32 dispatch outcomes and durable uncertain
send/gap counts are retained. Oversized batches are reported as gaps rather than
silently replayed. Android cannot provide an exactly-once acknowledgement for
Tasker's request-query broadcast; ambiguous sends require review. State queries
remain separate from transition delivery.

The daemon reports both loaded and observed on-disk configuration generations.
A mismatch blocks start/resume before the applying marker and prevents new
automatic effects; already owned effects can still be restored. An explicit
reload revalidates and publishes the applied generation. The companion invalidates
configuration/list/rule caches on authenticated generation changes and tiles do
not authorize starts/resume against stale configuration. CLI `config set` shares
the companion transaction directory lock, refuses unresolved journals, supports
`--expect-config-sha256`, and checks the preimage and resulting generation.
The editor merges disjoint changes, refuses competing leaves/renames/deletions,
and revalidates managed list ownership and exact list/config preimages before
promotion. Arbitrary noncooperating external file writers cannot be serialized
by this lock; their detected changes require review rather than silent reload.

## Cumulative acceptance audit

- CLI/daemon: real Go tests exercise signed rapid transitions, bounded retention,
  heartbeat suppression, tampering, sequence gaps, key rotation, generation lock,
  stale write refusal, unresolved companion journal refusal, queued start refusal,
  scoped restoration and reload convergence. The same bridge command is used by
  the companion verifier; the legacy snapshot contract remains accepted.
- Companion/Tasker: named Android tests cover ordered history consumption,
  duplicate refusal, overflow, interrupted/pending dispatch, changed host identity,
  and disjoint/competing profile edits. Host-driven GX03 stage A/B exercises the
  actual persisted history journal and outbox over external `am force-stop`.
- Quick Settings: retains exact authenticated observation/receipt checks and
  blocks new starts or resumption during configuration conflict. Physical tiles,
  lockscreen, real Tasker dispatch and Android build/instrumentation require hosted
  or device verification. Fixture submission does not prove host execution.

Concurrent changes to inherited template defaults or configuration headers require renewed editor review; disjoint event edits may merge only with fresh generation and list ownership checks. The outbox reserves journal space for dispatch receipts.
