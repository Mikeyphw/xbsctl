# R11C — Physical installation and recovery (increment 2)

R11B remains in this cumulative unpublished candidate. R11C implements
read-only API36/ARM64 inventory, exact install rehearsal, journaled manager and APK
installation, postboot verification, and a separately approved rollback transaction.
No command automatically reboots the phone. No physical acceptance case has been promoted.

## Inventory

On the authorized rooted Android device, use a reviewed checkout and explicitly
selected independently trusted `apksigner` and `aapt` binaries compatible with the
local OS. The tool uses only local `getprop` and read-only `pm` commands, fixed
root-manager executable paths, and bounded file reads. It does not invoke root
manager programs, Gradle, or install dependencies. Supply the actual installed
manager package (including custom manager packages); verify the selected manager
and signing identity independently. `manager_version` is the actual APK
versionCode in decimal, not a guessed human-readable versionName. Split manager
packages are checked for consistent signer and version code. The physical XBS APK
candidate is monolithic; an unrelated split installation cannot be admitted as
that exact APK. The stock KernelSU `/data/adb/ksud` and Magisk
`/data/adb/magisk/magisk` executable layouts are supported. Other layouts require
an explicit reviewed adapter, not a search of arbitrary executable directories.

```sh
python3 -B scripts/ci/r11c_device.py --source REVIEWED_PR_HEAD \
  --ack I_AUTHORIZE_READ_ONLY_XBS_DEVICE_INVENTORY \
  --manager kernelsu --manager-package ACTUAL_MANAGER_PACKAGE \
  --config ACTUAL_CONFIG --list-dir ACTUAL_LIST_DIR \
  --essentials ACTUAL_ESSENTIALS --root APPROVED_EXISTING_CONFIG_ROOT \
  --apksigner TRUSTED_LOCAL_APKSIGNER --aapt TRUSTED_LOCAL_AAPT
```

Use `--daemon-cwd` for any relative configured list references. Redirect the JSON
output to a private file, not shared storage; use the resulting exact inventory
as the R11B `stage --inventory` input. Collect it again if the installed candidate,
manager, boot or configuration changes. No serial, IMEI, accounts or raw logs
are collected. The snapshot hashes the canonical bounded configuration records
that R11B actually backs up, not a user-supplied claim about those records.
A missing configuration file is represented as absent; no defaults are created.
Existing approved directory roots are required, and pending module removal/update
is refused rather than described as a stable installation.

## Install rehearsal

Use the same command with `--vault PRIVATE_R11B_VAULT --backup-sha256 DIGEST`,
three exact successful `--run` values, `--module-artifact`, `--api36-artifact`,
`--debug-artifact`, and `--independent-recovery-confirmed` after verifying actual
independent recovery access. This independently rechecks the three provider
workflows, original archives, native module validator and APK signatures, then
recollects inventory. The preinstall backup, current boot, exact configuration
snapshot and installed signer must agree. A signer mismatch is a refusal, never
an implicit uninstall or data reset. Review the returned rehearsal digest and
repeat with `--approve-rehearsal DIGEST` to stage exact module and APK bytes in
the private recovery vault. Repeated staging checks the previous bytes instead
of replacing them. These are recovery-vault writes only, not installation.

## Fresh configuration restoration

R11B now records an absent config and list directory without synthesizing
configuration. After a separately approved disable and real reboot, an approved
restore can remove newly created files and empty directories that were explicitly
recorded as absent. It removes children before parents and never recursively
removes unrecorded files. An unrecorded child blocks restoration before writes;
unknown logs/runtime data are not silently deleted. The original recovery
constraints (known preimages, approved plan, no symlinks, independent recovery)
remain in place.

## Installation transaction

After the v2 rehearsal has staged the verified bytes, use the reviewed source,
private vault and exact digests with `scripts/ci/r11c_install.py`. All actions
require root and explicit acknowledgement. The `plan` action is read-only with
respect to installed software. Example (replace placeholders with the actual
identities printed by the inventory, backup and rehearsal commands):

```sh
python3 -B scripts/ci/r11c_install.py plan \
  --source REVIEWED_PR_HEAD --vault PRIVATE_R11B_VAULT \
  --backup-sha256 BACKUP_DIGEST --rehearsal-sha256 REHEARSAL_DIGEST \
  --apksigner TRUSTED_LOCAL_APKSIGNER --aapt TRUSTED_LOCAL_AAPT \
  --ack I_AUTHORIZE_EXACT_XBS_INSTALL_TRANSACTION
```

Review the exact installation approval digest and repeat with action `install`
plus `--approve DIGEST`. The manager executable, manager package, initial module
slots, installed companion identity, boot and configuration preimage are checked.
The fixed adapters use `ksud module install ZIP` or `magisk --install-module ZIP`
and stream the verified APK to `pm install -r --user 0 -S SIZE -`. The previous
APK is never implicitly uninstalled to bypass a signer or version conflict.
Private candidate bytes are rechecked and the journal is persisted before each
external mutation. Both manager and package command outcomes must be confirmed
by observing their target bytes; exit status alone cannot qualify a result.

The pending-slot observer handles the active update placeholder and the removal
of installer-only files by both managers. It hashes the expected installed
payload, including runtime binaries and executable scripts. Unrecognized module
identities, unexpected startup controls and pending states without a known staged
payload fail closed. See the upstream manager implementation sources:

- https://github.com/tiann/KernelSU/blob/main/userspace/ksud/src/installer.sh
- https://github.com/topjohnwu/Magisk/blob/master/scripts/util_functions.sh

`status` reads the durable transaction. Repeating `install` with the same
approval reconciles completed mutations without reissuing them. If an interrupted
command did not yield the expected state but its exact preimage remains, the
executor prints a retry digest. After reviewing that no external operation is
still running, pass `--retry-step DIGEST` to retry that specific step. Unknown
partial mutations are not replayed. A bounded, owned same-boot partial stage can
be retried with a new observation-bound approval (see increment 3). Never delete the vault to work around refusal.
A failed installation before any mutation can be abandoned by retaining its vault
and starting a newly reviewed rehearsal; do not replace the existing journal.

After both payloads are staged, the operator chooses when to reboot. Run `verify`
with the same source/vault/digest arguments after a completed, different boot.
It verifies active module bytes, the absence of a pending update and the installed
APK bytes and signer. A disabled candidate is reported separately, not treated as
proof of daemon startup or working tuning effects.

## Rollback

Use R11B emergency disable, manually reboot, then approve and execute the R11B
configuration restore. Use `rollback-plan` to obtain the separate approval and
`rollback --approve DIGEST` to stage the previous module and companion. The
previous APK is restored using Android RollbackManager where available, or the
separately approved in-place `-r -d` fallback described below. If Android denies
the downgrade, stop rather than uninstalling the existing app or clearing its data. When the
original installation was absent, the transaction only marks the exact disabled
XtremeBS module for removal and uninstalls the newly installed companion for user
0. The fresh-app removal is explicitly disclosed in the rollback plan. This may
remove that newly installed app's user data. Android package code is shared across
users; the complete per-user roster is checked before approving these operations.

Reboot manually and run `verify-rollback` to check previous module/APK identity,
configuration state and original module activation marker. If the old payload is
restored but the marker differs, the executor reports activation restoration
pending. `activation-plan` and `activation --approve DIGEST` are a separate,
resumable marker correction; a further real reboot is required before verification.
The originally disabled module's marker is also restored in both known slots
before completing rollback staging. No arbitrary module or app can be removed.

## Verification boundaries

The transaction is implemented against standard manager layouts with real
filesystem/journal and process-boundary tests, but Android commands in the
integration tests are fixtures. Exact hosted candidate availability, actual
manager/PM behavior, Android filesystem and SELinux behavior remain unverified.
No live installation, downgrade, reboot or root mutation was run in CI. Android
app-private database compatibility and data restoration are exercised by the
data-aware rollback mechanisms below; actual device acceptance remains pending. R11D/F
must still prove daemon and effect-journal recovery. Do not promote R11 or release
acceptance from the installation receipt alone.

## Companion data and profile-aware rollback (increment 3)

The owner-only installation command is not an assertion that APK code is
owner-only. APK code is shared across profiles. The transaction inventories all
Android user IDs, package installation/known membership, monolithic APK bytes,
per-user UID and enabled state. The approval includes the complete roster;
changes stop the transaction before further writes. Fresh installs and removal
remain user 0 only, with no existing installation or retained package accepted.
An upgrade requires the owner installation and covers every already-installed
profile, all of which must be unlocked for private-data inspection. A known but
uninstalled profile with retained data is refused; a locked known uninstalled
profile cannot be proved empty. The transaction does not activate, install for,
or remove additional profiles. No user names or unrelated package data are
retained. Owner-absent/non-owner-only previous installations are not supported
by the existing owner-bound R11A/R11B inventory contract.

Before a differing APK is installed, the approved installed profiles are
force-stopped and the tool creates a bounded independent private-vault backup
of CE/DE persistent files (including Room DB/WAL, preferences, files and editor
sessions in `no_backup`). The Android owner CE alias is admitted only when it
resolves exactly to `/data/data`. Cache, code cache, native library linkage and
SQLite SHM are excluded. Other persistent entries are discovered instead of
silently ignored. The old database is opened only as a private temporary copy;
`quick_check` and `user_version` are recorded. File contents, uid/gid, mode and
xattrs contribute to the snapshot identity. No keys are exported from Android
Keystore; no app data is written into a shared storage archive or a CI artifact.
The private vault retains the original bytes independently of Android's rollback
lifetime, so a missing platform snapshot does not destroy the backup. Verify and
retain the vault securely. An incomplete/tampered backup blocks the transaction.

For upgrades the exact streamed install requests `--enable-rollback 0` (restore
app data), `--rollback-impact-level 2` (manual only), and `--skip-enable`.
A new, non-staged, single-XBS-package, data-restoring rollback ID must appear;
the package versions, policy, impact, source-bound APK hashes, and per-user state
are checked. Historical records and watchdog diagnostics are not selectable.
Android can install successfully without enabling rollback; this leaves the
transaction unqualified, not silently successful. Repeating the install observes
the existing APK and rollback record rather than reinstalling the app.

Rollback requests the exact sole eligible platform rollback via `pm rollback-app`
and requires the committed record, exact previous APK, original user membership,
UIDs and enabled states, and the original persistent-data/schema digest. A
forward-only Room migration therefore does not require a destructive Room downgrade
migration. An interrupted commit is reconciled without reissuing it. If the
platform rollback is expired/unavailable, an identical old persistent-data state
permits an in-place debug APK downgrade. Otherwise `rollback-plan` returns a new
`vault-restore-discard-trial-data` approval covering the exact observed trial
files, backup, sandbox identities, per-user enabled settings and bounded operations.
No app data is modified during planning. On approval the executor disables and
force-stops every affected profile, checks the same package UID and CE/DE root
inode, and reinstalls the old APK in place. It restores only the verified
pre-upgrade persistent files and metadata; candidate-only entries identified in the
approval (including stale SQLite SHM) are removed children-first. The transaction
never clears the entire sandbox, removes an existing package, or touches Keystore.
A durable operation cursor, verified preimages/postimages, and deterministic
private temporary entries allow interruption recovery. Once the original snapshot
and SQLite integrity/schema match, original per-user enabled settings are restored.
Do not launch the app until rollback verification finishes. Native rollback remains
preferred; an available, enabling, conflicting or unrecognized native rollback is
not silently replaced. Expiration after approval requires a fresh observation-bound
approval before switching methods. The fallback requires supported in-place debug
APK downgrade, all affected profiles unlocked, unchanged sandbox identities, and
verified same-installation app-owned files. It cannot recover destroyed Keystore
keys, cross-device data, or unrecognized sandbox relocation. Device verification of
actual OEM behavior, SELinux, and Tasker authorization is still required.
Both methods restore pre-upgrade data, not candidate-trial changes; the explicit
rollback approval must account for that loss of trial-only changes.

An owned same-boot partial module stage may now be reconciled with an explicitly
reviewed retry digest. Every staged member must be a verified subset of the exact
candidate or previous ZIP, with a target-specific identity-bearing member and
known transition controls. A complete stage missing the active handoff marker is
also not success; it can enter the same retry path. Active slot payloads must be
coherent, with no foreign members, and the configuration/APK/user/manager
preconditions must still hold. Reissuing the fixed manager command is allowed only
for a journal-owned intent with an exact observation-bound retry approval. Unknown
bytes, symlinks, unrelated directories, changed boot, removal flags, foreign
manager state, or unowned partial stages are still refused. No arbitrary module
file deletion or patching is used.

Platform references: AOSP Android 16 RollbackManager README and Rollback.java,
PackageManagerShellCommand.java (android16-release). Native rollback is
specifically exercised through controlled Android command fixtures here, not a
real phone. Database integrity checks and migration/rollback fixtures use real
SQLite files; they are not Room instrumentation or physical-device evidence.

## R11C closure increment: reboot, sandbox and Tasker continuity

The original immutable private-restore operation plan and its cursor are never
replaced after restoration starts. If a second boot or same-logical-path CE/DE
sandbox inode replacement occurs after the previous APK is observed, `rollback-plan`
now checks the completed boot, exact installed package/user roster, disabled
previous module, external config, frozen profiles, and the complete projected
cursor preimage/postimage. It returns a renewed `vault-resume` approval bound to
those observations. A matching `rollback --approve DIGEST` resumes the original
cursor, without replaying the APK downgrade or manager install. If file restoration
finished but per-user enabled-state restoration was interrupted, the original data
snapshot and exact completed cursor are rechecked before finishing those settings.
Old approval tokens, foreign files and unrecognized partial directory metadata
remain refused. The previous module stays disabled during incomplete vault
recovery; if a reboot activated the previous payload while disabled, the existing
separate activation plan restores its prior activation state.

The internal-volume package path and any reported dataDir/volume identity are
checked before backup and fallback. Same-path sandbox replacement is supported only
with unchanged package UID, expected root presence and verified projected contents.
Adopted-volume moves, missing/replaced user sandboxes with different contents,
and partially applied directory metadata whose original inode cannot be proven
are not admitted. No guessing alternate private-data roots or relabeling foreign
files. On production Android builds, a lower-version in-place APK install requires
an installed debuggable app (or debuggable platform); the exact package-manager
policy is checked before fallback and again immediately before the command.
Native data-restoring RollbackManager remains preferred. A release downgrade that
Android refuses must not be bypassed with uninstall, clear-data, signature spoofing,
or a patched APK. Keep the backup and use the native supported recovery path.
Reference: AOSP InstallPackageHelper.verifyReplacingVersionCode and
PackageManagerServiceUtils.isDowngradePermitted; AOSP Settings.dumpPackageLPr
prints codePath, package flags and per-user dataDir.

Tasker authorization uses a non-exportable AndroidKeyStore key. Restoring its
private host-pin preferences alone cannot prove cryptographic continuity. The
companion now records a domain-separated private HMAC continuity tag when the
trusted Tasker editor explicitly saves a signed configuration. Verification and
the security seal check the existing key without generating a key or exposing a
tag. A missing/replaced key is reported, and a recorded tag mismatch rejects
requests; legacy saved configurations retain signature/host validation even if no
continuity tag exists. Explicitly saving new configurations may reauthorize them;
never re-save the original acceptance fixture before testing continuity. The
required API36 instrumentation receipt must include the named real AndroidKeyStore
replacement test. It uses a separate ephemeral test alias, not the user's key.
The transaction status/rollback result identifies profiles with saved host-pin
files and keeps `tasker_authorization_continuity_verified=false`. Actual physical
acceptance must run a pre-existing signed read-only `status` action through the
real pinned Tasker host before upgrade and again after rollback, in each relevant
profile, with no editor re-save or key regeneration; record observed authorization
and command result (no signature, key, or raw private data). A passing instrumented
key-reload test is not evidence of actual cross-version/physical continuity.

### Cumulative acceptance disposition

- R11-01 / RD-001: exact read-only device inventory implemented; real-device
  observation outstanding. R11-02 / RD-002: guarded install, rollback and
  independent recovery vault implemented for supported owner-present internal
  storage installations; physical KernelSU/Magisk/package-manager behavior pending.
- R11-08 / RD-009 and R11-09 / RD-013: recovery/rollback transaction, journal,
  database and settings restoration implemented and fixture-tested; daemon effect
  recovery and physical uninstall/reboot acceptance belong to remaining R11 work.
- R11-10: exact source/artifact/observed identities remain required; no synthetic
  receipt qualifies the physical device. R11-03–07 and actual daemon/Tasker/QS/effect
  journeys remain distinct future acceptance work.
- R11C limitations: no release-downgrade bypass; no adopted-volume cross-location
  restore; non-exportable destroyed keys cannot be restored by the vault; genuine
  prior signed Tasker configurations must be exercised on the actual device.
  The new Java path requires Android compilation and hosted instrumentation; no
  physical or hosted qualification is claimed from the local fixture suite.
