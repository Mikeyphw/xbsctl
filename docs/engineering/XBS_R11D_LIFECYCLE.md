# R11D — daemon lifecycle and observation recovery (increment 1)

This cumulative R11B/R11C/R11D candidate preserves the existing R02 applying
barrier and all original roadmap cases. This increment repairs automatic event
execution and runtime reconciliation. It does not claim physical acceptance.

## Live observation and request ownership

A queued automatic transition requires a matching, single-use, process-local
permit. Immediately before the durable applying phase, the daemon reads fresh
battery/screen observations and checks the debounced planner, current resource
leases, mode, automation opt-in, and request watchdog. A changed or unknown
observation, reload, pause, restart, or expired permit cannot authorize a stale
start or stop. The private queue records a definite `failed` acknowledgement
with a fixed superseded reason; only this exact reason (or the existing proven
pre-apply interruption), together with a matching claimed phase and no applying
phase, can retire that pending intention without blocking the planner. An
ordinary failure or unknown outcome remains a reconciliation barrier.

After restoring the existing WAL, restart discards automatic ownership and
observation cache, retaining manual profile intentions and pending receipt
identities. Fresh observations must establish a new stable epoch. Pause/resume
and reload similarly restore owned effects before forgetting sensor intentions.
An old automatic request cannot execute after the process restarts, including a
crash between queue publication and WAL persistence. Graceful shutdown clears
sensor ownership together with the restored active set. A failed final state
commit after a queued action has entered applying now retains the claim and
publishes UNKNOWN; failure to publish the acknowledgement also stops the daemon.

Private runtime WAL and boot receipt reads use a bounded no-follow descriptor,
regular file/type/owner/link/mode checks and nonblocking open. Existing schemas
and ordinary shared-storage status publication are unchanged. Turning off boot
automation cannot silently hide a previously recorded uncertain same-boot intent,
even when the main WAL is absent. A new optional boot ownership field distinguishes
manual boot-profile activation from once-per-boot automatic activation. The latter
is consumed after successful restoration and cannot be replayed by pause/resume or
reload; legacy unattributed receipts remain conservatively guarded.

## Tests and external acceptance

`go test ./internal/daemon -run TestR11D -count=1` exercises real spool/WAL
filesystem transitions with simulated Android sensors and effects. The full Go
suite and race lane already include the new tests. Read-only actual boot,
charging and screen observations, and root-manager daemon lifecycle on the
physical candidate remain to be exercised. RD-003/004/005/009 and R11 phase
acceptance are not promoted by these tests. This increment does not implement
an automatic restart supervisor or clear unresolved privileged command outcomes.

## Bounded late-start supervision (increment 2)

`module/service.sh` waits at most 100 three-second readiness intervals for
Android boot and shared storage, refuses disable/remove/update markers, runs
existing non-destructive init/validation, and starts `XtremeBSd --supervise`.
Both Magisk and KernelSU use the same late-start service entry point. The
native supervisor holds its own exclusive runtime lock in addition to the
existing daemon singleton, launches only its own executable with fixed argv,
and records an fsynced private per-boot launch receipt before spawning. It
allows at most five launches (initial + four retries, backoff 1/2/4/8 s).
Normal exit, configuration refusal (3), recovery refusal (6), and deliberate
termination are not retried. Crash exits are retried only after the previous
child exits and its dedicated process group is gone. A surviving privileged
subprocess blocks restart. A killed/recreated supervisor cannot reset an
in-flight launch receipt or an exhausted/terminal budget during the same boot.
It forwards shutdown to the exact child, waits up to 30 seconds for cleanup,
and does not restart if forced termination becomes necessary. It observes
module disable/remove/update while running. A same-boot terminal receipt is
not an authorization for a new service start; use separately approved manual
daemon recovery or a new physical boot. No automatic root-manager commands,
reboot, or process-name-wide signals are issued. Existing direct daemon CLI
remains available. No claim is made that a killed process restored effects.

## Interrupted privileged command reconciliation

The command spool now writes a root/private `.committed` witness only after
successful execution and fsynced final runtime state, before publishing its
terminal receipt. The startup barrier can reconstruct a missing applied
acknowledgement from the matching exact request and both durable phases,
including a lost `.work` file, without running the command. A read-only
inspection distinguishes recoverable receipts from unknown outcomes. An
already-published UNKNOWN is never overwritten; a missing, conflicting or
unsafe witness never authorizes replay. Random exclusive receipt staging names
prevent abandoned temporary files from blocking a proven reconciliation.

A narrower mid-command recovery path resumes an explicitly requested `safe`
restoration, before publishing UNKNOWN, only with a matching same-boot durable
intent, exact config SHA, exact request/phase/claim, active resource leases,
and original kernel values. It supports observed CPU governor and CPU-online
preimages; it never offlines an originally online CPU during recovery, nor
introduces a new offline action. It verifies all remaining and already-released
values before writing, requires readback of each original, and fsyncs each
released WAL entry before moving to the next. The completed mode is `safe`,
not an automatic profile restart. The ordinary R02 refusal is preserved for
other applying requests, missing claims, changed boot/config, foreign resource
values, unverified package/Doze ownership and any already-issued UNKNOWN.
A historical completed force-stop profile is never reapplied on daemon
restart: restore its reversible journal and enter safe mode for explicit
operator action. Force-stop effects cannot be reversed by a WAL.

## Automated physical lifecycle evidence

After an R11C verified installation, use the exact reviewed candidate checkout
and its private recovery vault. On the physical API36 ARM64 device, explicitly
approve read-only observation and run (from a root environment with Python):

```
python3 -B scripts/ci/r11d_lifecycle.py \
  --source EXACT_PUBLISHED_PR_HEAD --vault PRIVATE_VAULT \
  --backup-sha256 BACKUP_SHA --rehearsal-sha256 REHEARSAL_SHA \
  --ack I_AUTHORIZE_READ_ONLY_XBS_LIFECYCLE_OBSERVATION \
  --samples 30 --interval 3 > lifecycle.json
```

The runtime default is `/data/local/tmp/XtremeBS`; provide `--runtime` for a
reviewed custom runtime directory. The collector validates the R11C journal,
rehearsal and candidate bytes, complete installed module payload, manager binary,
boot identity, root-owned supervisor receipt and live parent/child executable
hashes/start times. It reads only bounded battery/screen observations and the
private daemon WAL/boot receipt. Raw PIDs, boot IDs, config values, custom
profile names, user data and dumpsys output are not emitted. The output records
built-in active/automatic ownership, journal digest/count, supervisor state,
launch attempts, boot receipt state, hashed process identities and observations.
Samples with ambiguous or changing state are explicitly unavailable, not PASS.
All capture is read-only except the operator's chosen output redirection; no
commands install, signal, tune, reboot or alter device state. Compare captures
in chronological order, including before/after an operator-controlled reboot:

```
python3 -B scripts/ci/r11d_lifecycle.py --compare before.json --compare after.json
```

Report hashes are integrity checks, not signatures or causal proof. Transitions
are observations only, not automatic promotion of RD-003/004/005/009. Capture
cannot span a reboot as a single process; separate captures record the change.
The native Linux subprocess test actually crashes/restarts the isolated dry-run
daemon. Sensor and manager fixtures are not Android physical acceptance.
