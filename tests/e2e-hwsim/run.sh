#!/usr/bin/env bash
# tests/e2e-hwsim/run.sh
#
# mac80211_hwsim end-to-end harness (ROADMAP P0.2). Drives the REAL privileged
# gatepath-netns-helper through the full desktop isolation path on two virtual
# radios, with NO real captive Wi-Fi, and proves the no-leak invariant:
#
#   AP radio  (gpap0, host netns) → open AP + dnsmasq + mock captive portal
#   client    (wlangp0)            → NetworkManager connects it; helper moves its
#                                  PHY into the `gatepath` netns, re-associates
#                                  in-netns, runs DHCP, spawns the runner
#   sentinel  (gpsen0, host)     → trusted-net stand-in the netns MUST NOT reach
#
# Run AFTER building the helper:
#   bash tests/e2e-hwsim/build-helper.sh      # as your normal user
#   sudo bash tests/e2e-hwsim/run.sh          # this script, as root
#
# This is the privileged half of the harness; it cannot run in the Claude
# sandbox (no netns/module privilege). It is NOT `set -e`: every failure is
# handled explicitly and an unconditional EXIT trap tears everything down.
#
# Flags:
#   --dhcp static|real   DHCP client behaviour inside the netns (default: static)
#   --mac-policy P       NetworkManager 802-11-wireless.cloned-mac-address for the
#                        client profile: default (leave unset, the default),
#                        preserve, stable, permanent or random. Asserts the
#                        client MAC the AP sees is equal before the PHY move,
#                        inside the netns and after handoff (random must change
#                        and raise the app's warning). Matrix: run once per value.
#   --webview            install the marker so the runner execs the real WebKit
#                        WebView (needs a graphical session; default: headless)
#   --keep               skip teardown on exit (leave radios/netns up to inspect)
#   --teardown-only      run only the cleanup for a previous (possibly crashed) run
#   --help

set -u
# shellcheck source=lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

# ── Flags ────────────────────────────────────────────────────────────────
DHCP_MODE="static"
WEBVIEW=0
MAC_POLICY="default"
KEEP=0
TEARDOWN_ONLY=0

usage() { sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; exit 0; }

while [ $# -gt 0 ]; do
  case "$1" in
    # `shift 2 || true` here spun forever when --dhcp was the last argument:
    # shift fails with only one positional left, || true swallows it, $# never
    # decreases, and $1 stays --dhcp on every iteration. The value check below
    # the loop is unreachable because the loop does not end. Easy to hit — a
    # wrapped `--dhcp static` in a terminal loses the value — and it presents
    # as a harness that is slowly working rather than one that is stuck.
    --dhcp)
      # A following flag is a missing value, not a value. Without this,
      # `--dhcp --webview` consumes --webview and then complains that
      # "--dhcp must be 'static' or 'real', got '--webview'" — pointing at
      # the one flag the user typed correctly.
      case "${2-}" in
        ""|-*) die "--dhcp needs a value ('static' or 'real'); use --dhcp=static to avoid line-wrap eating it" ;;
      esac
      DHCP_MODE="$2"; shift 2 ;;
    --dhcp=*) DHCP_MODE="${1#*=}"; shift ;;
    --mac-policy)
      case "${2-}" in
        ""|-*) die "--mac-policy needs a value (default|preserve|stable|permanent|random); use --mac-policy=stable to avoid line-wrap eating it" ;;
      esac
      MAC_POLICY="$2"; shift 2 ;;
    --mac-policy=*) MAC_POLICY="${1#*=}"; shift ;;
    --webview) WEBVIEW=1; shift ;;
    --keep) KEEP=1; shift ;;
    --teardown-only) TEARDOWN_ONLY=1; shift ;;
    -h|--help) usage ;;
    *) die "unknown flag: $1 (try --help)" ;;
  esac
done
case "$DHCP_MODE" in
  static|real) ;;
  *) die "--dhcp must be 'static' or 'real', got '$DHCP_MODE'" ;;
esac

case "$MAC_POLICY" in
  default|preserve|stable|permanent|random) ;;
  *) die "--mac-policy must be default|preserve|stable|permanent|random, got '$MAC_POLICY'" ;;
esac

# This whole script runs as root, and several steps invoke python3 with the
# repo checkout as cwd (mockportal, drive.py). Without this, CPython writes
# __pycache__/*.pyc owned by root INTO THE CHECKOUT. On a self-hosted runner
# that workspace is reused, so the next actions/checkout cannot delete them and
# the job dies before it starts:
#
#   EACCES: permission denied, unlink '.../mockportal/__pycache__/*.pyc'
#
# That is not hypothetical — root-owned .pyc from the 2026-06-30 run blocked
# every subsequent dispatch of this workflow. Bytecode caching buys nothing for
# a one-shot harness, so turn it off rather than clean up after it.
export PYTHONDONTWRITEBYTECODE=1

# ── Run state (consumed by cleanup) ──────────────────────────────────────
WORKDIR=""
LOADED_HWSIM=0          # did WE modprobe it? only then do we unload
AP_WPA_PID=""
DNSMASQ_PID=""
MOCKPORTAL_PID=""
MAC_POLL_PID=""
SENTINEL_PID=""
HELPER_PID=""
NM_CONN_DROPIN="/etc/NetworkManager/conf.d/99-gatepath-hwsim-connectivity.conf"
DBUS_CONF_DST="/etc/dbus-1/system.d/${DBUS_NAME}.conf"
POLKIT_RULE_DST="/etc/polkit-1/rules.d/49-gatepath-hwsim.rules"
INSTALLED_DBUS_CONF=0
INSTALLED_POLKIT=0
INSTALLED_NM_DROPIN=0
AP_NETNS_CREATED=0
POLKIT_ACTIONS_DIR="/usr/share/polkit-1/actions"
POLKIT_OVERLAY_MOUNTED=0
POLKIT_POLICY_COPIED=0
USR_REMOUNTED_RW=0       # set while /usr is transiently rw (polkit-copy fallback)
NM_CONN_PROFILE="$SSID"

# Run the AP-side commands inside the AP netns.
apx() { ip netns exec "$AP_NETNS" "$@"; }

# ── Cleanup (unconditional EXIT trap) ────────────────────────────────────
cleanup() {
  local rc=$?
  # Non-root can never have started setup (run.sh dies at the root check), and
  # every teardown step below touches the host (systemctl restart polkit, mount,
  # rm). Run unprivileged, that raised a polkit prompt on the real desktop.
  [ "$(id -u)" -eq 0 ] || exit "$rc"
  if [ "$KEEP" -eq 1 ] && [ "$TEARDOWN_ONLY" -eq 0 ]; then
    warn "--keep set: leaving radios, netns, and services up. Re-run with"
    warn "  sudo bash tests/e2e-hwsim/run.sh --teardown-only"
    warn "to clean up later."
    return
  fi
  hdr "teardown"

  # Best-effort helper teardown first so the kernel pops the PHY back, then
  # stop the helper itself.
  if busctl_name_has_owner; then
    log "TeardownCaptive() via D-Bus"
    busctl call "$DBUS_NAME" "$DBUS_OBJ" "$DBUS_IFACE" TeardownCaptive >/dev/null 2>&1 || true
  fi
  kill_pid "$HELPER_PID" "helper"
  pkill -f "$HELPER_BIN" 2>/dev/null || true

  # Stop AP-side services.
  kill_pid "$MAC_POLL_PID" "AP station poller"
  kill_pid "$MOCKPORTAL_PID" "mockportal"
  kill_pid "$DNSMASQ_PID" "dnsmasq"
  kill_pid "$SENTINEL_PID" "sentinel"
  kill_pid "$AP_WPA_PID" "ap wpa_supplicant"
  pkill -f "mockportal.server" 2>/dev/null || true
  pkill -f "http.server.*$SENTINEL_ADDR" 2>/dev/null || true
  pkill -f "dnsmasq.*$AP_IFACE" 2>/dev/null || true
  pkill -f "wpa_supplicant.*$AP_IFACE" 2>/dev/null || true

  # NetworkManager bits.
  nmcli connection delete "$NM_CONN_PROFILE" >/dev/null 2>&1 || true
  if [ "$INSTALLED_NM_DROPIN" -eq 1 ] || [ -f "$NM_CONN_DROPIN" ]; then
    rm -f "$NM_CONN_DROPIN" 2>/dev/null || true
    nm_reload
    log "removed NM connectivity drop-in"
  fi

  # netns: delete both the helper's gatepath netns and the AP netns (each
  # reclaims its hwsim PHY back to the host before we unload the module).
  if ip netns list 2>/dev/null | grep -q "^${NETNS}\b"; then
    ip netns del "$NETNS" 2>/dev/null || true
  fi
  if [ "$AP_NETNS_CREATED" -eq 1 ] || ip netns list 2>/dev/null | grep -q "^${AP_NETNS}\b"; then
    ip netns del "$AP_NETNS" 2>/dev/null || true
  fi

  # Sentinel dummy link.
  ip link del "$SENTINEL_IFACE" 2>/dev/null || true

  # Unload hwsim only if we loaded it (reclaims gpap0/wlangp0 radios).
  if [ "$LOADED_HWSIM" -eq 1 ] || [ "$TEARDOWN_ONLY" -eq 1 ]; then
    modprobe -r mac80211_hwsim 2>/dev/null \
      || warn "could not unload mac80211_hwsim (in use); clears on reboot or: rmmod -f mac80211_hwsim"
  fi

  # D-Bus + polkit system files.
  # Unmount the polkit action overlay first (restores the read-only actions dir).
  if [ "$POLKIT_OVERLAY_MOUNTED" -eq 1 ] || mountpoint -q "$POLKIT_ACTIONS_DIR" 2>/dev/null; then
    umount "$POLKIT_ACTIONS_DIR" 2>/dev/null || true
    rm -rf "$RUNNER_INSTALL_DIR/polkit-upper" "$RUNNER_INSTALL_DIR/polkit-work" 2>/dev/null || true
  fi
  # Or, if we used the /usr-remount fallback, remove the copied action file.
  if [ "$POLKIT_POLICY_COPIED" -eq 1 ]; then
    mount -o remount,rw /usr 2>/dev/null \
      && rm -f "$POLKIT_ACTIONS_DIR/${DBUS_NAME}.policy" 2>/dev/null
    mount -o remount,ro /usr 2>/dev/null || true
    USR_REMOUNTED_RW=0
  fi
  # Safety net: if we were killed while /usr was transiently rw (before the
  # in-line re-seal during setup ran), force it back to read-only now.
  if [ "$USR_REMOUNTED_RW" -eq 1 ]; then
    mount -o remount,ro /usr 2>/dev/null || true
    USR_REMOUNTED_RW=0
  fi
  if [ "$INSTALLED_POLKIT" -eq 1 ] || [ -f "$POLKIT_RULE_DST" ]; then
    rm -f "$POLKIT_RULE_DST" 2>/dev/null || true
  fi
  # Restart polkit so it drops our overlaid action + rule from its cache.
  systemctl restart polkit >/dev/null 2>&1 || true
  if [ "$INSTALLED_DBUS_CONF" -eq 1 ] || [ -f "$DBUS_CONF_DST" ]; then
    rm -f "$DBUS_CONF_DST" 2>/dev/null || true
    busctl call org.freedesktop.DBus / org.freedesktop.DBus ReloadConfig >/dev/null 2>&1 || true
  fi

  # Runner + marker (leave /var/lib/gatepath audit log in place for inspection).
  rm -f "$WEBVIEW_MARKER" 2>/dev/null || true

  # Always keep the last helper.log at a stable path — it survives the
  # pass-cleanup below, so the helper's shutdown sequence is always inspectable
  # (the helper has exited via the SIGTERM above by now). The teardown work
  # between kill_pid and here gives it time to flush.
  [ -n "$WORKDIR" ] && [ -f "$WORKDIR/helper.log" ] \
    && cp -f "$WORKDIR/helper.log" /tmp/gatepath-hwsim-helper.last.log 2>/dev/null || true

  # Preserve the workdir (all the logs) when the run FAILED so it can be
  # diagnosed; only clean it up on a clean pass.
  if [ -n "$WORKDIR" ]; then
    if [ "$rc" -eq 0 ]; then
      rm -rf "$WORKDIR" 2>/dev/null || true
    else
      warn "run did not pass — logs preserved at: $WORKDIR"
      warn "  (helper.log, wpa-ap.log, dnsmasq.log, nmcli-connect.log, mockportal.log)"
    fi
  fi
  log "teardown complete"
  exit "$rc"
}
# Trap signals too, not just EXIT: bash runs the EXIT trap for an untrapped
# SIGTERM/SIGINT only if those signals are ALSO trapped. Without this, a
# logout / `systemctl` session-kill / Ctrl-C mid-run would skip cleanup and
# leave the polkit YES rule, a transiently-rw /usr, and the NM connectivity
# override behind on a real machine.
trap cleanup EXIT INT TERM

# ── small helpers ────────────────────────────────────────────────────────
kill_pid() {
  local pid="$1" label="$2"
  [ -n "$pid" ] || return 0
  if kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    log "stopped $label (pid $pid)"
  fi
}

busctl_name_has_owner() {
  local out
  out="$(busctl call org.freedesktop.DBus /org/freedesktop/DBus \
         org.freedesktop.DBus NameHasOwner s "$DBUS_NAME" 2>/dev/null)" || return 1
  [ "$out" = "b true" ]
}

# PID currently owning the helper bus name (empty if none).
bus_owner_pid() {
  local out
  out="$(busctl call org.freedesktop.DBus /org/freedesktop/DBus \
         org.freedesktop.DBus GetConnectionUnixProcessID s "$DBUS_NAME" 2>/dev/null)" || return 1
  printf '%s' "$out" | awk '{print $2}'
}

# MACs of the stations the AP currently has associated (one per line, lower
# case). This is the gateway-side L2 view: HTTP at the mock portal carries no MAC.
ap_stations() {
  apx iw dev "$AP_IFACE" station dump 2>/dev/null | awk '/^Station /{print tolower($2)}'
}

# Snapshot the client netdev + AP view as JSON on stdout. Used before the PHY
# move and after handoff; assert_mac.py reads these, run.sh does not judge them.
mac_snapshot() {
  local host nmhw stations
  host="$(cat "/sys/class/net/$CL_IFACE/address" 2>/dev/null || true)"
  nmhw="$(nmcli -g GENERAL.HWADDR device show "$CL_IFACE" 2>/dev/null | tr -d '\\' || true)"
  stations="$(ap_stations | jq -R . | jq -s .)"
  jq -n --arg h "$host" --arg n "$nmhw" --argjson s "${stations:-[]}" \
    '{host_mac:$h, nm_hwaddr:$n, ap_stations:$s}'
}

nm_reload() {
  if have systemctl && systemctl is-active --quiet NetworkManager; then
    systemctl reload NetworkManager 2>/dev/null && return 0
  fi
  nmcli general reload 2>/dev/null || true
}

wait_for() { # wait_for <timeout_s> <description> <cmd...>
  local timeout="$1" desc="$2"; shift 2
  local deadline=$(( SECONDS + timeout ))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if "$@" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  warn "timed out after ${timeout}s waiting for: $desc"
  return 1
}

# ── teardown-only short-circuit ──────────────────────────────────────────
if [ "$TEARDOWN_ONLY" -eq 1 ]; then
  [ "$(id -u)" -eq 0 ] || die "must be root for --teardown-only"
  log "teardown-only: cleaning up any prior hwsim-harness state"
  # cleanup() runs via the EXIT trap; force the unload path on.
  exit 0
fi

# ═════════════════════════════════════════════════════════════════════════
#  Preconditions
# ═════════════════════════════════════════════════════════════════════════
hdr "0. preconditions"
[ "$(id -u)" -eq 0 ] || die "run.sh must be root (sudo bash tests/e2e-hwsim/run.sh)"

# Fail fast if this box can't do the privileged ops the harness needs. It
# creates network namespaces and loads mac80211_hwsim; a container usually
# lacks CAP_SYS_ADMIN/CAP_SYS_MODULE (even with sudo) and has no kernel-module
# tree, so it would otherwise fail deep in the run with a confusing error.
# Probe the netns op directly (reversible) and, if it fails, tailor the message
# for a container so the user knows to run this on the host, not the toolbox.
if have ip; then
  _pf_err="/tmp/gatepath-hwsim-precheck.$$.err"
  if ip netns add gp-netns-precheck 2>"$_pf_err"; then
    ip netns del gp-netns-precheck 2>/dev/null || true
    rm -f "$_pf_err"
    ok "privileged netns ops available"
  else
    _pf_msg="$(head -n1 "$_pf_err" 2>/dev/null)"
    rm -f "$_pf_err"
    # `ip netns add` can leave a stale /run/netns entry even when it fails (the
    # name is created before the failing step), so clear it before we abort.
    ip netns del gp-netns-precheck 2>/dev/null || true
    if [ -f /run/.containerenv ] || [ -f /.dockerenv ]; then
      err "cannot create a network namespace: ${_pf_msg:-permission denied}"
      err "This is a CONTAINER — the hwsim harness needs host-level netns + kernel-"
      err "module privilege it does not have. You CAN build here:"
      err "    bash tests/e2e-hwsim/build-helper.sh"
      die "but RUN this script from a host shell on the bare-metal/VM box, not the container."
    else
      err "cannot create a network namespace: ${_pf_msg:-permission denied}"
      die "the harness needs CAP_SYS_ADMIN — run on a host with full privilege."
    fi
  fi
fi

[ -x "$HELPER_BIN" ] || die "helper binary not found at $HELPER_BIN — run: bash tests/e2e-hwsim/build-helper.sh"
ok "helper binary present: $HELPER_BIN"

for t in iw wpa_supplicant dnsmasq nmcli ip python3 busctl modprobe jq curl; do
  have "$t" || die "required tool missing: $t"
done
have curl || warn "curl not found — the in-netns runner needs it; install curl"
ok "required tools present"

if [ "$DHCP_MODE" = "real" ]; then
  have udhcpc || have busybox \
    || die "--dhcp real needs busybox/udhcpc on PATH; use --dhcp static (default) instead"
fi

if ! systemctl is-active --quiet NetworkManager 2>/dev/null; then
  die "NetworkManager is not active; the helper requires it (Device.Connectivity)"
fi
ok "NetworkManager active"

WORKDIR="$(mktemp -d /tmp/gatepath-hwsim.XXXXXX)" || die "mktemp failed"
mkdir -p "$WORKDIR/bin"
# World-readable so the logs can be inspected from a shared /tmp (e.g. a
# toolbox/distrobox container on the same host). Test artifacts only — open
# network, no secrets. Files inside are written 0644 by default.
chmod 0755 "$WORKDIR"
log "workdir: $WORKDIR"

# Pre-clean wedged state from a prior crashed run so we fail at REAL problems,
# not leftovers: a stale helper still owns the bus name, and the helper's
# create_netns refuses if the `gatepath` netns already exists.
if busctl_name_has_owner; then
  spid="$(bus_owner_pid)"
  warn "stale process owns $DBUS_NAME (pid ${spid:-?}) — killing it before we start"
  [ -n "$spid" ] && kill "$spid" 2>/dev/null || true
  pkill -f "$HELPER_BIN" 2>/dev/null || true
  for _ in $(seq 1 5); do busctl_name_has_owner || break; sleep 1; done
  busctl_name_has_owner && die "could not free $DBUS_NAME; run --teardown-only, or reboot if it persists"
fi
if ip netns list 2>/dev/null | grep -q "^${NETNS}\b"; then
  warn "stale netns '$NETNS' present — removing it (helper refuses a pre-existing netns)"
  ip netns del "$NETNS" 2>/dev/null || true
fi
# Clear a half-state mount/file that would make the helper's `ip netns add` fail.
for d in /run/netns /var/run/netns; do
  if [ -e "$d/$NETNS" ]; then
    umount "$d/$NETNS" 2>/dev/null || true
    rm -f "$d/$NETNS" 2>/dev/null || true
  fi
done
if ip netns list 2>/dev/null | grep -q "^${AP_NETNS}\b"; then
  warn "stale AP netns '$AP_NETNS' present — removing it (returns its PHY to the host)"
  pkill -f "netns exec $AP_NETNS" 2>/dev/null || true
  ip netns del "$AP_NETNS" 2>/dev/null || true
  sleep 1
fi

# ═════════════════════════════════════════════════════════════════════════
#  1. Virtual radios
# ═════════════════════════════════════════════════════════════════════════
hdr "1. virtual radios (mac80211_hwsim)"
iw reg set US 2>/dev/null || true

# Snapshot existing hwsim netdevs so we only ever claim radios WE create and
# never disturb a real phy0 the box may have.
hwsim_netdevs() {
  local d drv
  for d in /sys/class/net/*; do
    [ -e "$d/phy80211/name" ] || continue
    drv="$(basename "$(readlink -f "$d/device/driver" 2>/dev/null)" 2>/dev/null || true)"
    [ "$drv" = "mac80211_hwsim" ] && basename "$d"
  done
}

mapfile -t PRE_HWSIM < <(hwsim_netdevs)
if lsmod 2>/dev/null | grep -q '^mac80211_hwsim'; then
  warn "mac80211_hwsim already loaded — reusing existing virtual radios, NOT unloading on exit"
  # Only claim radios that look idle. A radio another tool is using is
  # administratively UP or already carries an IP; renaming it out from under
  # that tool would break it. Skip those — the >=2 check below then fails
  # honestly if fewer than two idle radios remain.
  NEW_HWSIM=()
  while IFS= read -r _hw; do
    [ -n "$_hw" ] || continue
    if ip link show "$_hw" 2>/dev/null | grep -qw 'state UP' \
       || ip -o addr show "$_hw" 2>/dev/null | grep -q 'inet'; then
      warn "  skipping hwsim radio $_hw (in use: UP or has an IP)"
      continue
    fi
    NEW_HWSIM+=("$_hw")
  done < <(hwsim_netdevs)
else
  modprobe mac80211_hwsim radios=2 2>"$WORKDIR/modprobe.err" \
    || die "modprobe mac80211_hwsim radios=2 failed: $(cat "$WORKDIR/modprobe.err")"
  LOADED_HWSIM=1
  # Settle: udev/NM enumerate the new netdevs. Poll in-shell (the helper
  # function isn't available to a `bash -c` subshell).
  for _ in $(seq 1 10); do
    [ "$(hwsim_netdevs | wc -l)" -ge 2 ] && break
    sleep 1
  done
  # NEW = post − pre
  mapfile -t ALL_HWSIM < <(hwsim_netdevs)
  NEW_HWSIM=()
  for n in "${ALL_HWSIM[@]}"; do
    skip=0
    for p in "${PRE_HWSIM[@]:-}"; do [ "$n" = "$p" ] && skip=1; done
    [ "$skip" -eq 0 ] && NEW_HWSIM+=("$n")
  done
fi

[ "${#NEW_HWSIM[@]}" -ge 2 ] || die "need 2 hwsim radios, found ${#NEW_HWSIM[@]}: ${NEW_HWSIM[*]:-none}"
RAW_AP="${NEW_HWSIM[0]}"
RAW_CL="${NEW_HWSIM[1]}"
log "claiming hwsim radios: AP=$RAW_AP  client=$RAW_CL"

# Release from NM, down, rename to unambiguous names.
rename_iface() {
  local from="$1" to="$2"
  [ "$from" = "$to" ] && return 0
  nmcli device set "$from" managed no >/dev/null 2>&1 || true
  ip link set "$from" down 2>/dev/null || true
  ip link set "$from" name "$to" 2>/dev/null \
    || die "could not rename $from → $to (busy?)"
}
rename_iface "$RAW_AP" "$AP_IFACE"
rename_iface "$RAW_CL" "$CL_IFACE"
ok "radios renamed: $AP_IFACE (AP), $CL_IFACE (client)"

# ═════════════════════════════════════════════════════════════════════════
#  2. Open AP + DHCP/DNS + mock portal — ALL inside the AP netns
# ═════════════════════════════════════════════════════════════════════════
hdr "2. open AP, DHCP/DNS, mock captive portal (in $AP_NETNS)"
# hwsim radios often come up SOFT-BLOCKED by rfkill, and NM may have wifi
# disabled — either one silently breaks BOTH AP-enable and client scanning.
# rfkill is global (not netns-scoped), so clear it before we move the PHY.
have rfkill && rfkill unblock all 2>/dev/null || true
nmcli radio wifi on 2>/dev/null || true
nmcli device set "$AP_IFACE" managed no >/dev/null 2>&1 || true

# Move the AP radio into its own netns so 192.168.77.1 is remote to the client.
AP_PHY="$(cat "/sys/class/net/$AP_IFACE/phy80211/name" 2>/dev/null)"
[ -n "$AP_PHY" ] || die "could not resolve the PHY for $AP_IFACE"
ip netns add "$AP_NETNS" || die "could not create AP netns $AP_NETNS"
AP_NETNS_CREATED=1
iw phy "$AP_PHY" set netns name "$AP_NETNS" 2>"$WORKDIR/apphy.err" \
  || die "could not move AP PHY $AP_PHY into $AP_NETNS: $(cat "$WORKDIR/apphy.err")"
apx ip link set lo up 2>/dev/null || true
apx ip link set "$AP_IFACE" up 2>/dev/null || true
ok "AP radio $AP_IFACE (phy $AP_PHY) moved into $AP_NETNS"

cat > "$WORKDIR/ap.conf" <<EOF
country=US
ctrl_interface=DIR=$WORKDIR/wpa-ap
network={
    ssid="$SSID"
    mode=2
    frequency=$AP_CHANNEL_FREQ
    key_mgmt=NONE
}
EOF
# Run wpa_supplicant verbose (-dd) inside the AP netns so a failure to enable
# the AP is visible in wpa-ap.log.
apx wpa_supplicant -i "$AP_IFACE" -D nl80211 -c "$WORKDIR/ap.conf" -dd \
  >"$WORKDIR/wpa-ap.log" 2>&1 &
AP_WPA_PID=$!

# Process-alive is NOT enough: wpa_supplicant can stay up but fail to enable the
# AP (bad channel / regdomain / no-IR). Wait for it to ACTUALLY beacon — the
# interface flips to "type AP" and the log prints AP-ENABLED — before we trust it.
ap_ready=0
for _ in $(seq 1 15); do
  kill -0 "$AP_WPA_PID" 2>/dev/null || break
  if apx iw dev "$AP_IFACE" info 2>/dev/null | grep -qi 'type AP' \
     || grep -q 'AP-ENABLED' "$WORKDIR/wpa-ap.log" 2>/dev/null; then
    ap_ready=1; break
  fi
  sleep 1
done
if [ "$ap_ready" -ne 1 ]; then
  err "AP did NOT start beaconing on $AP_IFACE (wpa_supplicant AP-mode failed)."
  err "wpa-ap.log tail (-dd):"; tail -n 45 "$WORKDIR/wpa-ap.log" 2>/dev/null | sed 's/^/      /' >&2
  err "key AP/mode/error lines from the log:"
  grep -iE 'AP-|iftype|interface state|Mode:|channel|freq|Failed|Could not|not (allowed|permitted)|nl80211.*(fail|error)|country|select_network|disabled' \
    "$WORKDIR/wpa-ap.log" 2>/dev/null | tail -n 25 | sed 's/^/      /' >&2
  err "iface (iw dev $AP_IFACE info):"; apx iw dev "$AP_IFACE" info 2>/dev/null | sed 's/^/      /' >&2
  err "rfkill:"; { have rfkill && rfkill list 2>/dev/null || echo "(rfkill not installed)"; } | sed 's/^/      /' >&2
  die "AP failed to enable — see the wpa-ap.log lines above (full log: $WORKDIR/wpa-ap.log)"
fi

apx ip addr replace "$AP_CIDR" dev "$AP_IFACE" || die "could not set AP address"
ok "AP beaconing in $AP_NETNS on $AP_IFACE ($AP_ADDR), SSID '$SSID'"

# DHCP/DNS server inside the AP netns. No firewalld here (the AP netns has no
# firewall), and no rp_filter conflict (client and AP are in different netns).
apx dnsmasq --keep-in-foreground --bind-interfaces --interface="$AP_IFACE" \
  --no-resolv --no-hosts \
  --dhcp-range="$DHCP_RANGE_LO,$DHCP_RANGE_HI,255.255.255.0,12h" \
  --dhcp-option=3,"$AP_ADDR" --dhcp-option=6,"$AP_ADDR" \
  --address="/#/$AP_ADDR" \
  --pid-file="$WORKDIR/dnsmasq.pid" \
  >"$WORKDIR/dnsmasq.log" 2>&1 &
DNSMASQ_PID=$!
sleep 1
kill -0 "$DNSMASQ_PID" 2>/dev/null || die "dnsmasq died; see $WORKDIR/dnsmasq.log"
ok "dnsmasq serving DHCP/DNS on $AP_IFACE (wildcard DNS → $AP_ADDR)"

# Mock captive portal inside the AP netns. complete_after huge so it stays
# captive (never auto-validates) for the whole run — the helper's is_captive
# gate needs NM to keep flagging PORTAL until SetupCaptive.
( cd "$REPO_ROOT" && \
  apx env PORTAL_HOST="$AP_ADDR" PORTAL_PORT="$PORTAL_PORT" PORTAL_COMPLETE_AFTER=1000000 \
  python3 -m mockportal.server >"$WORKDIR/mockportal.log" 2>&1 ) &
MOCKPORTAL_PID=$!
wait_for 10 "mock portal on $AP_ADDR:$PORTAL_PORT" \
  apx curl -sS -m 2 -o /dev/null "http://$AP_ADDR:$PORTAL_PORT/portal" \
  || die "mock portal never came up; see $WORKDIR/mockportal.log"
ok "mock captive portal up at $PORTAL_URL"

# ═════════════════════════════════════════════════════════════════════════
#  3. Trusted-net sentinel (host-only) + confinement belt
# ═════════════════════════════════════════════════════════════════════════
hdr "3. trusted-net sentinel + forward block"
ip link add "$SENTINEL_IFACE" type dummy 2>/dev/null || true
ip addr replace "$SENTINEL_CIDR" dev "$SENTINEL_IFACE"
ip link set "$SENTINEL_IFACE" up
mkdir -p "$WORKDIR/sentinel-root"
printf 'gatepath-hwsim-sentinel-ok\n' > "$WORKDIR/sentinel-root/health"
python3 -m http.server "$PORTAL_PORT" --bind "$SENTINEL_ADDR" \
  --directory "$WORKDIR/sentinel-root" >"$WORKDIR/sentinel.log" 2>&1 &
SENTINEL_PID=$!
wait_for 10 "sentinel on $SENTINEL_ADDR" \
  curl -sS -m 2 -o /dev/null "$SENTINEL_URL" \
  || die "sentinel never came up; see $WORKDIR/sentinel.log"
ok "sentinel reachable from host: $SENTINEL_URL"

# Confinement is now STRUCTURAL: the AP lives in its own netns (only the captive
# subnet + lo, no route to the host's sentinel and no forwarding), and the
# gatepath netns reaches the world only through that AP. So the sentinel
# (10.123.0.x, host netns) is unreachable from inside the gatepath netns by
# construction — the same property real netns isolation gives. No firewall rule
# is needed; the no-leak runner probe asserts it directly.
log "confinement is structural (AP isolated in $AP_NETNS); no-leak asserted by the runner"

# ═════════════════════════════════════════════════════════════════════════
#  4. Connect the client via NetworkManager → PORTAL
# ═════════════════════════════════════════════════════════════════════════
hdr "4. NetworkManager connects the client"
# Point NM's connectivity check at the portal's /generate_204 (302 → unambiguous
# PORTAL) so the helper's is_captive gate (Device.Connectivity==PORTAL) passes.
# This is global + restored right after SetupCaptive (and in cleanup). During the
# window other interfaces may briefly flag captive — see README "side effects".
cat > "$NM_CONN_DROPIN" <<EOF
[connectivity]
enabled=true
uri=http://$AP_ADDR/generate_204
interval=5
EOF
INSTALLED_NM_DROPIN=1
nm_reload
log "NM connectivity check pointed at http://$AP_ADDR/generate_204 (global, temporary)"

nmcli device set "$CL_IFACE" managed yes >/dev/null 2>&1 || true
nmcli device wifi rescan ifname "$CL_IFACE" >/dev/null 2>&1 || true
if ! wait_for 25 "SSID '$SSID' to appear in scan" \
  bash -c "nmcli -t -f SSID device wifi list ifname '$CL_IFACE' 2>/dev/null | grep -qx '$SSID'"; then
  # Disambiguate "AP not beaconing" from "NM not scanning" by scanning at the
  # driver level, bypassing NM. If `iw` sees the SSID but NM doesn't, it's an NM
  # problem; if neither does, the RF link / AP beaconing is the problem.
  warn "SSID not seen via NM. Driver-level scan on $CL_IFACE (iw):"
  ip link set "$CL_IFACE" up 2>/dev/null || true
  iw dev "$CL_IFACE" scan 2>&1 | grep -iE 'SSID|freq|signal|BSS ' | head -n 20 | sed 's/^/      /' >&2 || true
  warn "radios overview (iw dev):"
  iw dev 2>/dev/null | grep -iE 'Interface|type|channel|ssid|addr' | sed 's/^/      /' >&2 || true
  warn "AP wpa_supplicant tail:"
  tail -n 12 "$WORKDIR/wpa-ap.log" 2>/dev/null | sed 's/^/      /' >&2 || true
  warn "attempting NM connect anyway"
fi

# Drop any stale profile from a prior run so connect starts clean.
nmcli connection delete "$SSID" >/dev/null 2>&1 || true
if [ "$MAC_POLICY" != "default" ]; then
  # Pin the profile's MAC policy BEFORE it first activates, so the very first
  # association already uses it. `device wifi connect` would activate first.
  log "client profile cloned-mac-address=$MAC_POLICY"
  { nmcli connection add type wifi ifname "$CL_IFACE" con-name "$SSID" ssid "$SSID" \
      802-11-wireless.cloned-mac-address "$MAC_POLICY" \
    && nmcli connection up "$SSID" ifname "$CL_IFACE"; } >"$WORKDIR/nmcli-connect.log" 2>&1
  _connect_rc=$?
else
  nmcli device wifi connect "$SSID" ifname "$CL_IFACE" >"$WORKDIR/nmcli-connect.log" 2>&1
  _connect_rc=$?
fi
if [ "$_connect_rc" -ne 0 ]; then
  warn "nmcli connect error:"; sed 's/^/      /' "$WORKDIR/nmcli-connect.log" >&2
  warn "BSS seen by NM (nmcli dev wifi list):"
  nmcli -f SSID,BSSID,CHAN,SIGNAL,SECURITY device wifi list ifname "$CL_IFACE" 2>/dev/null \
    | grep -iE "SSID|$SSID" | sed 's/^/      /' >&2 || true
fi
wait_for 30 "$CL_IFACE to associate" \
  bash -c "nmcli -g GENERAL.STATE device show '$CL_IFACE' 2>/dev/null | grep -q '100'" \
  || warn "client did not reach state=connected; continuing to portal poll"

# The helper's is_captive reads the device's Ip4Connectivity (NM has no bare
# Device.Connectivity property); poll the matching nmcli field.
# nmcli -g returns e.g. "2 (portal)", so match the word, not the whole line.
if wait_for 40 "NM to flag $CL_IFACE IPv4 connectivity = PORTAL" \
   bash -c "nmcli -g GENERAL.IP4-CONNECTIVITY device show '$CL_IFACE' 2>/dev/null | grep -qiw portal"; then
  ok "$CL_IFACE connected, NM IP4-CONNECTIVITY = portal"
else
  warn "NM did not flag $CL_IFACE IP4-CONNECTIVITY=portal (got: $(nmcli -g GENERAL.IP4-CONNECTIVITY device show "$CL_IFACE" 2>/dev/null))"
  warn "device state:"; nmcli device show "$CL_IFACE" 2>/dev/null | sed 's/^/      /' >&2 || true
  warn "SetupCaptive will likely be refused with NotCaptive. See README troubleshooting."
fi

# Confirm the client can actually reach the (now remote, in-$AP_NETNS) portal over
# the RF link, reproducing NM's per-device check. 302 ⇒ the path works and NM
# should classify PORTAL.
cl_ip="$(nmcli -g IP4.ADDRESS device show "$CL_IFACE" 2>/dev/null | head -1 | cut -d/ -f1)"
log "diag: bound curl $CL_IFACE (src ${cl_ip:-?}) → http://$AP_ADDR/generate_204:"
curl --interface "$CL_IFACE" -m 5 -sS -o /dev/null \
  -w '      http_code=%{http_code} (302 ⇒ portal reachable over RF)\n' \
  "http://$AP_ADDR/generate_204" 2>&1 | sed 's/^/      /' >&2 || true

# Evidence for the MAC carry-through pass (assert_mac.py): what the client
# netdev and the AP see BEFORE the helper moves the PHY.
# `policy` comes from the APP's own NM read (gatepath.mac_handoff via
# record_policy.py), so assert_mac.py checks the real code path against the
# profile configured above rather than echoing --mac-policy back at itself.
# If the read fails no `policy` key is written and the assertion fails.
mac_snapshot >"$WORKDIR/mac-before.json" 2>/dev/null \
  && log "recorded pre-move MAC evidence (profile: $MAC_POLICY)" \
  || warn "could not record pre-move MAC evidence; the MAC assertions will fail"
if pol_json="$(python3 -I "$HWSIM_DIR/record_policy.py" "$CL_IFACE" 2>"$WORKDIR/record-policy.err")"; then
  jq -s '.[0] + .[1]' "$WORKDIR/mac-before.json" <(printf '%s' "$pol_json") \
    >"$WORKDIR/mac-before.merged" 2>/dev/null \
    && mv "$WORKDIR/mac-before.merged" "$WORKDIR/mac-before.json" \
    && log "app's NM policy read recorded"
else
  warn "app's NM policy read failed ($(head -c 200 "$WORKDIR/record-policy.err" 2>/dev/null)); recorded_policy check will fail"
fi

# ═════════════════════════════════════════════════════════════════════════
#  5. Install helper runtime artifacts
# ═════════════════════════════════════════════════════════════════════════
hdr "5. install helper artifacts"
mkdir -p "$HELPER_STATE_DIR" "$RUNNER_INSTALL_DIR" "$HELPER_RUNTIME_DIR"

# Render the runner from its template: substitute the @PLACEHOLDER@ tokens with
# the canonical values from lib.sh so lib.sh stays the single source of truth
# (the runner runs in the helper's clean unit env and can't source lib.sh). Use
# '#' as the sed delimiter since the values contain '/'.
sed -e "s#@IFACE@#$CL_IFACE#g" \
    -e "s#@CLIENT_CIDR@#$CLIENT_STATIC_CIDR#g" \
    -e "s#@GATEWAY@#$AP_ADDR#g" \
    -e "s#@SENTINEL_URL@#$SENTINEL_URL#g" \
    -e "s#@VERDICT@#$RUNNER_VERDICT#g" \
    -e "s#@WEBVIEW_MARKER@#$WEBVIEW_MARKER#g" \
    -e "s#@GATEPATH_PYTHONPATH@#$REPO_ROOT/desktop#g" \
    -e "s#@RUNNER_LOG@#$RUNNER_LOG#g" \
    "$HWSIM_DIR/portal-webview-runner.hwsim" > "$WORKDIR/portal-webview-runner.rendered" \
  || die "could not render the runner template"
# Fail loud if any token went unsubstituted (typo'd placeholder / new var) so we
# never install a runner that probes a literal '@IFACE@'.
if grep -q '@[A-Z_][A-Z_]*@' "$WORKDIR/portal-webview-runner.rendered"; then
  die "runner template has unsubstituted placeholders: $(grep -o '@[A-Z_][A-Z_]*@' "$WORKDIR/portal-webview-runner.rendered" | sort -u | tr '\n' ' ')"
fi
install -m 0755 "$WORKDIR/portal-webview-runner.rendered" "$RUNNER_INSTALL_PATH"
# Relabel for SELinux: systemd (init_t) executes the runner as a transient unit;
# a var_lib_t script would be denied execution under enforcing. bin_t is the
# standard "executable systemd can run" type. Harmless if SELinux is off.
chcon -t bin_t "$RUNNER_INSTALL_PATH" 2>/dev/null || true
ok "runner installed at $RUNNER_INSTALL_PATH"
if [ "$WEBVIEW" -eq 1 ]; then
  : > "$WEBVIEW_MARKER"
  log "webview marker set — runner will exec the real WebKit WebView"
fi

# System-bus policy so root can own the helper's name on the REAL system bus.
install -m 0644 "$CRATE_DIR/data/${DBUS_NAME}.conf" "$DBUS_CONF_DST"
INSTALLED_DBUS_CONF=1
busctl call org.freedesktop.DBus / org.freedesktop.DBus ReloadConfig >/dev/null 2>&1 || true
ok "D-Bus system policy installed + reloaded"

# PolicyKit needs TWO things:
#   (1) the action REGISTERED — polkit refuses CheckAuthorization for an
#       unregistered action ("Action ... is not registered"). The shipped
#       .policy lives under read-only /usr/share, so on an immutable host we
#       overlay-mount it on top of the actions dir (originals preserved).
#   (2) a rules.d YES rule so the registered action (default auth_admin_keep)
#       authorizes without a prompt on a headless box.
cat > "$POLKIT_RULE_DST" <<'EOF'
// hwsim harness only — auto-allow Gatepath helper actions (no auth agent on a
// headless test box). Removed on teardown; never installed on real systems.
polkit.addRule(function(action, subject) {
    if (action.id.indexOf("com.ventouxlabs.Gatepath.NetNsHelper.") === 0) {
        return polkit.Result.YES;
    }
});
EOF
INSTALLED_POLKIT=1
ok "polkit YES rule installed at $POLKIT_RULE_DST"

# Register the action by overlaying our .policy onto the read-only actions dir.
_pk_ovl_upper="$RUNNER_INSTALL_DIR/polkit-upper"
_pk_ovl_work="$RUNNER_INSTALL_DIR/polkit-work"
rm -rf "$_pk_ovl_upper" "$_pk_ovl_work"
mkdir -p "$_pk_ovl_upper" "$_pk_ovl_work"
install -m 0644 "$CRATE_DIR/data/${DBUS_NAME}.policy" "$_pk_ovl_upper/${DBUS_NAME}.policy" \
  || die "could not stage the polkit .policy"
# Match SELinux context to a sibling action so polkit can read it under enforcing.
_ref_policy="$(ls "$POLKIT_ACTIONS_DIR"/*.policy 2>/dev/null | head -1)"
[ -n "$_ref_policy" ] && chcon --reference="$_ref_policy" "$_pk_ovl_upper/${DBUS_NAME}.policy" 2>/dev/null || true
_pk_policy_dst="$POLKIT_ACTIONS_DIR/${DBUS_NAME}.policy"
if mount -t overlay gatepath-polkit \
     -o "lowerdir=$POLKIT_ACTIONS_DIR,upperdir=$_pk_ovl_upper,workdir=$_pk_ovl_work" \
     "$POLKIT_ACTIONS_DIR" 2>"$WORKDIR/polkit-ovl.err"; then
  POLKIT_OVERLAY_MOUNTED=1
  ok "polkit action registered via overlay on $POLKIT_ACTIONS_DIR"
else
  warn "overlay-mount failed: $(cat "$WORKDIR/polkit-ovl.err")"
  # Fallback: transiently remount /usr rw and drop the action file in directly
  # (restorecon fixes the SELinux label via the real path). Removed on teardown.
  # Track the rw state in USR_REMOUNTED_RW so cleanup can force /usr back to ro
  # even if we're killed mid-window; re-seal inline so /usr is writable only for
  # the single install, not the rest of the run.
  if mount -o remount,rw /usr 2>/dev/null; then
    USR_REMOUNTED_RW=1
    if install -m 0644 "$CRATE_DIR/data/${DBUS_NAME}.policy" "$_pk_policy_dst" 2>/dev/null; then
      restorecon "$_pk_policy_dst" 2>/dev/null || true
      POLKIT_POLICY_COPIED=1
      ok "polkit action registered by copy into /usr (transient remount)"
    else
      warn "could not register the polkit action — SetupCaptive auth will fail 'not registered'"
    fi
    mount -o remount,ro /usr 2>/dev/null && USR_REMOUNTED_RW=0
  else
    warn "could not remount /usr rw to register the polkit action — SetupCaptive auth may fail 'not registered'"
  fi
fi
# Restart polkit so it (re)reads the actions dir (incl. our action) and the
# rules.d rule, BEFORE the helper connects to it in step 6.
systemctl restart polkit >/dev/null 2>&1 || warn "could not restart polkit"

# DHCP client shim the helper will exec inside the netns. The helper's argv is
# `udhcpc -f -q -n -t 6 -i <iface>` (no -s); our shim supplies the rest.
if [ "$DHCP_MODE" = "static" ]; then
  cat > "$WORKDIR/bin/udhcpc" <<EOF
#!/bin/sh
# static-lease shim. The helper waits on this as its "DHCP" step and treats
# success as proof L2 is up (in production the real client can't get a lease
# until wpa_supplicant associates). So MIRROR that: wait for the in-netns
# association (carrier) before pinning the lease and returning 0 — otherwise we
# falsely report success into a netns with no L2 and the WebView has no path.
exec >>/tmp/gatepath-hwsim-dhcp.log 2>&1
echo "=== dhcp-shim argv=[\$*] ==="
set -x
iface=""; prev=""
for a in "\$@"; do [ "\$prev" = "-i" ] && iface="\$a"; prev="\$a"; done
[ -n "\$iface" ] || iface="$CL_IFACE"
assoc=no
for _ in \$(seq 1 25); do
  if iw dev "\$iface" link 2>/dev/null | grep -qi 'Connected to'; then assoc=yes; break; fi
  sleep 1
done
iw dev "\$iface" link 2>&1 || true
ip -br link show "\$iface" 2>&1 || true
ip addr replace "$CLIENT_STATIC_CIDR" dev "\$iface"
ip route replace default via "$AP_ADDR" dev "\$iface"
# A real DHCP client also installs the lease's DNS option; this shim must too,
# or the netns has an address and a route but no resolver. Everything then
# works by bare IP and nothing works by hostname — which is how #142 hid: the
# harness only ever navigates to http://$AP_ADDR/portal, so the missing
# resolver was invisible until the off-domain subresource needed to resolve.
# We run under \`ip netns exec\`, and the helper pre-creates
# /etc/netns/<ns>/resolv.conf, so this write lands in that bind-mounted file
# rather than on the host's resolver.
printf 'nameserver %s\n' "$AP_ADDR" > /etc/resolv.conf
if [ "\$assoc" != yes ]; then
  echo "WARN: \$iface never associated (no carrier) after 25s — failing DHCP so SetupCaptive refuses honestly"
  exit 1
fi
echo "associated; lease pinned"
exit 0
EOF
else
  cat > "$WORKDIR/bin/udhcpc.script" <<'EOF'
#!/bin/sh
case "$1" in
  deconfig) ip addr flush dev "$interface" 2>/dev/null || true ;;
  bound|renew)
    ip addr replace "$ip/${mask:-24}" dev "$interface"
    [ -n "${router:-}" ] && ip route replace default via "$router" dev "$interface"
    ;;
esac
exit 0
EOF
  chmod +x "$WORKDIR/bin/udhcpc.script"
  realudhcpc="$(command -v udhcpc || true)"
  cat > "$WORKDIR/bin/udhcpc" <<EOF
#!/bin/sh
# real-DHCP shim: inject the -s script the helper's argv omits.
exec ${realudhcpc:-busybox udhcpc} "\$@" -s "$WORKDIR/bin/udhcpc.script"
EOF
fi
chmod +x "$WORKDIR/bin/udhcpc"
ok "DHCP shim ($DHCP_MODE) installed in $WORKDIR/bin"

# ═════════════════════════════════════════════════════════════════════════
#  6. Launch the helper as root on the real system bus
# ═════════════════════════════════════════════════════════════════════════
hdr "6. launch helper"
# Sanity: under the helper's PATH, `udhcpc` must resolve to OUR shim, not a
# system client — otherwise the in-netns DHCP runs a real client against the
# fake AP and SetupCaptive fails at the DHCP wait.
_resolved="$(PATH="$WORKDIR/bin:/usr/sbin:/usr/bin:/sbin:/bin" command -v udhcpc 2>/dev/null || true)"
[ "$_resolved" = "$WORKDIR/bin/udhcpc" ] \
  || warn "udhcpc resolves to '${_resolved:-<none>}', not the shim — in-netns DHCP may misbehave"

GATEPATH_LOG="${GATEPATH_LOG:-debug}" \
GATEPATH_DHCP_CLIENT=udhcpc \
PATH="$WORKDIR/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
  "$HELPER_BIN" >"$WORKDIR/helper.log" 2>&1 &
HELPER_PID=$!
if wait_for 15 "helper to own $DBUS_NAME" busctl_name_has_owner; then
  ok "helper owns $DBUS_NAME (pid $HELPER_PID)"
else
  err "helper did not claim the bus name. Last log lines:"
  tail -n 30 "$WORKDIR/helper.log" 2>/dev/null | sed 's/^/      /' >&2
  die "helper startup failed"
fi

# ═════════════════════════════════════════════════════════════════════════
#  7. Drive the privileged path
# ═════════════════════════════════════════════════════════════════════════
hdr "7. drive SetupCaptive → LaunchPortal → TeardownCaptive"
PASS=1
note_fail() { err "$1"; PASS=0; }

# --- Diagnostics (no rebuild): what NM reports + whether a root process can
#     reach NM over raw D-Bus the way the helper's is_captive does. This
#     disambiguates "NM didn't flag PORTAL" (NotCaptive) from "helper can't
#     talk to NM" (BackendUnavailable = is_captive DbusFailed). ---
log "diag: NM Device IP4-CONNECTIVITY[$CL_IFACE] = $(nmcli -g GENERAL.IP4-CONNECTIVITY device show "$CL_IFACE" 2>&1)"
log "diag: NM global connectivity            = $(nmcli networking connectivity 2>&1)"
if busctl call org.freedesktop.NetworkManager /org/freedesktop/NetworkManager \
     org.freedesktop.NetworkManager GetDevices >/dev/null 2>"$WORKDIR/nm-getdevices.err"; then
  log "diag: raw D-Bus GetDevices(root)     = OK (NM reachable on the system bus)"
else
  log "diag: raw D-Bus GetDevices(root)     = FAILED: $(cat "$WORKDIR/nm-getdevices.err")"
fi

# --- Drive the whole session over ONE persistent D-Bus connection ---
# busctl opens a fresh connection per call, which trips the helper's name-watch
# auto-teardown (the one-shot caller "disconnects" the instant SetupCaptive
# returns) and its SenderMismatch check (LaunchPortal must come from the setup
# owner). drive.py holds one connection for SetupCaptive → LaunchPortal →
# wait-for-verdict → TeardownCaptive, exactly like the real GUI.
have python3 && python3 -c 'import dbus' 2>/dev/null \
  || die "drive.py needs python3 + python-dbus (import dbus failed)"
rm -f "$RUNNER_VERDICT" "$RUNNER_LOG"
# Sample the AP's station list for the whole session: any second client
# identity appearing while the PHY is in the netns shows up here.
( while :; do ap_stations; sleep 1; done ) >"$WORKDIR/mac-during.txt" 2>/dev/null &
MAC_POLL_PID=$!
log "driving SetupCaptive → LaunchPortal → TeardownCaptive (single connection)"
drive_out="$(python3 "$HWSIM_DIR/drive.py" "$CL_IFACE" "$PORTAL_URL" "$RUNNER_VERDICT" 25 2>"$WORKDIR/drive.err")"
[ -s "$WORKDIR/drive.err" ] && cat "$WORKDIR/drive.err" >&2
sleep 1; kill_pid "$MAC_POLL_PID" "AP station poller"; MAC_POLL_PID=""

# Connectivity override no longer needed (it gated is_captive during setup).
if [ "$INSTALLED_NM_DROPIN" -eq 1 ]; then
  rm -f "$NM_CONN_DROPIN" 2>/dev/null || true
  INSTALLED_NM_DROPIN=0
  nm_reload
  log "restored NM connectivity config"
fi

setup_netns="$(printf '%s' "$drive_out" | jq -r '.setup_netns // empty' 2>/dev/null)"
launch_pid="$(printf '%s'  "$drive_out" | jq -r '.launch_pid  // empty' 2>/dev/null)"
teardown_st="$(printf '%s' "$drive_out" | jq -r '.teardown    // empty' 2>/dev/null)"
drive_error="$(printf '%s' "$drive_out" | jq -r '.error       // empty' 2>/dev/null)"

# --- SetupCaptive ---
if [ "$setup_netns" = "$NETNS_PATH" ]; then
  ok "SetupCaptive → $setup_netns"
else
  err "SetupCaptive failed: ${drive_error:-no netns path returned}"
  err "helper log tail:"; tail -n 25 "$WORKDIR/helper.log" 2>/dev/null | sed 's/^/      /' >&2
  die "cannot proceed without a netns"
fi

# --- LaunchPortal ---
if [ -n "$launch_pid" ]; then
  ok "LaunchPortal → pid $launch_pid"
else
  note_fail "LaunchPortal failed: ${drive_error:-no pid returned}"
  err "helper log tail:"; tail -n 25 "$WORKDIR/helper.log" 2>/dev/null | sed 's/^/      /' >&2
fi

# --- No-leak verdict (the core invariant the runner asserts from in-netns) ---
if [ -s "$RUNNER_VERDICT" ]; then
  log "runner verdict:"; sed 's/^/      /' "$RUNNER_VERDICT" >&2
  s_reach="$(jq -r '.sentinel_reachable' "$RUNNER_VERDICT" 2>/dev/null)"
  p_code="$(jq -r '.portal_http_code'    "$RUNNER_VERDICT" 2>/dev/null)"
  p_rc="$(jq -r '.portal_curl_rc'        "$RUNNER_VERDICT" 2>/dev/null)"
  if [ "$s_reach" = "false" ]; then
    ok "NO-LEAK: sentinel UNREACHABLE from inside the netns (confined)"
  else
    note_fail "LEAK: netns reached the trusted-net sentinel (sentinel_reachable=$s_reach)"
  fi
  # --webview must not pass while doing nothing. The runner records whether it
  # could actually start the WebView; before this, an exec that died on
  # ModuleNotFoundError was indistinguishable from a working WebView, because
  # the verdict is written before the exec and the exec replaces the process.
  # A real run hit exactly that: root's system python had no `gatepath`, the
  # WebView never started, and the harness still printed PASS.
  if [ "$WEBVIEW" -eq 1 ]; then
    w_ok="$(jq -r '.webview_ok' "$RUNNER_VERDICT" 2>/dev/null)"
    if [ "$w_ok" = "true" ]; then
      # `webview_ok` means the runner module IMPORTED, nothing more — the
      # template sets it from `python3 -c 'import ...'` before it execs the
      # WebView, and exec replaces the process so nothing can report back
      # afterwards. Saying "portal rendered in-netns" here overstated it by a
      # long way: a WebView with no display constructs fine, logs its WebKit
      # version, and then renders nothing at all. Report what was measured.
      ok "WEBVIEW: runner importable and exec'd (rendering NOT asserted here — see off-domain below)"
      # Rendering evidence, such as it is: the page must have been parsed for
      # any subresource to be requested. portal_webview only logs past its
      # version banner once resources start loading, so a runner log that
      # stops at that banner means the WebView never got as far as the page.
      # Anchored to logger OUTPUT, not any mention of the module: the runner
      # traces under `set -x`, so a bare substring match also counts the
      # `import` probe and the `exec` line and never trips.
      if [ "$(grep -cE '^(INFO|DEBUG|WARNING|ERROR):gatepath\.portal_webview' \
                "$RUNNER_LOG" 2>/dev/null)" -le 1 ]; then
        warn "WEBVIEW: the runner log stops at the WebKit version banner — the"
        warn "  WebView constructed but never rendered. Almost always a missing"
        warn "  display: drive.py passes empty WAYLAND_DISPLAY/DISPLAY/XAUTHORITY"
        warn "  and the runner's XDG_RUNTIME_DIR is derived from uid 0, so"
        warn "  window.present() has nothing to present to. Off-domain traffic"
        warn "  cannot be exercised in that state — see #120."
      fi
    else
      note_fail "WEBVIEW: --webview was requested but the WebView never started (webview_ok=$w_ok); see $RUNNER_LOG"
    fi
  fi
  # --- Off-domain confinement (#120) ---
  # Gated on the WebView having actually run: only it loads the portal PAGE and
  # therefore fetches the page's off-domain subresource. The curl probe above
  # requests /portal and reads nothing, so without --webview there is no
  # off-domain traffic to judge and this is not evaluated — reported as such,
  # never as a pass. That distinction is the whole subject of #120.
  #
  # What this proves: dnsmasq answers every name with the AP address, so an
  # ALLOWED off-domain request lands on the captive gateway and shows up in
  # mockportal's /log with its original Host header. Arriving there is the
  # evidence of confinement — the captive side saw it and the trusted side did
  # not (that half is the sentinel above). Off-domain traffic is allowed and
  # counted by design on both platforms since #119; the claim was never that it
  # does not happen.
  if [ "$WEBVIEW" -eq 1 ] && [ "${w_ok:-}" = "true" ]; then
    if apx curl -sS -m 6 -o "$WORKDIR/gateway-log.json" "http://$AP_ADDR/log"; then
      od_hosts="$(python3 - "$WORKDIR/gateway-log.json" <<'PY' 2>/dev/null
import json, sys
OFF_DOMAIN = {"evil-tracker.example.com", "external-site.example.com"}
try:
    entries = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    sys.exit(0)
seen = set()
for e in entries:
    headers = e.get("headers") or {}
    host = headers.get("Host") or headers.get("host") or ""
    host = host.split(":", 1)[0].strip().lower()
    if host in OFF_DOMAIN:
        seen.add(host)
print(",".join(sorted(seen)))
PY
)"
      if [ -n "$od_hosts" ]; then
        ok "OFF-DOMAIN CONFINED: reached the captive gateway, not the trusted net ($od_hosts)"
      else
        note_fail "OFF-DOMAIN: no off-domain request reached the gateway. Three causes, in descending likelihood: (a) the WebView never RENDERED, so the page was fetched but never parsed and no subresource was ever requested — check the WEBVIEW note above, this is the usual one when running headless; (b) something refused the request (the #119 regression); (c) the fixture aims it at a port the gateway does not serve (#120). Gateway log: $WORKDIR/gateway-log.json"
      fi
    else
      note_fail "OFF-DOMAIN: could not fetch the gateway request log from http://$AP_ADDR/log — claim NOT evaluated"
    fi
  elif [ "$WEBVIEW" -eq 1 ]; then
    log "off-domain: not evaluated (WebView did not start; see the WEBVIEW failure above)"
  else
    log "off-domain: not evaluated — needs --webview, since only the WebView loads the portal page and its subresources"
  fi

  if [ "$p_rc" = "0" ]; then
    ok "portal reachable from inside the netns (http $p_code)"
  else
    note_fail "portal NOT reachable from inside the netns (curl rc=$p_rc, http $p_code)"
    err "runner self-log (in-netns network state):"
    sed 's/^/      /' "$RUNNER_LOG" 2>/dev/null >&2 || true
  fi
else
  note_fail "runner never wrote a verdict"
  err "helper log tail:"; tail -n 18 "$WORKDIR/helper.log" 2>/dev/null | sed 's/^/      /' >&2
  err "runner self-log ($RUNNER_LOG):"
  if [ -s "$RUNNER_LOG" ]; then
    sed 's/^/      /' "$RUNNER_LOG" >&2
  else
    err "      (empty/absent — the runner never executed; likely a systemd-run/SELinux issue)"
  fi
  err "recent transient unit journal (run-*.service):"
  journalctl --no-pager --since '60 sec ago' 2>/dev/null \
    | grep -iE 'run-[0-9a-f]+\.service|portal-webview-runner|systemd-run' | tail -n 15 | sed 's/^/      /' >&2 || true
  err "SELinux denials in the last minute:"
  journalctl --no-pager --since '60 sec ago' 2>/dev/null \
    | grep -iE 'avc:|SELinux|denied' | tail -n 12 | sed 's/^/      /' >&2 \
    || echo "      (none / journal unavailable)" >&2
  err "SELinux mode: $(getenforce 2>/dev/null || echo unknown)"
fi

# --- TeardownCaptive + netns gone ---
if [ "$teardown_st" = "ok" ]; then
  ok "TeardownCaptive → ok"
else
  note_fail "TeardownCaptive failed: ${teardown_st:-unknown}"
fi
if ip netns list 2>/dev/null | grep -q "^${NETNS}\b"; then
  note_fail "netns '$NETNS' still present after teardown"
else
  ok "netns torn down"
fi

# --- MAC carry-through (separate assertion pass: assert_mac.py) ---
# After TeardownCaptive the kernel returns the PHY and NetworkManager
# re-associates by its saved profile. Wait for that BEFORE reading the host
# MAC: while the device is down NM can show the permanent address.
hdr "8. MAC carry-through (profile: $MAC_POLICY)"
MAC_ASSISTED=0
if ! wait_for 40 "NM to re-activate $CL_IFACE after handoff" \
     bash -c "nmcli -g GENERAL.STATE device show '$CL_IFACE' 2>/dev/null | grep -q '^100'"; then
  # Harness assist, logged: the real app never does this. It only matters if
  # autoconnect did not fire; a failed assist is still caught by the assertions.
  warn "NM did not re-activate $CL_IFACE on its own; trying 'nmcli connection up'"
  MAC_ASSISTED=1   # recorded in mac-after.json; assert_mac.py flags it
  nmcli connection up "$SSID" ifname "$CL_IFACE" >/dev/null 2>&1 || true
  wait_for 30 "NM to re-activate $CL_IFACE (assisted)" \
    bash -c "nmcli -g GENERAL.STATE device show '$CL_IFACE' 2>/dev/null | grep -q '^100'" || true
fi
# Give the AP a beat to list the (possibly new) station, then snapshot.
sleep 2
mac_snapshot 2>/dev/null | jq --argjson a "$MAC_ASSISTED" '. + {assisted:$a}' >"$WORKDIR/mac-after.json" 2>/dev/null \
  || echo "{\"assisted\": $MAC_ASSISTED}" >"$WORKDIR/mac-after.json"
if python3 "$HWSIM_DIR/assert_mac.py" --profile "$MAC_POLICY" \
     --before "$WORKDIR/mac-before.json" --verdict "$RUNNER_VERDICT" \
     --during "$WORKDIR/mac-during.txt" --after "$WORKDIR/mac-after.json" \
     >"$WORKDIR/mac-assert.log" 2>&1; then
  ok "MAC carry-through holds for profile '$MAC_POLICY'"
  sed 's/^/      /' "$WORKDIR/mac-assert.log" >&2
else
  note_fail "MAC carry-through FAILED for profile '$MAC_POLICY'"
  sed 's/^/      /' "$WORKDIR/mac-assert.log" >&2
fi

# ═════════════════════════════════════════════════════════════════════════
#  Verdict
# ═════════════════════════════════════════════════════════════════════════
hdr "result"
if [ "$PASS" -eq 1 ]; then
  ok "PASS — full privileged path + no-leak confinement proven on mac80211_hwsim"
  log "Update docs/ROADMAP.md P0.1/P0.2 + docs/BLOCKERS.md only after a real green run."
  EXIT_RC=0
else
  err "FAIL — see the notes above and $WORKDIR/*.log (kept if --keep)"
  EXIT_RC=1
fi
# Hand the exit code to the trap (cleanup preserves $?).
exit "$EXIT_RC"
