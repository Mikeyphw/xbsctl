# R11B — recovery-first personal-device eligibility

This is a cumulative reconstruction from PR #43, not a byte-identical recovery of
an earlier unpublished overlay. No original acceptance case is promoted. The
existing disposable-device policy remains available; personal-device operation
requires an explicit R11B recovery vault and case-specific approval. RD-012 and
unattended tuning effects remain excluded.

## Stage recovery before installing or changing anything

Collect the exact R11A inventory first (API36 ARM64, manager and installation
identity, actual boot ID hash, read-only consent). Use absolute, non-symlinked
paths. Set `--root` for each explicitly approved configuration tree. The current
Go configuration uses `.config/xbs/XtremeBS.json`, `.config/xbs/lists`, and
`essentials.allowlist`, but the actual resolved paths and event references take
precedence. Relative event paths are resolved only with explicit `--daemon-cwd` set to the actual daemon working directory; the recovery process cwd is never used. Stage, disable, plan and restore require root.

```
python3 -B scripts/ci/r11b_recovery.py stage --vault PRIVATE_NEW_DIR \
  --config ACTUAL_CONFIG --list-dir ACTUAL_LIST_DIR --essentials ACTUAL_ESSENTIALS \
  --root APPROVED_CONFIG_ROOT --inventory inventory.json
```

If an older module or companion is installed, supply its exact previous module
ZIP and/or APK with `--previous-module` / `--previous-apk`. The ZIP requires `--previous-module-sha256` from the independently verified prior artifact and passes the existing R04 native module validator. It is also checked
against the inventory's module properties, runtime manifest and three binaries;
APK bytes, package and independently verified signing certificate must match.
Keep the vault and independently verified previous artifacts accessible off the
phone as well. The backup digest is the explicit operator identity. A vault is
private (0700) and its files are private (0600). Do not store it in a shared or
symlinked directory. Never include logs, bridge credentials, runtime journals,
or unrelated data in approved configuration roots. Quiesce config writers while
staging and restoring. The tool does not install anything or claim device trust.

## Recovery / restoration

After separate approval, use `disable --confirm-disable-xbs` with the vault and
backup digest. Only the fixed XtremeBS active/staged slots are touched. No
automatic reboot. The standalone recovery shell fallback uses the same vault
and digest and needs a root recovery shell with flock and standard utilities.
It refuses unsafe paths and unexpected module IDs; use only offline, without
other writers. It must not be run from normal CI. If recovery access cannot
read the vault, use independent manual recovery; do not fabricate a receipt.

After a real reboot, `plan` checks the disabled module identity and boot nonce,
then computes the exact restore preimages. Review the private `restore-plan.json`
and approve its digest explicitly with `restore --approve-plan`. Restoration
checks the original backup and previous assets again, rejects drift, preserves
mode/UID/GID and applicable xattrs (including SELinux), and atomically replaces
individual files using a directory descriptor and fsync. A persisted active plan
permits resuming the same approved preimages/postimages after interruption on the same post-disable boot. Existing directory metadata changes have a durable inode-bound intent; new directories and files are prepared in approved temporary names and atomically renamed. A further reboot during restoration refuses stale approval and requires a newly reviewed boot-bound resume digest. The original active plan remains immutable.
Unknown files are never silently deleted. Directory roots must already exist.
Failure is not a restored state, and does not imply permission to re-enable XBS.

## Eligibility

Use the existing R11A live GitHub and exact-archive verification command on the
R11B reviewed source and successful three-workflow run set. Add
`--personal-recovery PRIVATE_VAULT --backup-sha256 DIGEST --plan-case RD-002`
and `--independent-recovery-confirmed` only after actually verifying independent recovery access. Repeat after reviewing the returned case-specific approval digest with
`--approve-case`. RD-011 additionally requires an explicit supported `--effect-family` (`owned-process`, `owned-doze`, or `read-only`); the digest binds that choice. Personal inventory is explicitly distinguished from disposable
inventory. Plans are not execution authorization: installation/upgrade, physical
observations, rollback and actual Android metadata behavior still require R11C
and real device acceptance. No unattended destructive effect is enabled.
