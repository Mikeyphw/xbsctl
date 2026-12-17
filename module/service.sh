#!/system/bin/sh
MODDIR=${0%/*}
# Both Magisk and KernelSU execute service.sh in late_start service mode.
# A disabled, removed or updating module must not start another daemon.
module_enabled() {
  for marker in disable remove update; do
    [ ! -e "$MODDIR/$marker" ] && [ ! -L "$MODDIR/$marker" ] || return 1
  done
}
remaining=100
until [ "$(getprop sys.boot_completed)" = "1" ] && [ -d "/sdcard/Android" ]; do
  module_enabled || exit 0
  [ "$remaining" -gt 0 ] || exit 1
  remaining=$((remaining - 1))
  sleep 3
done
module_enabled || exit 0
# xbs init only creates defaults when config is absent; it must never remove
# pre-existing user profiles/lists. Reject invalid config before any daemon.
if ! XBS_MODULE_DIR="$MODDIR" "$MODDIR/system/bin/xbs" init; then
  echo 'XBS R04: first-boot initialization failed' >&2
  exit 1
fi
if ! XBS_MODULE_DIR="$MODDIR" "$MODDIR/system/bin/xbs" validate; then
  echo 'XBS R04: configuration validation refused daemon startup' >&2
  exit 1
fi
module_enabled || exit 0
XBS_MODULE_DIR="$MODDIR" "$MODDIR/system/bin/XtremeBSd" --supervise &
