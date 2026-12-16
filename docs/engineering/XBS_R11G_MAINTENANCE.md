# R11G — upgrade and removal safety (first increment)

R11-09/RD-013 remains physically unqualified. This increment strengthens the
existing R11B/R11C recovery-vault transaction; it is not an automatic device
installer or a new module-manager uninstall hook.

## Configuration preservation

* `xbs init` and essentials initialization share the existing native Linux /
  Android `renameat2(RENAME_NOREPLACE)` publication primitive with the control
  spool. Fully written, synced defaults are published only if the destination
  is absent. A concurrent user file wins; unsupported filesystems refuse
  rather than use an overwriting or partial-file fallback. Existing invalid
  JSON or symlink destinations are refused and left intact. As previously,
  shared-storage directory fsync is best-effort.
* Newly staged recovery manifests bind list directory, essentials and relative
  rule resolution context. Rehearsal, install admission, postboot upgrade,
  rollback verification and restoration compare the complete collected roster
  and recorded bytes/metadata. A new unrecorded managed list member blocks
  restoration; it is never deleted. Resume allows only exact plan-owned
  temporary paths, subject to the existing per-resource checks.
* Older manifests without the roster remain readable for emergency recovery,
  but cannot prove the complete preservation contract of the new transaction.
  Use a newly reviewed inventory/backup for a new transaction; do not overwrite
  a recovery vault belonging to an interrupted transaction.

## Quiescent mutation barrier

On the reviewed R11C module-install, previous-module rollback and fresh-install
removal-marker paths, hold the existing supervisor and daemon flock locks in
that order. Refuse a busy runtime, unsafe locks, dirty or malformed WAL,
unfinished safe-restore intent, uncommitted journal temporary record,
nonempty legacy control, queued/claimed work, orphaned applying/committed
phase without a terminal receipt, and unknown acknowledgement. Completed
cancellations require their exact terminal cancellation receipt. An observed
staged target after an interrupted step must pass the barrier before being
promoted. Boot, lock inodes, runtime directory, config and recovery evidence
are checked again after invocation. No recovery record is cleared by the guard.

The guard is limited to the standard physical runtime `/data/local/tmp/XtremeBS`
with canonical `xbs.ctl`; nonstandard control paths and missing existing
runtime require separate review. A fresh installation may initialize its
runtime and lock files. The existing daemon and supervisor participate in the
locks; unrelated root writers and direct Magisk/KernelSU UI actions do not.
Post-invocation interference can be detected but cannot be atomically undone.
A failed guard may leave a recorded transaction intent requiring the existing
exact retry/reconciliation procedure. Emergency disable remains available
independently of quiescence and is not a claim of completed restoration.

## Acceptance boundaries

Host tests exercise real filesystem/lock behavior and simulated manager/APK
commands. Actual manager installation, normal existing-installation uninstall,
OEM shared-storage rename support, postboot companion migration preservation,
physical settings restoration and RD-013 evidence closure are outstanding.
RD-012 high-impact CPU/GMS/Wi-Fi testing is still disposable-device-only.
No physical action, release, or hosted qualification is claimed.
