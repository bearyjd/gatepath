# Desktop netns isolation — feasibility, blockers, and atomic-distro deployment

This document records the findings from evaluating whether Gatepath desktop can
deliver Android-grade captive-portal isolation on an **immutable/atomic**
Fedora distribution (the concrete target is **Bazzite**), and how the
privileged network-namespace ("netns") helper should be deployed there.

It is a findings/design doc, not an implementation. The privileged path is now
validated end-to-end on a `mac80211_hwsim` virtual radio — see
[`BLOCKERS.md`](BLOCKERS.md) (BLOCKER-DESK-003 resolved). Remaining
physical-card confirmation is tracked there (#45). A complete native RPM is
implemented and build/install-tested in Fedora CI; the sysext supplies the helper
and runner wrapper with a separate host app/runtime requirement.

---

## 1. The mental model: netns is the single-host DisposableVM

The goal is the one you already get in Qubes OS: a **throwaway, isolated
compartment** that talks to the captive portal over the raw Wi-Fi link,
completes sign-in, and is then destroyed — so the rest of your stack keeps
running behind its VPN and encrypted DNS, and nothing leaks to the portal
operator.

Gatepath desktop implements that compartment as a **network namespace** rather
than a VM:

```
create netns "gatepath"
   → move the Wi-Fi interface into it
      → run the portal WebView *inside* the netns
         → user signs in (or 10-min timeout)
            → tear the netns down
               → you are back on the trusted/VPN host stack
```

Every socket the portal browser opens is kernel-confined to that namespace.
The VPN tunnel, encrypted DNS, and normal browsing live in the **host** netns
and are never visible to the portal. This is the direct analogue of Android's
`ConnectivityManager.bindProcessToNetwork()` (kernel-enforced binding), and the
same *shape* as a Qubes `netvm` + DisposableVM split — just at namespace weight
instead of VM weight.

The architecture for this already exists in the tree:

- `desktop/gatepath-netns-helper/` — privileged Rust D-Bus daemon
  (`SetupCaptive` → `LaunchPortal` → `TeardownCaptive`).
- `desktop/gatepath/netns_client.py`, `desktop_isolation.py` — the
  unprivileged orchestrator that drives it.
- `desktop/gatepath/window.py`, `app.py` — GTK wiring; falls back to the
  in-process WebView when the helper is absent (the Flatpak-only path).

Unit tests exercise privileged kernel operations through **fakes**
(`FakeNetnsOps`, `FakeSpawner`). The virtual-radio harness additionally executes
the real kernel/helper path; physical-card tests remain necessary for firmware
and real AP behavior.

---

## 2. Privilege reality: there is no fully unprivileged path to the guarantee

Moving the **physical Wi-Fi device** into *any* compartment — a netns, a
container, or a VM — requires `CAP_NET_ADMIN` in the **host (init) network
namespace**.

An *unprivileged user namespace* (`unshare --user --net`, rootless podman,
etc.) makes you "root" only **inside** the new namespace. It grants no
authority over host hardware, so it cannot move `wlan0` out of the host stack.
This is by kernel design and is not a packaging problem.

Qubes does not escape this either — it relocates the privilege into the
hypervisor/dom0, which PCI-passes the NIC to a `netvm`. On a single Linux host,
the equivalent of "dom0 owns the NIC" is **a small root helper that owns the
`CAP_NET_ADMIN` operation** — which is exactly what `gatepath-netns-helper` is.

There is a *best-effort* unprivileged fallback (a rootless user+net namespace
plus a userspace network stack such as `pasta`/`passt` or `slirp4netns`, pinned
to the Wi-Fi interface's **source address**). It can route on-link captive
traffic out of Wi-Fi without root, but it **cannot promise "no leakage"**: DNS
and any off-link portal traffic can still follow the VPN's default route.
Because no-leak is the entire point, this fallback does not satisfy the
requirement and is documented here only to record that it was considered and
rejected as the primary mechanism.

**Conclusion:** the privileged helper is unavoidable for the kernel-enforced
guarantee. The question is therefore *how to deploy that helper on an immutable
`/usr`*, not *whether to avoid it*.

---

## 3. The two evaluation blockers — now implemented

The evaluation surfaced two code-level blockers. Both are now **implemented**
(tracked as RESOLVED in [`BLOCKERS.md`](BLOCKERS.md)). The privileged exec
paths are now also **validated end-to-end on a `mac80211_hwsim` virtual radio**
(BLOCKER-DESK-003 resolved, `tests/e2e-hwsim/`). Physical-card confirmation
remains; package builds and Fedora RPM install smoke tests are implemented.

### 3a. Moving the Wi-Fi interface — fixed to move the whole PHY

`desktop/gatepath-netns-helper/src/netns.rs` previously moved the interface
with `ip link set dev <interface> netns <netns_name>`, which does **not** work
for Wi-Fi: a wireless netdev is bound to its `wiphy` (the PHY), so the kernel
refuses to move the netdev alone (`-EOPNOTSUPP`). `move_interface` now resolves
the owning PHY from sysfs (`/sys/class/net/<iface>/phy80211/name`) and moves the
**whole PHY**:

```
iw phy <phyN> set netns name <netns_name>     # NL80211_CMD_SET_WIPHY_NETNS
```

The validator (`validation.rs`) and the orchestration around it were always
fine; only the single privileged op needed correcting. The exact `iw` argv is
pinned by a unit test.

### 3b. Re-establishing connectivity inside the netns — implemented

Moving the PHY leaves the new netns with **no usable link** (NetworkManager
lives in the host netns and can no longer manage the moved PHY; the L2
association drops and the DHCP lease doesn't travel). The new
`connectivity.rs` module now, inside the gatepath netns:

- brings the loopback + Wi-Fi link up,
- runs `wpa_supplicant` to re-associate to the captive SSID (captured from
  NetworkManager **before** the move), and
- runs a DHCP client to reacquire an address + the gateway/portal route,

then tears all of that down with the session (the orchestrator drops the
session — stopping both processes — before destroying the netns). This adds
`iw`, `wpa_supplicant`, and a DHCP client to the helper's runtime dependency
set (the WebView launch adds `systemd-run` too — see §4). Only **open** captive
SSIDs are supported for now (see BLOCKERS.md).

> Implication for the parity table: 3a and 3b have **landed in code** and the
> privileged path is **validated end-to-end on a `mac80211_hwsim` virtual radio**
> (BLOCKER-DESK-003 resolved). Desktop "bind portal traffic to the Wi-Fi
> interface" is hwsim-validated, open networks only; physical-card confirmation
> is pending.

---

## 4. Deploying the helper on Bazzite (immutable `/usr`)

The helper's files are hardcoded to FHS paths under the read-only `/usr` tree:

| File | Hardcoded path |
|------|----------------|
| helper binary | `/usr/libexec/gatepath-netns-helper` (systemd `ExecStart`) |
| portal runner wrapper | `/usr/lib/gatepath/portal-webview-runner` (`spawn.rs:PORTAL_RUNNER_PATH`) |
| systemd unit | `/usr/lib/systemd/system/gatepath-netns-helper.service` |
| D-Bus system-service | `/usr/share/dbus-1/system-services/…` |
| D-Bus policy | `/usr/share/dbus-1/system.d/…` (or `/etc/dbus-1/system.d/…`) |
| polkit action | `/usr/share/polkit-1/actions/…` |

A second, easy-to-miss constraint: the portal runner is launched **on the host**
in its own transient `systemd-run` unit (DESK-003 C4) — systemd joins it to the
gatepath netns (`NetworkNamespacePath=`), drops it to your UID (`--uid`), and
relaxes `MemoryDenyWriteExecute` for the WebKit JIT on that unit alone while the
helper itself keeps W^X — running `python3 -m gatepath.portal_webview_runner`.
So the helper additionally requires **`systemd-run`** (a systemd recent enough
for `Type=exec` and `NetworkNamespacePath=`, which every target here already
ships). Because the transient unit inherits no session environment, the helper
forwards the user's display identifiers (`WAYLAND_DISPLAY`/`DISPLAY`/`XAUTHORITY`,
plus UID-derived `XDG_RUNTIME_DIR`/`DBUS_SESSION_BUS_ADDRESS`) to it via
`--setenv` (DESK-004). The unit's filesystem is read-only except `/tmp`,
`/run/user/<uid>`, `/dev`, the user's own cgroups, anything mounted later, and `/run/gatepath-portal-cache`: a
private tmpfs for caches, capped at 64 MiB and gone when the unit stops. A custom
runner must not expect to write anywhere else.
The `gatepath` Python package **and** host
GTK4/libadwaita/WebKitGTK + PyGObject must therefore be present on the host (they
are not reachable from inside the Flatpak sandbox), and the host graphical
session must be reachable from the helper. Any deployment option below must
account for that too.

There are three realistic ways to get these onto Bazzite. Flatpak and Distrobox
are **not** among them: both are sandboxed/containerized and cannot move the
host NIC or own a host system-D-Bus name.

### Option A — Layered RPM (`rpm-ostree install`)

The `gatepath-netns-helper` RPM now installs the complete native desktop app,
portal runner, and helper at their canonical `/usr` paths. The existing package
name is retained so older helper-only installations upgrade in place. Build it
with `desktop/gatepath-netns-helper/packaging/build-rpm.sh`, then install the
result with DNF on traditional Fedora or `rpm-ostree install` on atomic Fedora.
No separate pip installation or Flatpak is needed.

The RPM requires `python3-gobject`, `python3-dasbus`, GTK4, libadwaita,
`webkitgtk6.0`, NetworkManager, systemd, polkit, logrotate, `iproute`, `iw`,
`wpa_supplicant`, and `dhcp-client` (the helper's default `dhclient` provider).
WebKitGTK 6.0 is required because the app uses GTK4; the GTK3-based
WebKit2 4.1 package is not a substitute. The wireless tools and DHCP client are
required by the §3b connectivity bring-up; without them `SetupCaptive` fails.
CI builds and installs the RPM with optional dependencies disabled, then imports
the installed app/UI/runner and GTK/WebKit stack outside the source checkout.
The sysext remains helper-only and requires the host app/runtime separately.

**Pros**
- Canonical, conventional packaging; files land exactly where the code expects,
  so **no source changes** are needed.
- polkit/D-Bus/systemd discovery all "just work" (standard `/usr/share` paths).
- Clean install/remove/upgrade with familiar RPM tooling; can be signed.
- Best understood by anyone who later packages for plain Fedora/RHEL.

**Cons**
- Layering adds to **every** `rpm-ostree upgrade` and slows rebases; it is the
  approach uBlue/Bazzite explicitly discourage for general software.
- Requires a **reboot** to apply or remove.
- Can break or block updates across major Fedora bumps if a dependency moves.

### Option B — systemd system extension (`systemd-sysext`)

Ship a sysext image (a squashfs/dir under `/var/lib/extensions/`) that overlays
`/usr` at runtime, toggled with `systemd-sysext merge` / `unmerge`.

**Pros**
- Purpose-built for "add files to an immutable `/usr`" — and because sysext
  overlays `/usr`, the hardcoded paths work **unchanged, no source edits**.
- **No rpm-ostree layering**, so zero rebase friction; survives OS updates.
- Reversible at runtime (`unmerge`) and inspectable; no reboot strictly needed
  (a `systemd-sysext.service` re-merges on boot).
- With `extension-release` `ID=_any` (systemd ≥ v252, which Bazzite has), the
  image loads regardless of OS version — little/no regeneration on bumps.

**Cons**
- Less familiar; fewer users/operators know how to debug it.
- sysext covers `/usr` (+`/opt`) only, **not `/etc`** — fine here because all
  our files live under `/usr`, but it is a sharp edge to remember.
- `ID=_any` trades the OS-version safety check for convenience; you must
  re-verify the binary still runs after a major platform jump yourself.
- You build/maintain the image yourself (no distro package signing story).

### Option C — Writable-path installer (`/etc` + `/usr/local`)

An `install.sh` that drops the binary in `/usr/local/lib/gatepath/`, the unit
in `/etc/systemd/system/`, the D-Bus policy in `/etc/dbus-1/system.d/`, the
activation file in `/usr/local/share/dbus-1/system-services/`, and — because
polkit reads **actions** only from read-only `/usr/share` — a polkit
**rules.d** JS rule in `/etc/polkit-1/rules.d/` instead of a `.policy` action.

**Pros**
- Works **immediately**, no reboot, no rpm-ostree/sysext machinery.
- Easiest to iterate on during the 3a/3b development above.

**Cons**
- Requires a small packaging/source tweak: the systemd `ExecStart` and
  `spawn.rs:PORTAL_RUNNER_PATH` must point at the `/usr/local` locations.
- Uses a polkit `rules.d` workaround rather than a declared action (no
  description string / admin-keep defaults from a `.policy`).
- Least conventional; most prone to drifting out of sync or being clobbered;
  worst discoverability for anyone else.

### Recommendation

For a security daemon that holds `CAP_NET_ADMIN` and moves your NIC, **prefer
Option B (systemd-sysext) on Bazzite if the host already has the app and its
requirements**, and **Option A (layered RPM) otherwise**:

- Choose **sysext** if the host app/runtime is already installed and your priority is *avoiding rpm-ostree layering and
  rebase friction* — a very Bazzite-aligned priority. It keeps the hardcoded
  `/usr` paths working with no source changes, is reversible at runtime, and
  with `ID=_any` needs little maintenance across OS updates. This is the best
  day-to-day fit for an atomic host.
- Choose the **RPM** for one installation supplying the desktop app, runner,
  helper and required dependencies, and if you accept layering friction + a reboot. It
  is the right artifact to publish if Gatepath is ever packaged for plain
  Fedora, so the work is reusable.

> **The RPM spec now ships** at
> `desktop/gatepath-netns-helper/packaging/gatepath-netns-helper.spec` (Option A).
> It installs to the same canonical `/usr` paths as the sysext (no source edits)
> and adds the logrotate config natively into `/etc` (`%config(noreplace)`), with
> required networking/Python/GTK/WebKit runtime dependencies, and
> systemd/tmpfiles scriptlets for the D-Bus-activated unit. Build it with
> `packaging/build-rpm.sh`; for a real Fedora dist-git
> submission, regenerate crate `BuildRequires` with `rust2rpm` and switch to the
> `%cargo_*` macros (the shipped spec builds straight from the vendored
> `Cargo.lock` so it works from the repo without that tooling).

Use **Option C only for development iteration** while 3a/3b are being built —
not as the shipping mechanism.

The wiphy move + in-netns supplicant/DHCP are now built (§3) and
**hwsim-validated** (BLOCKER-DESK-003 resolved). The remaining gates before
claiming physical-hardware validation are: physical-card confirmation on a real
open captive network, including rendering and complete teardown (#45). Package
builds are implemented; Fedora RPM install/runtime smoke coverage does not
replace that network test.

### MAC address across the handoff: set NetworkManager to `stable`

The captive portal authorises the client MAC it saw when you signed in. The
helper moves the PHY into the netns without changing the netdev's address, so
the netns presents the MAC NetworkManager had already chosen; on teardown the
kernel returns the PHY and NetworkManager re-associates under its own saved
profile. If that profile uses `cloned-mac-address=random`, NetworkManager picks a
**new** address on that reconnect and the portal forgets the sign-in.

**Recommended:** use `stable` for Wi-Fi profiles. It gives a different MAC per
network (so it does not link you across venues) but the same MAC every time you
reconnect to the same network, which is what the handoff needs:

```bash
# one profile
nmcli connection modify "<profile>" 802-11-wireless.cloned-mac-address stable
# or every Wi-Fi profile, via /etc/NetworkManager/conf.d/00-wifi-mac.conf
#   [connection]
#   wifi.cloned-mac-address=stable
```

Expected behaviour per policy (NetworkManager's documented semantics; the
2026-12-04 hwsim run on NetworkManager 1.58.1 with virtual radios showed these
outcomes for all five policies (including a pre-setup read of the profile
policy by the app's code), but **no physical card and no other NetworkManager
version has been checked**; see `BLOCKERS.md`): `preserve`, `stable` and
`permanent` keep the same MAC across the handoff; `random` changes it. Gatepath never writes NetworkManager settings.
When the profile's own policy is `random` and the address changes, it shows a
warning after the session (see `SECURITY_MODEL.md`); a global
`wifi.cloned-mac-address` default is not read, so set the policy on the profile
itself. True per-connection randomisation
that survives the handoff is not provided.

---

## 5. Summary

- The netns design is the correct single-host analogue of your Qubes
  DisposableVM model, and it can run on Bazzite.
- A privileged helper is **unavoidable** for a no-leak guarantee; there is no
  fully unprivileged path (Qubes doesn't have one either — it just moves the
  privilege into dom0).
- The blocker was never the atomic distro. It was that the helper (a) moved
  Wi-Fi with the wrong kernel op and (b) never re-established connectivity
  inside the netns. **Both are now implemented** (the PHY move via `iw`, and an
  in-netns `wpa_supplicant` + DHCP bring-up); what remains is on-hardware
  validation (BLOCKER-DESK-003) and secured-network support. See
  [`BLOCKERS.md`](BLOCKERS.md).
- For packaging, **systemd-sysext** is the recommended primary on Bazzite, with
  a **layered RPM** as the conventional alternative; a writable-path installer
  is for dev only.

---

## 6. Building & installing the sysext (ROADMAP P2.1)

The helper ships as a **systemd-sysext** image — a squashfs that overlays a
read-only `/usr`. Every helper file lives under `/usr`, so the image merges with
**no source edits** and survives OS updates (it is re-merged on boot).

### Build

```bash
desktop/gatepath-netns-helper/packaging/build-sysext.sh
# → desktop/gatepath-netns-helper/dist/gatepath-netns-helper.raw
```

Requires `cargo` and `squashfs-tools` (`mksquashfs`). CI builds and uploads the
image on every desktop change (the `build-sysext` job in
`.github/workflows/desktop.yml`); `packaging/validate-sysext.sh <image>`
structurally checks the layout. The image contains (all root-owned):

| Path in image | Purpose |
|---|---|
| `usr/libexec/gatepath-netns-helper` | the privileged D-Bus daemon |
| `usr/lib/gatepath/portal-webview-runner` | netns portal-WebView launcher |
| `usr/lib/systemd/system/gatepath-netns-helper.service` | the unit |
| `usr/share/dbus-1/system.d/…conf` + `system-services/…service` | D-Bus policy + activation |
| `usr/share/polkit-1/actions/…policy` | PolicyKit actions |
| `usr/lib/tmpfiles.d/gatepath.conf` | pre-creates `/var/lib/gatepath`; copies the logrotate config into `/etc` |
| `usr/share/factory/etc/logrotate.d/gatepath-netns-helper` | audit-log rotation — factory-copied to `/etc` on `systemd-tmpfiles --create` (a sysext can't ship `/etc` directly) |
| `usr/lib/extension-release.d/extension-release.gatepath-netns-helper` | sysext metadata (`ID=_any`) |

`ID=_any` means the image merges on any distribution (systemd skips the OS
version match); it is x86-64-only.

### What the host must already have

The image holds only the helper. Without these on the host, isolated sign-in fails,
and Gatepath can open the page on the normal route without isolation:

- `iw`, `wpa_supplicant`, `iproute` and the ISC `dhclient` (`dhcp-client` on Fedora,
  which may not install it by default)
- The `gatepath` Python package, visible to `/usr/bin/python3`
- PyGObject, `dasbus` 1.7 or later, GTK 4, libadwaita and WebKitGTK 6.0
- NetworkManager, systemd and polkit

The RPM (Option A) declares all of these, so it is the simpler route unless the host
already has them. It is not a release download: build it with `packaging/build-rpm.sh`.

### Install (on the target box, as root)

```bash
install -Dm0644 gatepath-netns-helper.raw /var/lib/extensions/gatepath-netns-helper.raw
systemd-sysext merge          # overlay the files into /usr
systemctl daemon-reload       # pick up the new unit
systemd-tmpfiles --create     # create /var/lib/gatepath + install the logrotate config into /etc
systemctl reload dbus         # load the system-bus policy
# D-Bus activation starts the helper on the first SetupCaptive call; or pre-start:
#   systemctl start gatepath-netns-helper.service
```

Persist the merge across reboots with `systemctl enable systemd-sysext`.

When you close an isolated sign-in page, answer the second administrator prompt within
30 seconds. A late or cancelled answer can leave the computer without Wi-Fi until you
restart it ([known bug](BLOCKERS.md#open)).

Remove it, as root:

```bash
systemctl stop gatepath-netns-helper.service   # a running helper would outlive the unmerge
rm /var/lib/extensions/gatepath-netns-helper.raw
systemd-sysext refresh       # unmerge the files from /usr
systemctl daemon-reload      # forget the unit
systemctl reload dbus        # forget the bus policy and activation entry
```

`/var/lib/gatepath` (the audit log) and `/etc/logrotate.d/gatepath-netns-helper`
were created outside the image, so they stay after removal.

If install or sign-in misbehaves, see [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md)
— the preconditions checklist, the refusal-reason table, and
`packaging/collect-diagnostics.sh` for a support bundle.

> **What CI checks:** the `build-sysext` job runs `packaging/smoke-sysext.sh` on
> a GitHub-hosted Ubuntu runner: the install commands above, a D-Bus-activated
> helper start, a comparison of the live interface with
> `docs/netns_helper_dbus_contract.json`, then the removal commands.
> `packaging/prove-sysext-smoke-fails.sh` checks that broken images fail it.
>
> **Not covered:** an immutable/atomic distro (Bazzite, Fedora Atomic), SELinux
> enforcement, PolicyKit authorisation, any `SetupCaptive` call, and persistence
> across a reboot.
>
> Published images carry detached cosign provenance. Signing for verified-sysext
> remains future work.
> [Release artifact verification](RELEASING.md#4-verify-release-provenance-cosign)
