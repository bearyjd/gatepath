#!/usr/bin/env bash
#
# smoke-sysext.sh — really merge a built sysext into this machine's /usr, start
# the helper through D-Bus activation, compare what it exposes with
# docs/netns_helper_dbus_contract.json, then remove it again.
#
# DESTRUCTIVE: for a throwaway CI runner only. It changes /usr, /etc and /var
# and deletes /var/lib/gatepath afterwards.
#
# The install and removal commands are the ones in DESKTOP_NETNS_DEPLOYMENT.md
# section 6, verbatim; desktop/tests/test_sysext_smoke.py keeps them in step.
#
# Usage (as root): smoke-sysext.sh <image.raw>
# Requires: systemd (sysext, busctl), unsquashfs, python3.
set -euo pipefail

# Refuse (non-zero, never "skip") anywhere but a CI runner.
[ "${GITHUB_ACTIONS:-}" = "true" ] || { echo "error: refusing to run outside GitHub Actions" >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || { echo "error: must run as root" >&2; exit 2; }

IMAGE="$(realpath "${1:?usage: smoke-sysext.sh <image.raw>}")"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONTRACT="$SCRIPT_DIR/../../../docs/netns_helper_dbus_contract.json"
UNIT=gatepath-netns-helper.service
BINARY=/usr/libexec/gatepath-netns-helper
INSTALLED=/var/lib/extensions/gatepath-netns-helper.raw
LOGROTATE=/etc/logrotate.d/gatepath-netns-helper
STATE_DIR=/var/lib/gatepath

contract() { python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$CONTRACT" "$1"; }
BUS_NAME="$(contract bus_name)"
OBJECT_PATH="$(contract object_path)"

stage=precheck
fail() { echo "error: $*" >&2; exit 1; }
name_has_owner() {
  busctl --system call org.freedesktop.DBus /org/freedesktop/DBus \
    org.freedesktop.DBus NameHasOwner s "$BUS_NAME"
}

# Never clobber an existing install: everything checked here is removed on exit.
for path in "$INSTALLED" "$BINARY" "$LOGROTATE" "$STATE_DIR"; do
  [ ! -e "$path" ] || fail "$path already exists; not a clean machine"
done

work="$(mktemp -d)"
on_exit() {
  rc=$?
  set +e
  if [ "$rc" -ne 0 ]; then
    echo "SMOKE FAILED at stage: $stage (rc=$rc)" >&2
    echo "--- systemctl status" >&2
    systemctl status "$UNIT" --no-pager --full >&2
    echo "--- journal: $UNIT" >&2
    journalctl -u "$UNIT" --no-pager -n 100 >&2
    echo "--- journal: dbus.service" >&2
    journalctl -u dbus.service --no-pager -n 40 >&2
    echo "--- systemd-sysext status" >&2
    systemd-sysext status --no-pager >&2
  fi
  systemctl stop "$UNIT" 2>/dev/null
  systemctl reset-failed "$UNIT" 2>/dev/null
  rm -f "$INSTALLED"
  systemd-sysext refresh
  systemctl daemon-reload
  systemctl reload dbus
  rm -f "$LOGROTATE"
  rm -rf "$STATE_DIR" "$work"
  exit "$rc"
}
trap on_exit EXIT

cp "$IMAGE" "$work/gatepath-netns-helper.raw"
cd "$work"

stage=merge
install -Dm0644 gatepath-netns-helper.raw /var/lib/extensions/gatepath-netns-helper.raw
systemd-sysext merge
systemctl daemon-reload
systemd-tmpfiles --create
systemctl reload dbus

# `merge` exits 0 when it skips an incompatible image, so look at the files.
stage=verify-merged
unsquashfs -q -n -d "$work/image" gatepath-netns-helper.raw >/dev/null
mapfile -t files < <(cd "$work/image" && find usr -type f -printf '/%p\n' | sort)
[ "${#files[@]}" -gt 0 ] || fail "image contains no files under /usr"
for f in "${files[@]}"; do
  cmp -s "$work/image$f" "$f" || fail "$f is missing or differs after merge"
  echo "  merged  $f"
done
[ "$(stat -c '%a %U:%G' "$STATE_DIR")" = "750 root:root" ] || fail "$STATE_DIR not created 0750 root:root"
cmp -s "$work/image/usr/share/factory$LOGROTATE" "$LOGROTATE" || fail "$LOGROTATE not installed by tmpfiles"

# The helper must be down first, or the call below would not prove activation.
stage=activate
if systemctl is-active --quiet "$UNIT"; then fail "$UNIT is already active"; fi
[ "$(name_has_owner)" = "b false" ] || fail "$BUS_NAME already has an owner"
busctl --system --json=short call "$BUS_NAME" "$OBJECT_PATH" \
  org.freedesktop.DBus.Introspectable Introspect > "$work/introspect.json"

stage=verify-running
systemctl is-active --quiet "$UNIT" || fail "$UNIT is not active after activation"
owner="$(busctl --system call org.freedesktop.DBus /org/freedesktop/DBus \
  org.freedesktop.DBus GetConnectionUnixProcessID s "$BUS_NAME")"
main_pid="$(systemctl show --property=MainPID --value "$UNIT")"
[ "$owner" = "u $main_pid" ] || fail "$BUS_NAME owner ($owner) is not $UNIT MainPID ($main_pid)"
[ "$(readlink "/proc/$main_pid/exe")" = "$BINARY" ] || fail "PID $main_pid is not running $BINARY"
echo "  active  $UNIT pid=$main_pid owns $BUS_NAME"

stage=contract
python3 -I "$SCRIPT_DIR/check-introspection.py" "$CONTRACT" < "$work/introspect.json"

stage=remove
systemctl stop gatepath-netns-helper.service
rm /var/lib/extensions/gatepath-netns-helper.raw
systemd-sysext refresh
systemctl daemon-reload
systemctl reload dbus

stage=verify-removed
for f in "${files[@]}"; do
  [ ! -e "$f" ] || fail "$f still present after removal"
  echo "  gone    $f"
done
if systemctl cat "$UNIT" >/dev/null 2>&1; then fail "$UNIT still known to systemd"; fi
[ "$(name_has_owner)" = "b false" ] || fail "$BUS_NAME still has an owner"

echo "sysext smoke test OK"
