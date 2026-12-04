# `tests/e2e-hwsim` — virtual-radio validation harness (ROADMAP P0.2)

This harness runs the **real** privileged `gatepath-netns-helper` through the
full desktop isolation path — **PHY move → in-netns `wpa_supplicant` → DHCP →
transient-unit runner spawn → teardown** — on two **`mac80211_hwsim`** virtual
radios, with **no real captive Wi-Fi**, and proves the core invariant the
product exists for:

> **No-leak:** a sentinel on the user's *trusted* network is reachable from the
> host but **must not** be reachable from inside the `gatepath` netns.

It is the software path to closing **BLOCKER-DESK-003 / [#45]** without physical
hardware, and it flips the `tests/e2e-docker` confinement gate from
`skipped` → `proven` (a veth has no PHY/radio for the privileged path; a virtual
radio does). See `docs/ROADMAP.md` P0.1 / P0.2 and `.claude/PRPs/handoff.md`.

[#45]: https://github.com/bearyjd/gatepath/issues/45

For a **physical** card (this harness is virtual-radio only), see
[`docs/PHYSICAL_CARD_TEST.md`](../../docs/PHYSICAL_CARD_TEST.md).

> **Honest-framing rule:** until this harness runs green on a box, the desktop
> isolation path stays "implemented, pending real-hardware validation, open
> networks only." Update `docs/ROADMAP.md` / `docs/BLOCKERS.md` / `README` only
> **after** a real green run.

---

## Requirements

Run `preflight.sh` first — it reports exactly what's present and proves the
crux PHY move actually works on your box:

```bash
sudo bash tests/e2e-hwsim/preflight.sh    # read-mostly; safe, self-cleaning
```

The three must-haves are `hwsim_module=yes`, `hwsim_load=yes`, `phy_move=yes`.

Beyond those the harness needs (all checked at startup): `iw`,
`wpa_supplicant`, `dnsmasq`, `nmcli` (**NetworkManager active**), `ip`,
`python3`, `busctl`, `curl`, and a Rust toolchain to build the helper
(`build-helper.sh` bootstraps `rustup` into `~/.cargo` if needed).

It is designed for an **immutable, read-only-`/usr`** host (Bazzite /
Silverblue): everything installs under writable `/var/lib`, `/etc`, `/run`, and
`$HOME`. It **cannot** run in a container or the Claude sandbox (no netns /
module privilege).

---

## Running it

```bash
# 1. Build the helper as your NORMAL user (toolchain lives in ~/.cargo):
bash tests/e2e-hwsim/build-helper.sh

# 2. Run the harness as root:
sudo bash tests/e2e-hwsim/run.sh                 # default: --dhcp static, headless
```

Flags:

| Flag | Default | Meaning |
|------|---------|---------|
| `--dhcp static\|real` | `static` | In-netns DHCP. `static` pins the lease and exercises the helper's real DHCP-exec path without an on-wire exchange (same fidelity as the docker e2e). `real` does a genuine DISCOVER/OFFER over the hwsim link (needs `busybox`/`udhcpc`). |
| `--mac-policy P` | `default` | NetworkManager `802-11-wireless.cloned-mac-address` for the client profile (`default` leaves it unset; or `preserve`, `stable`, `permanent`, `random`). Records MAC evidence before the move, during the session and after handoff, then runs `assert_mac.py`. Run once per value for the matrix (below). |
| `--webview` | off | Install the marker so the runner execs the real WebKit WebView. Needs a graphical session + the `gatepath` package importable; **headless is all the no-leak gate needs**. |
| `--keep` | off | Skip teardown so you can inspect radios/netns/logs. Clean up later with `--teardown-only`. |
| `--teardown-only` | — | Run only cleanup for a previous (possibly crashed) run. |
| `--help` | — | Usage. |

**MAC matrix (all five profiles passed on 2026-12-04 at `1da3d14`: virtual radios, NM 1.58.1, no physical card):**

```bash
for p in preserve stable permanent random; do sudo bash tests/e2e-hwsim/run.sh --mac-policy "$p"; done
```

That loop is four profiles; the fifth, `default` (profile left unset), is the
plain no-flag run `sudo bash tests/e2e-hwsim/run.sh`, so the full matrix is five
runs. Note the harness reads NetworkManager as **root**, whereas the app is
expected to read as the user session (not exercised by the harness): profiles
with `connection.permissions` restricted to another user are not covered.

`run.sh` only collects artifacts (host sysfs MAC, the in-netns MAC the runner
writes as `netns_mac` in its verdict, and the AP's `iw station dump` before /
during / after); the separate pass `assert_mac.py` judges them. It asserts the
MAC is equal before the move, inside the netns and after handoff for
`default`/`preserve`/`stable`/`permanent`; for `random` it asserts the
post-handoff MAC differs and that the app's own `gatepath.mac_handoff` check
would raise its warning. The gateway view is the AP station list (L2), not the
mock portal's HTTP log, which carries no MAC. If NetworkManager does not
re-activate the device after teardown, `run.sh` runs `nmcli connection up` as a
harness-only help (the real app never does), records `assisted=1` in
`mac-after.json`, and `assert_mac.py` fails `reconnect_was_autonomous` for it. The decision logic is unit-tested
in `desktop/tests/test_hwsim_mac_assertions.py`; the privileged run itself needs
root bare metal; the owner ran it (see `docs/BLOCKERS.md`). `record_policy.py`
is run by `run.sh` before SetupCaptive and stores the policy the app's own
`gatepath.mac_handoff` NetworkManager read returns; `assert_mac.py` requires it
to match the profile and feeds it (not `--mac-policy`) to the warning decision.
That run included this step: the recorded policy matched the configured one
for all five profiles. Scope: `record_policy.py` calls
`NMDeviceMacSource.cloned_mac_policy` once, BEFORE SetupCaptive, with the device
activated, as root on the system bus; it does not prove the app's post-teardown
read or that the policy was unchanged at that later point. `assert_mac.py` feeds
the app's `evaluate_handoff` function MACs the harness read; the GTK banner and
`window.py` wiring are not exercised. It says nothing about physical drivers.

**Why static DHCP is the default:** the helper *waits on* the DHCP client and
fails `SetupCaptive` if it returns non-zero, so a flaky real-DHCP provision
would block the very confinement proof we want. Static still runs the helper's
real DHCP-exec code path; only the on-wire exchange is faked.

---

## What it stands up

```
 host netns                                     gatepath netns (throwaway)
 ┌───────────────────────────────────────┐      ┌──────────────────────────────┐
 │ gpap0   192.168.77.1                  │      │ wlangp0  192.168.77.50       │
 │   open AP (wpa_supplicant)            │      │   (helper moved this PHY     │
 │   dnsmasq DHCP/DNS  (→ .1)            │      │    into the netns)           │
 │   mockportal  192.168.77.1            │      │                              │
 │                                       │      │ runner probes from inside:   │
 │ gpsen0  10.123.0.1                    │      │   portal    → MUST reach     │
 │   "trusted-net" sentinel              │      │   sentinel  → MUST NOT reach │
 └───────────────────────────────────────┘      └──────────────────────────────┘
  reachable from the host
                                                netns has only the captive link;
                                                no route to the sentinel (confined)
```

`run.sh` then drives the helper over the **real system bus** with `busctl`:
`SetupCaptive("wlangp0")` → `LaunchPortal(...)` → reads the runner's verdict →
`TeardownCaptive()`, asserting at each step. The runner
(`portal-webview-runner.hwsim`, installed at the helper's compile-time
`PORTAL_RUNNER_PATH`) is what runs *inside* the netns and writes the no-leak
verdict to `/tmp/gatepath-hwsim-runner.json`.

---

## What it proves vs. defers

**Proven on a green run:**
- The real DESK-001 PHY move into a throwaway netns.
- DESK-002 in-netns re-association (`wpa_supplicant`) + DHCP exec.
- DESK-003 C4 transient-unit (`systemd-run`) runner spawn joining the netns.
- **The no-leak invariant**: the netns reaches the captive portal but **cannot**
  reach the trusted-net sentinel.
- Helper teardown returns the system to a clean state.

**Deferred / not covered here:**
- **Secured networks** (WPA2-PSK/EAP) — intentional limit; open networks only.
- **Real WebKit rendering** under `--webview` needs a desktop session and the
  `gatepath` package importable in the transient unit's clean env; the headless
  path (default) proves confinement without it.
- **The caller-UID/desktop wrinkle:** here the D-Bus caller is **root**, so the
  helper runs the runner as root in the netns (fine headless). A real desktop
  launches it as the session user; that path is exercised by the GUI, not here.
- **CI:** not wired in yet — needs a runner that can load `mac80211_hwsim`.

---

## Safety & side effects

The harness is careful (`trap cleanup EXIT`, unconditional, idempotent) but it
**does touch system state** for the duration of a run, all restored on exit:

- Loads `mac80211_hwsim` (only unloaded on exit **if this run loaded it**).
- Creates two virtual radios renamed `gpap0`/`wlangp0` and a dummy `gpsen0`; it
  **never touches a real `phy0`** (it claims only freshly-created hwsim phys).
- Creates the `gatepath` netns (the helper owns this).
- Installs, then removes on teardown:
  - `/etc/dbus-1/system.d/com.ventouxlabs.Gatepath.NetNsHelper.conf` (+ `ReloadConfig`)
  - `/etc/polkit-1/rules.d/49-gatepath-hwsim.rules` (auto-allows the helper
    actions — **test box only**, never ship this)
  - an nftables `forward` drop on `gpap0` (belt for the confinement proof)
- **NetworkManager connectivity check (global, brief):** to make NM flag the
  client `PORTAL` (the helper's `is_captive` gate), it drops in
  `/etc/NetworkManager/conf.d/99-gatepath-hwsim-connectivity.conf` pointing the
  check at `http://192.168.77.1/generate_204`. While present, **other
  interfaces may briefly report captive/limited connectivity.** It is removed
  immediately after `SetupCaptive` and again in cleanup.
- Leaves `/var/lib/gatepath/helper-audit.jsonl` in place for inspection.

If a run crashes, re-run with `sudo bash tests/e2e-hwsim/run.sh --teardown-only`.

It picks unused-looking ranges (`192.168.77.0/24`, `10.123.0.0/24`); if those
collide with something real on your box, edit `lib.sh`.

---

## Troubleshooting

Logs land under `/tmp/gatepath-hwsim.XXXXXX/` (kept with `--keep`):
`helper.log`, `wpa-ap.log`, `dnsmasq.log`, `mockportal.log`, `sentinel.log`,
`nmcli-connect.log`, and the `*.err` files from each D-Bus call.

- **`SetupCaptive refused: …NotCaptive`** — NM never flagged `wlangp0` as
  `PORTAL`. Check `nmcli -g GENERAL.CONNECTIVITY device show wlangp0`. The client
  must be associated to `GatepathHwsim` and NM's connectivity poll must have run
  (interval 5s). Confirm the portal answers: `curl http://192.168.77.1/generate_204`
  should `302`.
- **Helper never claims the bus name** — see `helper.log`. Common causes: the
  D-Bus `.conf` not reloaded, PolicyKit/NetworkManager not reachable, or the
  runner missing at `PORTAL_RUNNER_PATH` (the helper refuses to start without
  it). The helper and `build-helper.sh` must agree on `RUNNER_INSTALL_PATH`
  (`lib.sh`) — if you change it, rebuild.
- **Client won't associate** — the two hwsim radios must share a channel
  (both on 2412/ch1 here); confirm `iw reg set US` succeeded and check
  `wpa-ap.log`.
- **`LEAK` reported** — the netns reached the sentinel. If your host has
  `ip_forward=1` and no `nft`/`iptables` was available to install the forward
  block, the AP gateway may be routing the netns onward; install `nftables`.

## Running in CI (self-hosted runner)

This harness needs a **real kernel with `mac80211_hwsim`** plus host-level netns +
module privilege. **GitHub-hosted runners can't do it** — their Azure cloud kernel
ships no `mac80211_hwsim` (`modinfo mac80211_hwsim` → "not found", even after
installing `linux-modules-extra`). So `.github/workflows/desktop-hwsim.yml` targets
a **self-hosted runner** on a box that has the virtual-radio stack (e.g. the Bazzite
box this harness is validated on).

It is **`workflow_dispatch` only** — it runs privileged repo code as root on your
box, so it is deliberately not auto-triggered by PRs.

**If a dispatch fails inside `actions/checkout` with `EACCES ... unlink`:**

The workspace has root-owned files from a harness run that predates the
`PYTHONDONTWRITEBYTECODE=1` export in `run.sh`. `run.sh` executes as root with
the checkout as cwd, so CPython used to leave `__pycache__/*.pyc` owned by root
inside it; the unprivileged runner then cannot clean the workspace and the job
dies before any step executes. This is not self-healing — a cleanup step cannot
run before `actions/checkout`, which is the step that fails — so clear it once
by hand on the runner box:

```bash
sudo rm -rf ~/actions-runner/_work/gatepath
```

The next dispatch re-clones. Runs from the fix onward don't recreate it.

**Set up the runner (one-time):**
1. On GitHub: repo → **Settings → Actions → Runners → New self-hosted runner**;
   follow the install steps on the target box.
2. Give the runner the label **`gatepath-hwsim`** (during `config.sh`, or later in
   the runner settings) — the workflow's `runs-on: [self-hosted, gatepath-hwsim]`
   targets exactly that box.
3. Ensure the box has the harness prerequisites (see "Requirements" above):
   `mac80211_hwsim` loadable, **NetworkManager active**, `iw`, `wpa_supplicant`,
   `dnsmasq`, `busctl`/dbus, `python3` + `dbus`/`dasbus`, `curl`, `jq`. `cargo` is
   bootstrapped by `build-helper.sh` if absent.
4. Give the runner's user **passwordless sudo** for the harness — the run step is
   `sudo bash tests/e2e-hwsim/run.sh`. Scope it to that user if you prefer; the
   harness tears everything down unconditionally and never touches a real `phy0`.

**Run it:** GitHub → **Actions → desktop-hwsim → Run workflow** (pick `static` or
`real` DHCP). Logs upload as the `e2e-hwsim-artifacts` artifact; on failure the
harness preserves its work dir under `/tmp/gatepath-hwsim*`.

**Tests must never invoke `run.sh` unshimmed.** Its EXIT trap tears down host
state (`systemctl restart polkit`, `mount`, `rm`). `desktop/tests/test_hwsim_run_args.py`
runs it only through a PATH shim of fake host commands; keep it that way, and
do the same in any new test that executes the script.
