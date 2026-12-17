#!/system/bin/sh
# Recovery fallback: no Python, installer, reboot, kill, or tuning effects.
# Run only in an offline recovery environment, with no concurrent manager or
# R11B processes. The vault must be accessible and private in this environment.
set -eu
umask 077
[ "$#" -eq 3 ] || { echo 'usage: sh r11b_emergency_disable.sh PRIVATE_VAULT BACKUP_SHA256 --confirm-disable-xbs' >&2; exit 2; }
[ "$3" = '--confirm-disable-xbs' ] && [ "$(id -u)" = 0 ] || exit 2
vault=$1
expected=$2
root=/data/adb
# A fixture-only root may be supplied by the test harness, never under /data.
if [ "${XBS_RECOVERY_FIXTURE_ROOT:-}" != '' ]; then
    case "$XBS_RECOVERY_FIXTURE_ROOT" in /tmp/*) root=$XBS_RECOVERY_FIXTURE_ROOT;; *) exit 2;; esac
fi
hex() { [ "${#1}" -eq 64 ] && case "$1" in *[!0-9a-f]*) return 1;; *) return 0;; esac; }
sha() { value=$(sha256sum "$1") || exit 2; printf '%s' "${value%% *}"; }
# Refuse aliases and symlink ancestors. Recovery may not expose emulated storage.
real_dir() { [ -d "$1" ] && [ "$(cd -P -- "$1" && pwd -P)" = "$1" ]; }
regular() { [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c '%h' "$1")" = 1 ]; }
hex "$expected" && real_dir "$vault" && [ "$(stat -c '%u:%a' "$vault")" = '0:700' ] || exit 2
regular "$vault/manifest.json" && [ "$(sha "$vault/manifest.json")" = "$expected" ] || exit 2
# Python uses flock on the same private regular file. No lock bypass.
command -v flock >/dev/null 2>&1 || { echo 'Recovery flock unavailable; use reviewed manual disable and reboot; no receipt issued.' >&2; exit 2; }
regular "$vault/lock" || exit 2
exec 9<>"$vault/lock"
flock -n 9 || exit 2
boot=$(cat /proc/sys/kernel/random/boot_id)
[ "${#boot}" -eq 36 ] || exit 2
case "$boot" in *[!0-9a-f-]*) exit 2;; esac
boot=$(printf '%s' "$boot" | sha256sum); boot=${boot%% *}; hex "$boot" || exit 2
rows=''; sep=''
for slot in modules modules_update; do
    dir=$root/$slot/XtremeBS
    [ ! -L "$root/$slot" ] && [ ! -L "$dir" ] || exit 2
    [ -e "$dir" ] || continue
    real_dir "$dir" && regular "$dir/module.prop" || exit 2
    [ "$(grep '^id=' "$dir/module.prop")" = 'id=XtremeBS' ] || exit 2
    [ "$(grep -c '^version=' "$dir/module.prop")" = 1 ] && grep -Eq '^version=[A-Za-z0-9._+\-]{1,80}$' "$dir/module.prop" || exit 2
    [ "$(grep -c '^versionCode=' "$dir/module.prop")" = 1 ] && grep -Eq '^versionCode=[1-9][0-9]{0,8}$' "$dir/module.prop" || exit 2
    if [ -e "$dir/disable" ] || [ -L "$dir/disable" ]; then regular "$dir/disable" || exit 2; fi
    prop=$(sha "$dir/module.prop"); hex "$prop" || exit 2
    rows="$rows$sep\"$slot\":{\"module_prop\":\"$prop\",\"disabled\":true}"
    sep=','
done
[ -n "$rows" ] || exit 2
# The same receipt can be resumed on the same boot; another event is refused.
receipt=$(printf '{"backup":"%s","boot":"%s","slots":{%s}}' "$expected" "$boot" "$rows")
write_or_verify() {
    if [ -e "$1" ] || [ -L "$1" ]; then
        regular "$1" && [ "$(cat "$1")" = "$receipt" ] || exit 2
    else
        tmp=$(mktemp "$vault/.disable-receipt.XXXXXXXX") || exit 2
        printf '%s' "$receipt" > "$tmp"
        sync
        mv "$tmp" "$1"
    fi
}
write_or_verify "$vault/disable.json"
sync
for slot in modules modules_update; do
    dir=$root/$slot/XtremeBS
    [ -e "$dir" ] || continue
    real_dir "$dir" && regular "$dir/module.prop" || exit 2
    prop=$(sha "$dir/module.prop")
    case "$rows" in *\"$slot\":\{\"module_prop\":\"$prop\"*) ;; *) exit 2;; esac
    if [ ! -e "$dir/disable" ]; then (set -C; : > "$dir/disable"); fi
    regular "$dir/disable" || exit 2
done
sync
write_or_verify "$vault/disabled.json"
sync
printf '%s\n' 'XBS disable markers verified; reboot manually before requesting restoration.'
