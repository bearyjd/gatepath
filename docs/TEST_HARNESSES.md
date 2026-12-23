# Test harness selection

## Which test harness for which bug

This repo has **four** test layers with different privilege/hardware
requirements. Picking the wrong one wastes a full cycle — one of them
structurally cannot run in a sandboxed agent session at all.

| Symptom / area | Harness | Command | Runs in a sandboxed agent session? |
|---|---|---|---|
| Pure logic: audit log, blocked-domain matching, session state machine, VPN heuristics, probe URL logic | `android/run-jvm-tests.sh` or `./gradlew :app:test` | `bash android/run-jvm-tests.sh` (no SDK) or `cd android && ./gradlew :app:test` (needs Android SDK) | Yes (JVM path); Gradle path needs Android SDK |
| Android captive-portal UI flow, off-domain blocking, post-login validation | `tests/e2e-android/` (Docker + AOSP emulator) | `(cd android && ./gradlew :app:assembleDebug :testvpn:assembleDebug); cd tests/e2e-android && ./run-e2e.sh` | **No** — needs `/dev/kvm`. Use CI (`.github/workflows/android-e2e.yml`) or a KVM-capable host. |
| Desktop captive-portal UI flow, netns D-Bus orchestration (faked PHY) | `tests/e2e-docker/` (two-container podman/docker compose) | `cd tests/e2e-docker && ./run-e2e.sh` | Usually yes if Docker/podman is available; no root/netns privilege needed (veth substrate — `privileged_path: skipped` is expected and correct here, not a failure) |
| Real Wi-Fi PHY move, in-netns `wpa_supplicant`/DHCP, no-leak confinement proof | `tests/e2e-hwsim/` (`mac80211_hwsim` virtual radio) | `bash tests/e2e-hwsim/build-helper.sh` (as normal user) then `sudo bash tests/e2e-hwsim/run.sh` | **No** — needs real root + netns + kernel-module privilege on bare metal (or a self-hosted CI runner). Run `sudo bash tests/e2e-hwsim/preflight.sh` first; it is read-mostly and tells you exactly what's missing. |
| GrapheneOS-specific captive-portal bugs | Not reproducible via any harness here — GrapheneOS hardcodes probe URLs in its patched NetworkStack (see `docs/TESTING_ANDROID.md`). Needs a physical Graphene device. | — | No |
| Secured (WPA2-PSK/EAP) captive Wi-Fi | Not implemented — `desktop/gatepath-netns-helper` returns `ConnectivityError::Unsupported` by design (`docs/BLOCKERS.md`). Don't try to "fix" this without reading that entry first. | — | N/A |

The Rust helper's NetworkManager property reads (`Ip4Connectivity`, access
point security flags) have their own wire tests against a python-dbusmock
service on a private bus. They need `dbus-daemon` and python-dbusmock but no
root, and are `#[ignore]`d so a plain `cargo test` works without them:
`cargo test --test nm_wire -- --include-ignored` (set
`GATEPATH_DBUSMOCK_PYTHON` if `python3` cannot import `dbusmock`). They check
the helper against the mock's property names and types, not against a real
NetworkManager.

What the portal WebView's systemd unit may write, that the portal URL reaches it
unchanged, and that the URL stays out of the journal are checked by
`tests/portal_unit_confinement.rs`, against a real systemd. It needs root,
systemd as PID 1 and two throwaway accounts, so it is `#[ignore]`d; run it in a
disposable container or VM (see the file's header), or let `desktop.yml`'s
`portal-confinement` job do it.

If a bug report doesn't clearly map to one row, start with the JVM/pytest
unit layer and `mockportal/` fixtures before reaching for a Docker/emulator
harness — most business-logic bugs don't need one.
