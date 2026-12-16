# R11F — reversible effects, CPU topology and boot-bound recovery

R11-06/RD-011: reversible process and Doze operations on explicitly approved
bounded fixtures. R11-07/RD-012 (CPU offline, GMS, Wi-Fi disruption) remains
separate and disposable-hardware-only. No physical operations are executed by
ordinary CI or the observer below. R11-08/09 require real reboot/process-death
and cleanup acceptance; passing a fake Android command does not satisfy them.

## Native recovery

* CPU: enumerate the canonical cpufreq policy directories, complete
  `related_cpus` membership (including unselected/offline siblings), and
  `possible`/`present` CPU rosters. Bind every new recovery record to the
  physical boot SHA-256 and a digest of the entire canonical topology. A
  governor record is keyed by the lowest-numbered related CPU but accesses the
  canonical `policyN/scaling_governor` file, once per shared policy. Hotplug
  records own individual CPU online values and carry the same topology binding
  and related membership (or explicit no-policy membership). Dynamic
  `affected_cpus` is intentionally excluded from the digest. Restore online
  before governor, with exact pre/post readback and retained records on
  failures. Recheck topology before and after each mutation. A changed or
  unreadable topology blocks same-boot restoration; no old value is written
  into a different policy. The interrupted safe-command recovery uses these
  same checks, not independent direct sysfs writes.
* CPU recovery values use
  `r11f1:boot_sha256:topology_sha256:policyN:member_csv:original`;
  CPUs without a cpufreq policy use `-:-` for the two membership fields.
  Prior-boot records are retired without sysfs writes or topology access;
  this is not evidence that the old value was restored. Legacy scalar
  CPU records cannot authorize a mutation, but may be released after observing
  the original value. Missing boot evidence or live conflicting legacy state
  keeps the WAL pending. A user-intended profile reapplied by existing daemon
  lifecycle rules obtains fresh boot-bound ownership, never the old preimage.
* Process: `nice:PID@START_TICKS` now stores `original:target:boot_sha256`.
  Verify the PID field in proc stat, boot digest, start ticks, priority before
  and after the command. Repeated identical targets need no write; a different
  target or observed third value is a conflict. Exited/reused/prior-boot
  process records can be retired without writing to their replacement.
  Legacy numeric preimages may be released if the process exited/replaced or
  the original priority is observed; an unproven live mutation stays pending.
  Linux PID-based renice has a residual check-to-command race; this does not
  assert atomic process-handle semantics. Explicit `proc_file` rules override
  implicit app/GMS niceness. Aliases resolving to the same PID are deduplicated;
  the greatest numeric nice value wins within a precedence tier. Conflicting
  duplicate rules for the same name are rejected before applying effects.
  A changed winning target for an owned process first completes restoration
  of its previous lease, then acquires a fresh write-ahead lease against the
  same process identity. Interruption between the two leaves the original
  value restored. Explicit rules remain continuously maintained; broad app
  and GMS rules retain their existing one-shot semantics.
* Forced Doze: store `unforce:boot_sha256` before force-idle; verify
  current boot and `get force` readback. Same-boot records are released only
  after restoration is observed. Prior-boot records are retired without
  invoking deviceidle (a new boot's external force state is not ours).
  Legacy `unforce` records are read-only: release if already unforced,
  otherwise retain them for explicit reconciliation. Missing boot evidence
  blocks mutation and retirement. The RD-011 observer requires the recorded
  boot digest to match the observed boot. Already-unforced states are not
  mutated. Android exposes a global force bit, not a durable owner token;
  concurrent external force/unforce operations remain indistinguishable.
  Do not perform this test alongside another idle controller.
* Package suspension, GMS, low-RAM and Wi-Fi use a versioned setting WAL
  `v1:original:target:boot_sha256:package_generation_or_dash`. New mutations
  require an observed preimage and verified readback; the WAL is not removed
  on an unconfirmed command outcome. Already-restored values need no second
  write; failed durable journal release retains the preimage for retry.
* Package selection and package-manager mutations are explicitly user 0.
  Bind package generation to package name, app ID, code path, version code,
  installation time and update time from the active package block. Ignore
  hidden system package copies and other users. Suspension is observed with
  its caller roster. Only a sole `root` (or `<0>root`) suspension may be
  reconciled as a matching target; an unknown, foreign or mixed roster is
  never unsuspended by XBS. Pre-suspended packages are not acquired. A
  different installed generation keeps the WAL pending, even if the current
  state happens to match. Android root callers share an identity; a separate
  root actor applying an identical state is not distinguishable.
* GMS: preserve the exact original enabled setting (`0` default or `1`
  explicitly enabled), not just a boolean. Compare user-0 effective enablement
  against the mode, disable explicitly to `2`, and restore with `default-state`
  or `enable` as appropriate. Already-disabled GMS is never acquired or
  re-enabled. The explicitly requested force-stop remains non-reversible.
* Wi-Fi: require radio status and persisted `wifi_on` to agree with a normal
  on/off state and airplane mode off. After a command, use bounded repeated
  readback, never repeated writes. This is toggle-state verification, not
  proof of network reconnection or an exclusive owner token.
* Low-RAM: verify the exact `ro.config.low_ram` property before and after
  `resetprop -n`. An already-true property is not acquired. Restoration
  verifies the property, not cached framework decisions or process memory.
* Boot policy: the volatile low-RAM property record is retired without writes
  after a verified new boot. Persistent package and Wi-Fi records are not
  silently retired or replayed: release only when the original setting is
  observed (and package generation matches); otherwise retain for explicit
  reconciliation. Legacy records cannot authorize writes. Legacy GMS boolean
  records do not establish the original exact mode and remain unresolved.
* Interrupted safe-mode command recovery uses the same setting preimage and
  readback checks as ordinary restoration. It persists each completed removal
  before proceeding, verifies previously completed states, and only issues a
  terminal receipt after the complete supported restoration is observed.
  This does not admit force-stop, arbitrary process, or ambiguous Doze
  effects to automatic command reconciliation.
* Bulk restoration rejects unknown recovery keys before any write; scoped
  restoration preserves other domains' journals.

## Read-only RD-011 evidence

After the exact R11C verified installation and R11B case-specific approval,
collect a before, active and restored observation around the explicitly
approved operator actions. Use the same verified candidate, vault and boot.
For the process family, use an owned, bounded disposable child and its exact
executable SHA-256 and PID; do not select a system or unrelated process. Do not
run CPU/GMS/Wi-Fi disruption for this ordinary acceptance case.

```
python3 -B scripts/ci/r11f_effects.py --source EXACT_PUBLISHED_HEAD \
  --vault PRIVATE_VAULT --backup-sha256 BACKUP_SHA --rehearsal-sha256 REHEARSAL_SHA \
  --ack I_AUTHORIZE_READ_ONLY_XBS_EFFECT_OBSERVATION --family owned-process \
  --pid OWNED_PID --executable-sha256 EXACT_EXECUTABLE_SHA > before.json
```

For `owned-doze`, omit PID and executable options. Repeat after the approved
effect and after cleanup, writing `active.json` and `restored.json` respectively.
The observer cannot authorize, initiate or extend an effect. Compare:

```
python3 -B scripts/ci/r11f_effects.py --compare before.json active.json restored.json
```

The comparison checks a <=120-second ordered same-candidate, same-boot
round-trip, matching process identity, the exact owned preimage/target, final
restoration, absence of the released record, and unchanged peer WAL digest.
It does not claim causal proof, physical qualification, or proof that peer
system settings themselves remained unchanged. Reports omit raw PIDs, boot IDs,
process names, executable paths and unrelated values. Device snapshots can be
unavailable during concurrent changes; refusal is not acceptance.

## Cumulative acceptance audit

| Requirement | Executed local evidence | External boundary |
|---|---|---|
| Shared CPU policy identity and ordered restore | topology, no-op write, drift and hotplug fixtures | real kernel/manager qualification |
| Boot-bound Doze and CPU | same/prior boot and legacy WAL fixtures | actual device transitions |
| Process priority overlap and ownership | explicit-over-implicit, aliases, duplicate rules, retarget, process identity and isolated Linux child tests | real Android process lifetime |
| Suspension and GMS | user-0 active-package parsing, default/explicit enablement, foreign/mixed owner and replacement refusal | Android package-manager execution |
| Wi-Fi and low-RAM | persisted/observed state, readback and airplane-mode refusal | real framework/radio behavior |
| Interrupted restoration | post-write/pre-release crash matrix, release failure, partial safe-command retry | actual abrupt device interruption |
| Cross-boot persistence | retire volatile records; retain changed persistent settings; release observed original states | physical reboot and external ownership reconciliation |

RD-012 CPU/GMS/Wi-Fi disruption remains disposable-device-only. Neither
successful local fixtures nor an observed property change constitutes full
physical acceptance. No force-stop is represented as reversible. The same
value written by another privileged actor may be indistinguishable; a foreign
or unverified state is retained rather than overwritten.
