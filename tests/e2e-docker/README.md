# Gatepath end-to-end harness (Docker)

A two-container podman-compose stack that simulates a hotel/airport captive
WiFi well enough to exercise the desktop Gatepath flow end-to-end — including
the privileged Rust netns helper crate.

```
            ┌─────────────────────────┐         ┌──────────────────────────┐
            │   captive-gateway       │         │   gatepath-client        │
            │   (Alpine)              │         │   (Fedora 41)            │
            │                         │         │                          │
   :80      │  nginx default_server   │         │  Xvfb :99                │
   :53/53/67│  dnsmasq wildcard A     │  ◀───▶  │  dbus-daemon (system)    │
            │  mockportal :18080      │ captive │  polkitd                 │
            │                         │  _net   │  python-dbusmock NM      │
            │  → /portal, /login,     │         │  desktop Python pkg      │
            │    /reset, /log         │         │  gatepath-netns-helper   │
            │  → any path = 302 to    │         │   (Rust, system D-Bus)   │
            │    mockportal/204 path  │         │                          │
            └─────────────────────────┘         └──────────────────────────┘
```

## Substrate: veth vs. a real Wi-Fi PHY

This harness's "wlan0" is a **veth** masquerading as a wireless device. That
exercises everything up to — but not including — the privileged path the current
helper takes:

- **DESK-001** moves the whole Wi-Fi **PHY** (`iw phy <phyN> set netns`, resolved
  from `/sys/class/net/wlan0/phy80211`). A veth has no PHY.
- **DESK-002** runs `wpa_supplicant` + a one-shot DHCP client **inside** the
  netns. A veth can't associate (the harness ships test-double stubs for those
  clients + an open-AP dbusmock so the orchestration still runs).

So on a veth the scenario records an explicit `privileged_path: skipped` and
exits 0 after the orchestration up to the PHY move. The full privileged path —
PHY move, in-netns connectivity, the WebView spawn, and the **no-leak
confinement check** — needs a real Wi-Fi radio (`mac80211_hwsim` / hardware),
tracked as ROADMAP P0.1/P0.2. The *same* scenario runs the full path unchanged
on that substrate.

A third container, **trusted-sentinel**, sits on a separate `trusted_net` (the
user's "other"/VPN side). The no-leak check asserts the sentinel is reachable
from the client's host netns but **NOT** from inside the gatepath netns — i.e.
portal traffic can't escape the captive compartment.

## What this does and doesn't cover

**Covered on the veth substrate (and in CI — `desktop-e2e.yml`):**
- Captive detection (`portal_probe.probe`) against a real HTTP intercept.
- NetworkManager captive lookup **and** the helper's DESK-002/003 AP-state query
  (`Device.Wireless` → AccessPoint security flags) against a python-dbusmock NM.
- D-Bus activation of the Rust helper + PolicyKit auth (test override → YES).
- `ip netns add gatepath` (real).
- **No-leak sentinel baseline:** the `trusted_net` sentinel is reachable from the
  client's host netns (proving the later in-netns confinement check is meaningful).
- Helper JSONL audit-log writes; off-domain **confinement** — the portal HTML
  embeds `evil-tracker.example.com` + an external link, and the assertion
  requires those Host headers to reach the captive gateway. That is the pass:
  off-domain traffic is allowed and counted by design, and the claim is that it
  stays on the captive side rather than reaching the trusted network. The
  assertion fails if the page loaded and *no* off-domain request arrived —
  the signature of refusing it again (#119, #120).

**Needs a real Wi-Fi PHY (skipped on veth; runs on `mac80211_hwsim`/hardware):**
- The PHY move, in-netns `wpa_supplicant`/DHCP, the WebView spawn (`systemd-run`),
  and the **no-leak confinement gate** (the in-netns sentinel probe must FAIL to
  reach `trusted_net` — proving portal traffic can't leak out).

**Out of scope:**
- Android — emulator harness (`tests/e2e-android`), not Docker.
- TLS-intercepting captives. Gatepath's probe is HTTP-only by design.

## Scenario `vpn-trigger`: NM `PORTAL` behind a VPN (#234, #238)

```
./run-e2e.sh --scenario vpn-trigger
```

Same images and stack. The client runs `client/run-vpn-trigger.py` as root.
It runs the **real desktop app** (`python -m gatepath --log-level INFO`, as
`tester`, with the real helper) three times, each with a fresh app process.
Every phase uses the same substrate:
- A blackhole route to `172.30.0.2/32` makes the app's HTTP probe fail, as it
  does behind a full-tunnel VPN or kill switch.
- The mock NM (`client/dbusmock_nm.py`) advertises the manager's
  `StateChanged` in its introspection, like real NM. The app therefore takes
  its event-driven path, and the assertions require it. Stock python-dbusmock
  lists no signals there, so the app used to fall back to polling. Polling
  finds a PORTAL reading on its own, which hid which signal woke the app.

| Phase | VPN link (`tun0`, a name-only veth) | NM trigger | Expected |
|---|---|---|---|
| `offer` | yes | device `Ip4Connectivity` NONE→PORTAL, **manager silent** | consent banner shown; nothing engaged until the click; the "Open" click (AT-SPI) asks the helper once, which refuses (no `phy80211` on a veth); refusal banner; no in-process fallback; one decline counted |
| `no-vpn` | no | PORTAL (device + manager signal) | no offer, and NM is never asked (VPN-gated) |
| `full-under-vpn` | yes | FULL (device + manager signal) | no offer, although NM was asked |

The `offer` trigger has the shape of a real capture (#238):
- The Wi-Fi device starts at `Ip4Connectivity` NONE (1), so the app's start-up
  check finds nothing.
- The device alone then emits `org.freedesktop.DBus.Properties.PropertiesChanged`
  (interface `org.freedesktop.NetworkManager.Device`):
  `{State: 100}`, `{ActiveConnection: …}`, `{Ip4Connectivity: 1}`, then
  `{Ip4Connectivity: 2}`.
- The manager stays at State 60 / Connectivity 3 and emits no `StateChanged`
  (`dbusmock_nm.py trigger N --signals device`). The other mode,
  `--signals manager`, adds a manager `StateChanged` and is used by the
  negative phases so any wake-up path fires.
- Every signal comes from the owner of `org.freedesktop.NetworkManager`, which
  is what the app's device subscription is pinned to.
- `dbus-monitor` captures the phase's NM signals with their senders.
  `offer.trigger_shape` checks the following: a device-only PORTAL from the
  name owner, no manager `StateChanged`, and no offer before the signal.

`offer.shown` also requires the offer within 8 s of the device signal. That is
below half the app's 20 s safety re-read interval (drift-guarded), so only the
direct device-signal wake can satisfy it. The re-read alone reaches the offer
about 20 s later.

Regression proof: with this trigger, the app code from before #238 (manager
`StateChanged` only) never re-checks. That run fails on `offer.shown`, while
the #238 code passes.

The click goes through the **accessibility bus** (`client/atspi_probe.py`).
It activates the banner button the way a screen reader does, so the app has
no test hook. The scenario asserts nothing.
`driver/vpn_trigger_assertions.py` judges the pulled artifacts in
`artifacts/vpn-trigger/<phase>/`. These are the app log (before and after the
click), the helper's audit log, `ps`, AT-SPI dumps (SHOWING state of the
banner's label and button, not its always-present container), the mock NM's
call log and `dbus-monitor`. Each negative check is paired with a premise
check. For example, the probe really ran and failed, and NM was or was not
asked. "Nothing happened" therefore cannot pass as "the guard held".

**What it proves**
- Inside a mocked NM, the app wakes on a manager-silent, device-level `PORTAL`
  reading and shows the consent banner.
- The NM trigger offers only behind a VPN and only on `PORTAL`.
- The offer is a visible banner, and neither the helper nor a portal
  process is touched before consent.
- The click is automated through AT-SPI. The accepted offer engages the helper
  for the offered interface, and on a veth the helper refuses.
- A helper refusal shows the refusal banner instead of loading the portal in
  process, and it counts as exactly one decline.

**What it does NOT prove**
- It does not show that real NetworkManager reports `PORTAL` under a real VPN,
  or emits these signals in this order. The mock answers what it is told, in
  the shape of one capture. Hypothesis H1 (`docs/SECURITY_MODEL.md`) remains
  unvalidated and needs a real VPN client on real hardware.
- It does not test the sender pin against a spoofing process. The pin only
  has to *match* here; enforcement is GLib's job (≥ 2.80.1).
- The blackhole route stands in for a VPN's routing. `tun0` carries no
  traffic.
- On this veth substrate the accepted path ends at the helper's refusal. The
  isolated window opening after consent needs a real PHY (`tests/e2e-hwsim/`).
- It does not test the 120 s expiry, the budget cap, the cooldowns or the
  bounded safety re-read. The unit tests cover those (`desktop/tests/test_nm_*`).

## Quick start

```
cd tests/e2e-docker
./run-e2e.sh                          # baseline scenario
./run-e2e.sh --scenario vpn-trigger   # NM-trigger scenario (above)
```

The script:
1. cleans `./artifacts/`
2. `podman-compose build`
3. `podman-compose up` — the client runs the scenario, exits with its rc
4. snapshots the gateway's `/log` (request journal) into artifacts
5. tears the stack down
6. runs `driver/assertions.py` to validate everything

Exit code is `0` only if the scenario AND every host-side assertion pass.

## Artifacts

After a run, `./artifacts/` contains:
- `scenario-report.json` — every step's outcome from `run-scenario.py`
- `helper-audit.jsonl` — the Rust helper's audit log
- `gateway-log.json` — every request mockportal received
- `scenario-screenshot.png` — Xvfb screen capture (scrot) of whatever the WebView rendered

## Interactive debugging

```
# Bring up the stack with the client idling instead of running the scenario:
podman-compose run --rm gatepath-client wait

# In another terminal:
podman exec -it gatepath-e2e-client bash
# inside the container — every fixture is up; you can poke at things:
runuser -u tester -- python3 -c "from gatepath.netns_client import NetnsClient; ..."
```

## File map

```
tests/e2e-docker/
├── compose.yml             # podman-compose stack definition
├── run-e2e.sh              # host-side orchestrator
├── README.md
├── gateway/
│   ├── Dockerfile          # Alpine + dnsmasq + nginx + mockportal
│   ├── dnsmasq.conf        # wildcard A → 172.30.0.2 + DHCP range
│   ├── nginx.conf          # listen :80 default_server, intercept-all
│   └── entrypoint.sh
├── client/
│   ├── Dockerfile          # Fedora 41 + GTK4/WebKit + Rust helper build
│   ├── entrypoint.sh       # rename iface, dbus/polkit/dbusmock/Xvfb fixtures
│   ├── dbusmock_nm.py      # python-dbusmock seeding wlan0 + PORTAL
│   ├── dbusmock-nm.conf    # system-bus policy: root can own NM name
│   ├── polkit-test.rules   # auto-YES for both helper actions
│   ├── portal-webview-runner.test  # test wrapper: static IP, then python runner
│   ├── run-scenario.py     # the baseline E2E scenario
│   ├── run-vpn-trigger.py  # the vpn-trigger scenario (real app, 3 phases)
│   └── atspi_probe.py      # AT-SPI tree dump + "Open" click (as tester)
└── driver/
    ├── assertions.py       # host-side cross-artefact validation (dispatches on scenario)
    └── vpn_trigger_assertions.py  # the vpn-trigger checks
```

## Tuning knobs

Environment variables read by the components:

| Var                                  | Default                                  | Where     |
|--------------------------------------|------------------------------------------|-----------|
| `PORTAL_COMPLETE_AFTER`              | 1                                        | gateway   |
| `GATEPATH_PROBE_URL`                 | `http://connectivity-check.ubuntu.com/`  | scenario  |
| `GATEPATH_WEBVIEW_DWELL_SECONDS`     | 6                                        | scenario  |

## Known friction

- **Rust build is the long pole** — first run pulls down zbus + nix + the
  full dependency graph and compiles them. Expect 5–15 min on a cold cache.
  The Dockerfile pre-builds an empty `src/main.rs` first so the dep cache
  layer survives source changes.
- **Rootless podman + setns** — works on host kernels ≥ 5.11 (user-namespace
  unshare relaxed). Older kernels may need `--privileged` instead of the
  current `cap_add: [NET_ADMIN, SYS_ADMIN, NET_RAW] + seccomp=unconfined`.
- **No real WiFi** — the moved interface here is a veth pair masquerading as
  `wlan0`. Real production would have a `wlan0` from a hardware driver.
  The helper doesn't care about iface backing as long as `ip link set …
  netns …` succeeds and dbusmock reports it as captive.
