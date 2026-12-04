# Desktop: reach a captive portal while a host VPN is active

Status: DRAFT / proposal. Unimplemented. Scope: `desktop/` only, for a
separate future PR. Source: a read-only architect investigation, 2026-12-03.

## The problem

On Linux desktop with a host VPN active, the owner often cannot reach a
captive portal, with or without Gatepath.

Root cause, in code:

- **Detection is an unbound probe.** It is a plain `urllib` request
  (`desktop/gatepath/portal_monitor.py:271-283`) to
  `http://connectivity-check.ubuntu.com/` (`portal_probe.py:40`).
- **NetworkManager only triggers it.** The `StateChanged` handler ignores its
  state argument (`portal_monitor.py:205-211`, `249-251`; fallback poller
  `424-429`).
- **A full tunnel hides the portal.** The probe follows the VPN route. A kill
  switch or handshake-less tunnel makes the probe error, so it returns `None`.
  A working tunnel returns 204, so it also returns `None`. Either way
  `on_portal_detected` never fires and the netns helper is never reached.
- **The per-device signal is read too late.** `Ip4Connectivity == PORTAL` comes
  from `NMCaptiveInterfaceLookup` (`portal_monitor.py:301-367`), but only
  after detection (`window.py:361`).

Doc/code drift to fix as part of this work:

- `SECURITY_MODEL.md:482-484` claims detection works with the VPN up.
- `ARCHITECTURE.md:84` promises a non-dismissible VPN banner.
  `show_vpn_warning` is only called from diagnosis (`window.py:280-285`).
  `portal_launcher.py:76` -> `audit_log.py:99` records
  `vpn_warning_shown=bool(vpn_labels)` even when no banner was shown.

Two deployment shapes are affected differently:

| Shape | Behaviour today |
|---|---|
| Flatpak / no helper | `_try_build_isolation` returns `(None, None)` (`app.py:31-35`). The in-process WebView uses host routing and DNS (`window.py:342-348`), so the VPN or kill switch still applies. |
| Native + helper | The netns path escapes host VPN routes, nft rules and the resolved stub (`DESKTOP_NETNS_DEPLOYMENT.md:99-132`; per-netns `resolv.conf` at `netns.rs:265,322`; `spawn.rs:313`). It is never reached because detection never fires. |

## Hypotheses (unconfirmed)

- **H1: the helper gate rejects LIMITED.** `SetupCaptive` accepts only NM
  `PORTAL` and refuses `LIMITED` (`network_manager.rs:56,265`; `service.rs:234`).
  NM's own check runs in the host netns. A kill switch or VPN-forced DNS could
  make NM report `LIMITED` or `NONE`. That yields `NotCaptive` and a silent
  fallback to the in-process WebView (`window.py:380-392`).
- **H2: in-netns DNS depends on the DHCP client script.** Fedora and atomic
  images ship neither `dhclient` nor `udhcpc` (`connectivity.rs:240-241`).

New owner data (2026-12-03, desktop host, Tailscale up, no exit node):

- NM reported 4 (full) on the Wi-Fi device while not captive, so H1 is untested.
- `tailscale0` holds DNS `~.` plus `DefaultRoute`. All DNS goes via MagicDNS
  (`100.100.100.100`); the Wi-Fi DHCP DNS (`172.20.0.1`) is only a fallback.
- OpenSnitch is active. It queues every new outbound TCP SYN and UDP/53 reply
  to a userspace daemon, which could stall or deny the probe or the WebKit
  process. It sits in the host netns, so the netns path sidesteps it.
- firewalld rules have not been seen yet.
- Still needed: a capture taken WHILE captive (P0).

## Options (ranked)

1. **NM per-device `PORTAL` as the trigger, plus the plain check URL opened
   inside the netns in helper mode. RECOMMENDED.** Python-only. Works with
   wg-quick, OpenVPN, NM-VPN and Tailscale. No new privilege.
2. **Relax the helper gate to accept `LIMITED`**, confirm with an in-netns
   probe, and tear down if not captive. Only if H1 is confirmed.
3. **Flatpak / no-helper floor.** A blocking screen: "portal detected; VPN or
   kill switch will block it; install the helper or pause the VPN". This makes
   the existing warning true.
4. **Probe pinned to the Wi-Fi interface** via `SO_BINDTODEVICE`. Needs
   `CAP_NET_RAW`, so it is helper-side and not available in Flatpak.
5. **Resolver bypass for the portal window only** (captive-browser style).
   Needs a privileged socket outside the netns. Medium cost.
6. **`ip rule` / fwmark / cgroup exemption, or a kill-switch carve-out.
   REJECTED.** It breaks the "never touch VPN/routing" rule
   (`RATIONALE.md:89,130,202`) and is fragile per vendor.

Rootless user-netns + pasta stays rejected (`DESKTOP_NETNS_DEPLOYMENT.md:76-83`).

## Phases

### P0: owner diagnostics while captive (no code)

Run on the affected machine while actually captive, with the VPN up:

```bash
nmcli -g GENERAL.IP4-CONNECTIVITY device show <wifi-iface>
resolvectl query connectivity-check.ubuntu.com
curl -m8 http://connectivity-check.ubuntu.com/
journalctl -u opensnitchd
sudo nft list ruleset
```

Outcome decides whether H1 holds and whether OpenSnitch interferes.

### P1: unit tests (`desktop/tests/`, pytest)

- NM-driven detection with fake signals fires `on_portal_detected` when the
  probe errors and NM says `PORTAL` for the device.
- In helper mode the launcher passes the check URL to the netns WebView.
- The VPN banner and `vpn_warning_shown` agree: the audit field is true only
  if the banner was shown.
- Flatpak mode shows the blocking instruction screen (option 3).

### P2: `tests/e2e-docker`

- Add a dead `wg0` / dummy default route plus an nft drop. Assert detection
  still fires and the Flatpak-mode instruction screen appears.
- `privileged_path: skipped` stays expected here; confinement is not exercised.

### P3: `tests/e2e-hwsim` (root, bare metal)

- Host `wg0` default route plus kill-switch nft rules.
- Run with and without the global NM connectivity drop-in. This tests H1.
- Run with `--dhcp real`. This tests H2.
- Assert detection, the `SetupCaptive` result, that the portal loads inside the
  netns, and that the sentinel is unreachable.
- Today `run.sh:559-571` and `751-758` force the NM check and hand-write DNS,
  and there is no VPN, so both need extending.

### P4: real hardware

Owner's VPN client: Mullvad lockdown mode, Tailscale with an exit node.

## Risks

1. If H1 is true, option 1 alone is insufficient. Relaxing the gate (option 2)
   means the PHY moves on non-captive networks.
2. In-netns DNS on Fedora/atomic depends on a DHCP client that is not shipped
   (H2).
3. Vendor VPN clients may react to the Wi-Fi PHY vanishing from the host netns.
4. OpenSnitch or another local firewall may stall or deny the probe or WebKit
   process in the host netns, masking or mimicking the VPN failure.

## Open questions for the owner

- Which VPN, and is its kill switch on?
- Flatpak or native install?
- NetworkManager or systemd-networkd? (Owner: NM.)
- DNS stack? (Owner: systemd-resolved with Tailscale `~.`.)
- Which DHCP client is on the helper host?
- Open networks only, or WPA2/EAP too? Secured networks are `Unsupported` by
  design (`docs/BLOCKERS.md`).
