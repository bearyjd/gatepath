# Physical Wi-Fi card test checklist (netns helper)

A one-run checklist for validating the native desktop helper
(`gatepath-netns-helper`) on a **physical** Wi-Fi card. It exists to close the
open confirmation items in [`BLOCKERS.md`](BLOCKERS.md) under
BLOCKER-DESK-003 (tracked as [#45](https://github.com/bearyjd/gatepath/issues/45)).
The virtual-radio harness (`tests/e2e-hwsim/`) already passes on
`mac80211_hwsim`; this checklist covers what a virtual driver cannot show.

Nothing here changes any status claim. A result only matters once the
maintainer records it in `BLOCKERS.md` / `ROADMAP.md` after a real run.

Do **not** run `tests/e2e-hwsim/*.sh` for this test. Those scripts create
virtual radios and kill/clean host state; they are for the hwsim box, not for a
physical card.

---

## 1. Safety first

- **The helper takes the whole Wi-Fi radio away from the host for the
  session.** It moves the PHY (`iw phy <phyN> set netns name gatepath`) into the
  `gatepath` netns, so every interface on that radio disappears from the host
  until teardown. Run the first test from a machine with a **second way
  online** (Ethernet or a phone tether), or with physical access, so a wedged
  session cannot lock you out.
- **Open networks only.** Secured (WPA/WPA2/WPA3/EAP) captive networks are
  refused by design (`unsupported_security`). Use an open captive Wi-Fi.
- Do not run this on a card you cannot afford to lose until reboot. Nothing
  here is destructive, but a wedged session means no Wi-Fi until recovered.

### If the session wedges

Try these in order (see also [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md),
"Worked once, now `already_active`").

```bash
sudo systemctl restart gatepath-netns-helper   # normally tears down; if cleanup already hung, only stops the helper, after a delay
ip netns list                                   # still lists gatepath? continue:
sudo ip netns pids gatepath | xargs -r sudo kill
sudo ip netns del gatepath
```

Try the restart first: unless its cleanup has already hung, the helper handles SIGTERM
(`wait_for_shutdown` in `desktop/gatepath-netns-helper/src/bin/gatepath-netns-helper.rs`)
and calls `shutdown_teardown` (`src/service.rs:766`). `ip netns del` alone is not
enough while any process (wpa_supplicant, DHCP client, runner) is still inside the
netns: a netns lives until its last holder exits, and **the PHY returns to the
host only once the netns is actually gone**.

Then check the radio is back on the host:

```bash
ip netns list          # no 'gatepath'
iw dev                 # your wlan interface is listed again
ip -br link            # ... and appears here
nmcli device status
```

Also relevant: the helper is meant to tear down by itself if the app disappears from the
bus (name-watch), and 30 s after the portal process exits if no
`TeardownCaptive` arrives (`src/backstop.rs`). Both paths
can hang today ([BLOCKERS.md](BLOCKERS.md#open)), so expect these cases to fail until that
is fixed. Until then a hung session has no time limit; record what happened.

If the radio still does not return, reboot. The netns and its processes are not
persistent, and the helper does not write NetworkManager state (`docs/SECURITY_MODEL.md` l.814), so your saved
profiles are unchanged. (The repo documents the `ip netns del` recovery but does
not document post-reboot behaviour on a physical card; if you needed a reboot,
that is itself a result to report.)

`busctl call ... TeardownCaptive` exists (see `tests/e2e-hwsim/run.sh`), but
calling it from a shell other than the session owner is UNVERIFIED: the repo
does not document whether polkit/`sender_mismatch` allows it. Prefer the two
commands above.

---

## 2. Preflight: record the hardware

Record these before touching anything. Replace `wlan0` with your interface
(`nmcli device status`). The helper only accepts `wlan*` / `wlp*` / `wlx*` names
(`invalid_interface` otherwise).

```bash
IF=wlan0   # <-- set to your Wi-Fi interface
OUT=$HOME/gatepath-physical-env.txt
{
  echo "== kernel";  uname -r
  echo "== NetworkManager"; nmcli -v
  echo "== iw";      iw --version
  echo "== driver";  basename "$(readlink -f /sys/class/net/$IF/device/driver)"
  echo "== PCI network devices (-nnk shows vendor:device and kernel driver)"
  lspci -nnk | grep -i -A3 -E 'network|wireless|802\.11'
  echo "== USB devices (only relevant for USB/wlx cards)"
  lsusb
  echo "== iw phy (capabilities)"; iw phy
  echo "== iw dev"; iw dev
  echo "== firmware lines from this boot"
  journalctl -k -b --no-pager | grep -i -E 'iwlwifi|ath[0-9k]|mt76|mt79|rtw|rtl|brcm|firmware' | tail -n 40
} 2>&1 \
| sed -E 's/([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}/[mac]/g; s/wlx[0-9A-Fa-f]{12}/wlx[mac]/g; s/(ssid +).*/\1[redacted]/I' \
> "$OUT"
echo "wrote $OUT"
```

The `sed` masks colon-form MACs, `wlx<12 hex>` interface names (USB cards name
the interface after the MAC with no colons) and `iw dev` SSID lines. Checked on a
fake sample:

```
in:   Interface wlx00e04c68aabb | addr 00:e0:4c:68:aa:bb | ssid CoffeeShopFree | {"interface":"wlx00e04c68aabb"}
out:  Interface wlx[mac]        | addr [mac]              | ssid [redacted]    | {"interface":"wlx[mac]"}
```

**A `wlx*` interface name leaks the MAC** wherever it appears: `iw dev`, `ip`
output, the helper journal, and the helper audit log `interface` field. Run the
same masking (`... | sed -E 's/wlx[0-9A-Fa-f]{12}/wlx[mac]/g'`) over **every**
artifact in "What to send back" before sharing. **Read the file
before pasting it into #45**; `lsusb` and firmware logs can still contain
serial numbers or hostnames. A card's PCI/USB ID (`8086:xxxx`) is not a secret.

`journalctl -k` as a normal user can return nothing without membership of the
`systemd-journal` group (it prints no error); if the firmware section is empty,
rerun the script's `journalctl` line with `sudo`.

Also note the `iw` version explicitly: BLOCKERS lists "older `iw` may only
support `set netns <pid>`" as an open question. The helper uses the
`set netns name <netns>` form.

Optional but useful: the NM profile for the test network (so you know its MAC
policy before you start; see section 5), and whether this is a fresh profile.

---

## 3. Install

Use only what [`DESKTOP_NETNS_DEPLOYMENT.md`](DESKTOP_NETNS_DEPLOYMENT.md)
documents; read it rather than duplicating it here.

| Option | Where | Notes |
|---|---|---|
| Layered RPM (`rpm-ostree install`) | DEPLOYMENT section 4 Option A | Installs app, runner and helper in one package; needs a reboot. Build with `desktop/gatepath-netns-helper/packaging/build-rpm.sh`. |
| systemd-sysext | DEPLOYMENT sections 4 Option B and 6 | Helper only: the host also needs the `gatepath` app, GTK4/libadwaita/WebKitGTK 6.0 and PyGObject (see Option A's dependency list). Build with `packaging/build-sysext.sh`; install steps below. |

Sysext install, as root, copied from DEPLOYMENT section 6:

```bash
install -Dm0644 gatepath-netns-helper.raw /var/lib/extensions/gatepath-netns-helper.raw
systemd-sysext merge          # overlay the files into /usr
systemctl daemon-reload       # pick up the new unit
systemd-tmpfiles --create     # create /var/lib/gatepath + install the logrotate config into /etc
systemctl reload dbus         # load the system-bus policy
```

`collect-diagnostics.sh` lives only in a **source checkout**
(`desktop/gatepath-netns-helper/packaging/`); neither the RPM nor the sysext
ships it.

Before the run, confirm the preconditions table in
[`TROUBLESHOOTING.md`](TROUBLESHOOTING.md) ("Desktop: preconditions"), in
particular:

```bash
systemctl is-active NetworkManager
systemctl status gatepath-netns-helper --no-pager    # sysext: also `systemd-sysext status`
command -v iw wpa_supplicant ip systemd-run dhclient   # DHCP client: dhclient is the default provider
```

Record which install option you used. The RPM and sysext are not equivalent
(the sysext is unsigned; CI merge-tests it only on a GitHub-hosted Ubuntu runner,
not on an atomic distro; see DEPLOYMENT section 6).

---

## 4. The run

Start `journalctl` in a second terminal so it covers the whole session:

```bash
sudo journalctl -u gatepath-netns-helper -f --no-pager | tee ~/gatepath-helper-journal.txt
```

Baseline, **before** connecting:

```bash
nmcli -g connection.autoconnect connection show "<profile>"   # record: yes/no
```


```bash
ip netns list                 # expect no 'gatepath'
pgrep -a 'wpa_supplicant|dhclient|udhcpc'   # note what exists already (NetworkManager runs its own wpa_supplicant)
cat /sys/class/net/$IF/address   # keep this value locally; do not publish it (section 5)
```

1. Connect to the open captive Wi-Fi with NetworkManager (`nmcli device wifi connect "<ssid>"` or the desktop UI).
2. Confirm NM sees a portal: `nmcli -g GENERAL.IP4-CONNECTIVITY device show $IF` should print `portal` (same check as `tests/e2e-hwsim/run.sh:659`; `docs/TROUBLESHOOTING.md:61` uses the `IP4.CONNECTIVITY` spelling, try both).
3. Launch the app: `gatepath` (the RPM spec packages `%{_bindir}/gatepath`, `packaging/gatepath-netns-helper.spec:139`; from a source checkout, `cd desktop && python -m gatepath`).
   How the UI prompts for sign-in is UNVERIFIED in the repo docs for this flow: follow the app's prompt and note exactly what you clicked.
4. Authenticate the polkit prompt (the polkit policy `desktop/gatepath-netns-helper/data/com.ventouxlabs.Gatepath.NetNsHelper.policy` sets `auth_admin_keep`, lines 24-25; how often it re-prompts is as in `docs/TROUBLESHOOTING.md`).

### Step-by-step PASS criteria

While the portal window is open, in another terminal:

| # | Step | Command | PASS looks like |
|---|---|---|---|
| 1 | `iw` accepts the PHY move | journal + `sudo jq -c 'select(.action=="setup_captive")' /var/lib/gatepath/helper-audit.jsonl \| tail -n1` | `decision.kind` is `success`. No `kernel_error`. |
| 2 | PHY is in the netns, not the host | `ip netns list`; `iw dev` (host); `sudo ip -n gatepath -br link` | `gatepath` listed; the Wi-Fi interface is **absent** from host `iw dev` and **present** in the netns. |
| 3 | Name kept after move | same `ip -n gatepath -br link` | Same interface name as before (BLOCKERS: "no udev rename"). |
| 4 | In-netns association + DHCP | `sudo ip -n gatepath -br addr`; `sudo ip -n gatepath route` | An IPv4 address and a default route via the portal gateway. |
| 5 | Portal loads confined | the portal window; `sudo ip netns pids gatepath` | Page renders; the runner/`wpa_supplicant`/DHCP PIDs are listed. User audit log shows `"confinement":"confined"` (section below). |
| 6 | Sign-in works | complete the portal form | Portal reports success; the app detects it. |
| 7 | Teardown returns the radio | close/finish the session, then `ip netns list` | `gatepath` gone; interface back in host `iw dev`; NM reconnects **without** you running `nmcli connection up`. If the profile's `connection.autoconnect` was `no`, no reconnect is expected: that is not a helper failure, note it. |
| 8 | Real connectivity afterwards | `nmcli -g GENERAL.STATE device show $IF`; `nmcli -g GENERAL.IP4-CONNECTIVITY device show $IF` | state starts with `100` (the harness checks `^100`, `run.sh:1091`). The post-sign-in connectivity string is UNVERIFIED in the repo: record the exact output. |
| 9 | No stray privileged processes | see commands below | none of the items below remain. |

Step 4 doubles as the systemd hardening check (`AF_PACKET` present,
`IPAddressDeny` not set): if DHCP fails here and the journal shows the DHCP
client/`wpa_supplicant` exiting non-zero, record that as a hardening failure.
Whether the seccomp or address-family filter itself logged a denial is not
documented in the repo: UNVERIFIED how to grep for it; attach the full journal.

Step 5 also covers the transient-unit item (DESK-003 C4) and display plumbing
(DESK-004): a rendered window means `systemd-run` joined the netns, dropped to
your UID and the WebKit JIT ran. A blank or missing window with
`spawn_failed` or `invalid_display_env` in the audit log is a FAIL for that item.

### Teardown cleanliness (step 9)

```bash
ip netns list                                       # no 'gatepath'
sudo ip netns pids gatepath 2>&1 | head -n1         # expect an error: netns gone
pgrep -a 'dhclient|udhcpc'                          # none from the helper (compare with baseline)
pgrep -a wpa_supplicant                             # only NetworkManager's own, as in baseline
systemctl status gatepath-netns-helper --no-pager   # no leftover children in the CGroup tree
```

The helper may legitimately be idle but still running (D-Bus activation).
What must not remain is a netns, an in-netns `wpa_supplicant`, a DHCP client,
or the portal runner process.

### Artifacts to capture

```bash
sudo jq -c '.' /var/lib/gatepath/helper-audit.jsonl | tail -n 20   # helper log, root:gatepath 0640; no SSID/MAC
tail -n 20 "${XDG_DATA_HOME:-$HOME/.local/share}/gatepath/audit.jsonl"  # GUI log; contains SSID + gateway IP, redact
sudo journalctl -u gatepath-netns-helper --no-pager -b > ~/gatepath-helper-journal-full.txt
ip netns list
```

Optional, only from a source checkout, and **not** part of the default send-back:
`sudo desktop/gatepath-netns-helper/packaging/collect-diagnostics.sh --redact`.
It captures `nmcli -f DEVICE,TYPE,STATE,CONNECTION device status` (the CONNECTION
column is usually the SSID) and its filename contains your hostname
(`gatepath-diagnostics-<host>-<UTC>.tar.gz`); `--redact` scrubs neither. Unpack,
edit, and re-pack it yourself before sharing anything from it.

Audit log formats: [`AUDIT_LOG_SCHEMA.md`](AUDIT_LOG_SCHEMA.md) (user log) and
the helper-log notes in [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md). `--redact`
masks SSID, gateway IP, and portal domain fields in copied audit records.
Review and manually redact every artifact before sharing.
[Support bundle privacy](TROUBLESHOOTING.md#privacy)

---

## 5. MAC address across the handoff

Background: [`SECURITY_MODEL.md`](SECURITY_MODEL.md) ("Native netns helper: the
client MAC across the handoff") and the end of DEPLOYMENT section 4.

**See which policy the profile uses** (Stage 1 reads the profile's own
`assigned-mac-address`, not any global default):

```bash
nmcli -g 802-11-wireless.cloned-mac-address connection show "<profile>"
# empty => unset (NM's default applies; the app gives no warning even if that default randomises)
# otherwise: preserve | stable | permanent | random | a literal MAC (reported as 'explicit')
grep -rs cloned-mac-address /etc/NetworkManager /usr/lib/NetworkManager/conf.d   # global default, for context only
```

(The app itself reads `802-11-wireless.assigned-mac-address` over D-Bus,
because on D-Bus `cloned-mac-address` is the deprecated byte-array form
(`desktop/gatepath/mac_handoff.py`). Whether nmcli shows the same value under
both names on your NM version is UNVERIFIED; also try
`nmcli -g 802-11-wireless.assigned-mac-address connection show "<profile>"` and
note which one you used.)

Run the whole test once with the profile on `stable` (the recommended setting;
`nmcli connection modify "<profile>" 802-11-wireless.cloned-mac-address stable`
changes **your** profile, not Gatepath's behaviour, and the DEPLOYMENT doc
documents it). Optionally repeat on a profile with `permanent` or `random`.

**Compare three readings locally** (keep the values private; report only
same/different):

```bash
cat /sys/class/net/$IF/address            # before connecting / before launch
sudo ip -n gatepath -o link show          # during the session (look at link/ether)
cat /sys/class/net/$IF/address            # after teardown, once NM reconnects
```

Expected: `preserve`, `stable`, `permanent` unchanged; `random` changes on the
post-handoff reconnect and the app shows its warning banner (it only reads the
profile keyword, so a policy that is *unset* never warns). Physical drivers are
the unknown here.

**`mac_mismatch` refusal.** The helper reads the netdev MAC before the PHY
move, again inside the netns before link-up, and a third time after DHCP
succeeds. If any differ, or one is unreadable, it refuses `SetupCaptive` with
`mac_mismatch` and tears the half-built netns down (fail closed). It means the
driver or firmware rewrote or hid the address around the PHY move. That is a
**useful finding, not a bug in this checklist**: report the driver and card, the
`mac_preserved` / `mac_locally_administered` booleans from the helper audit
entry, and which of the two checks fired (pre-link-up vs post-DHCP; UNVERIFIED
whether the audit entry distinguishes them, so attach the journal). The app
falls back to the in-process WebView; confirm the radio came back.

**Stage 2 (MAC pin) must NOT be tested.** It exists in the source tree but no
app code path reaches it and its setting defaults to off. Do not enable it or
try to reach it. It would write in-memory NetworkManager state and is
explicitly unverified.

The in-netns `wpa_supplicant` config contains `mac_addr=0`. Its effect is
unconfirmed (BLOCKERS). If you see a MAC change between "during" and after
DHCP, mention it; `mac_mismatch` will likely have fired already.

---

## 6. Results template

Copy into issue #45, one row per step per card. Do not paste real SSIDs, BSSIDs
or MACs.

| Field | Value |
|---|---|
| Card (vendor:device from `lspci -nnk`/`lsusb`) | |
| Driver (+ firmware version if known) | |
| Kernel (`uname -r`) | |
| NetworkManager (`nmcli -v`) | |
| iw (`iw --version`) | |
| Distro / install option (RPM or sysext) | |
| NM profile MAC policy | |
| Network type | open captive, venue type only |

| Step | Result (PASS / FAIL / SKIP) | Notes |
|---|---|---|
| 1 `iw phy set netns name` accepted | | |
| 2 PHY in netns, absent from host | | |
| 3 Interface name kept | | |
| 4 DHCP completed in netns (hardening OK) | | |
| 5 Portal renders confined (transient unit + display) | | |
| 6 Sign-in works | | |
| 7 Radio back, NM reconnects unassisted | | |
| 8 Connectivity afterwards | | |
| 9 No leftover netns/processes | | |
| MAC same before / during / after | | |
| `mac_mismatch` seen? | | |

### What to send back

- The filled-in table above.
- `~/gatepath-physical-env.txt` (after review).
- The helper journal for the session (`journalctl -u gatepath-netns-helper`).
- The helper audit entries for the run (`jq` output above), after the `wlx` mask.
- Optionally, if anything failed and only after you reviewed and edited it, the
  `collect-diagnostics.sh` bundle (see the leaks named in section 4).
- Any manual recovery you needed (which command, how long the session sat
  wedged, whether a reboot was required).
- The exact time from closing the portal to NM reconnecting.

### What a pass would and would NOT prove

A pass on one card would show that, **for that card/driver/firmware, that
kernel and NM version, on one open captive network**, the whole-PHY move,
in-netns association + DHCP, the confined portal WebView, and teardown work,
and that the MAC carried through for the profile policy you tested.

It would **not** prove: other cards or drivers (iwlwifi, Atheros, MediaTek,
Realtek each need their own run), secured networks (unsupported by design),
other NM or `iw` versions, the no-leak property on a real venue (the leak
sentinel check lives only in the hwsim harness; this checklist does not test
it), that Stage 2 works (not tested), or global-default MAC randomisation (not
read by the app). The maintainer decides what to change in `BLOCKERS.md` and
`ROADMAP.md`, after reviewing the evidence.
