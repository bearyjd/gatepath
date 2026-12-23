# Desktop: MAC privacy across the captive-portal handoff

Status: DRAFT / proposal. Unimplemented. Scope: `desktop/` only, one PR per
stage. Sources: read-only helper exploration and an architect design review,
2026-12-04. The architect rated its own verdict WATCH: NM in-memory update and
revert semantics, and the `preserve` "initial MAC" behaviour, are from memory
and must be checked on a real NetworkManager before Stage 2.

## Goal

Per-connection randomized MAC in the style of GrapheneOS, for the desktop
captive-portal flow, without losing the portal sign-in at handoff.

## What is true today (evidence)

- The helper only acts on a Wi-Fi device that is already associated
  (`service.rs:300`). NetworkManager has already associated and run DHCP with
  its own MAC before Gatepath is involved.
- The helper moves the PHY into a netns (`service.rs:333`), starts its own
  `wpa_supplicant` (`connectivity.rs:136-140`, no `mac_addr` line) and DHCP.
  The kernel keeps the netdev's address across the move, so the netns already
  presents the MAC NM chose. Nothing in the helper writes an address.
- On teardown the helper kills its processes and runs `ip netns del`. The
  kernel returns the PHY and NM re-associates by its own saved profile. The
  helper never tells NM anything.
- The portal authorizes the sign-in MAC. The netns MAC and the MAC the host
  presents after handoff must be identical.

Consequences:

1. Gatepath cannot present a MAC the network has never seen: NM's MAC is
   already visible through DHCP and association. Per-network privacy comes
   from NM's own policy.
2. The one failure Gatepath can fix: an NM profile with
   `cloned-mac-address=random` picks a NEW MAC when it reconnects after
   handoff, so the portal's authorization is lost.
3. NM policies after handoff: `preserve`, `stable`, `permanent` give the same
   MAC; `random` gives a new one. (From NM knowledge; confirm on the target
   NM version.)

## Stage 1: verify and assert, no write (low risk)

Adds no new privileged argv.

1. `MacAddr::parse` / `Display` for a kernel-sourced value, with a round-trip
   proptest beside it. The interface name is already validated
   (`validation.rs:69`).
2. Read `/sys/class/net/<if>/address` before the PHY move and again inside the
   netns before link-up (`connectivity.rs:363`). On mismatch, fail closed with
   a teardown. Only add an `ip link set address` step if real hardware shows a
   mismatch; some drivers (iwlwifi) return EBUSY while the link is up. If that
   step is ever added the value reaches privileged argv, so it becomes a sixth
   boundary validator with a proptest and a cargo-fuzz target (`CLAUDE.md`).
3. Render `mac_addr=0` into the wpa config so a host-wide supplicant default
   cannot randomize inside the netns. Unit test beside `connectivity.rs:618`.
4. Helper audit entry (internal, not covered by schema-parity): add the
   booleans `mac_preserved` and `mac_locally_administered` (the 0x02 bit).
   Never log the raw MAC (`SECURITY_MODEL.md:190`).
5. App side: after teardown, read the device `HwAddress` from NM (already
   permitted, including in Flatpak) and compare to the pre-setup value; warn in
   the UI when the profile policy is `random` and the MAC changed. Handoff
   events go to the redacted debug log, not the shared audit schema.
6. hwsim: assert the dnsmasq/mock-portal lease MAC is equal before the move,
   inside the netns and after handoff. Profile matrix: `preserve`, `stable`,
   `permanent` equal; `random` shows a mismatch and the warning.
7. Docs: recommend NM `stable` (Android-style per-network MAC).

### Stage 1 implementation notes (deviations, recorded 2026-12-04)

- **One new read-only privileged call.** The in-netns MAC read runs
  `ip -n gatepath -o link show dev <if>` (sysfs inside a transient unit shows
  the host's view, so it cannot be read that way). Reviewed safe: constant
  netns name, interface already validated by `validate_interface_name`, no
  shell, output parsed by `MacAddr::parse` and never echoed. It takes no new
  caller-controlled value, so no new validator or cargo-fuzz target is owed.
  "Adds no new privileged argv" above is therefore not literally true.
- **`mac_addr=0` is the documented default, probably inert.** wpa_supplicant's
  sample config lists `#mac_addr=0` ("use permanent MAC address") as the
  default, so the line is explicit documentation and no behaviour is claimed
  for it. The 2026-12-04 hwsim run saw no rewrite, which is the expected
  result on virtual radios and says nothing about real drivers. The helper
  re-reads the MAC after DHCP and refuses on a change, as a detector.
- **Policy source.** The profile keyword is read from the string
  `802-11-wireless.assigned-mac-address` (the D-Bus `cloned-mac-address` is a
  deprecated byte array that only holds an explicit MAC). Global NM defaults
  are not read.

## Go / no-go gate before Stage 2

- hwsim matrix green.
- P4 real hardware: in-netns MAC equals pre-move MAC on at least iwlwifi, one
  Atheros card and one MediaTek or Realtek card; no EBUSY or firmware rewrite.
- NM in-memory update and revert verified on the oldest supported NM.

## Stage 2: real random MAC, Option B (medium risk, opt-in, default OFF)

The user-session app, with the user's own NM polkit rights, pins the current
MAC onto the active profile IN MEMORY so the reconnect after the netns handoff
reuses it. The helper never writes NM settings, so the
`RATIONALE.md:88-89,201-203` authority bound is unchanged.

### Approved design (architect review + NM D-Bus docs, 2026-12-04)

Modules (`desktop/gatepath/`): `mac_pin_policy.py` (pure decision),
`mac_pin_journal.py` (crash journal), `nm_profile_pin.py` (writer) with
`nm_gio_transport.py` (its system-bus transport), `mac_pin_recovery.py`
(startup compare-and-revert), `mac_pin_session.py` (sequencing state machine),
`app_settings.py` (`mac_pin_enabled`, `mac_pin_allow_unset_policy`, both
default False). `mac_pin_journal_write.py` makes every journal update, under
the locks of `private_lock.py` (a checked, bounded `flock`).

1. **Pin after setup, not before.** Read the device and profile while the
   device is ACTIVATED (before SetupCaptive). A SetupCaptive refusal then needs
   no revert, because nothing is pinned yet. After setup: write the journal
   entry, THEN pin, THEN LaunchPortal.
   - A journal failure skips the pin.
   - A pin that definitely did not apply clears the entry.
   - A pin whose `Update2` raised (error, timeout or lost reply) is
     AMBIGUOUS: the profile is **possibly pinned**, now or later. NM
     authorises `Update2` asynchronously (polkit), so a request the client
     timed out on can still be pending and land after the compare-and-revert
     has looked. The entry is kept and a compare-and-revert runs before
     launch. The entry is cleared only if that revert found our value and
     restored it. If it saw the original value, a third party's value, or
     failed, the result is inconclusive: the
     pin stays owed (never treated as "never pinned") and the revert triggers
     below run it again. A third party's value clears the entry only after a
     confirmed pin (`PIN_OK`): until then our queued Update2 (old snapshot
     plus our MAC) can still land over their edit. An explicit NM refusal of
     the pin (permission denied, invalid arguments) is definite, not
     ambiguous. Startup recovery keeps an unconfirmed entry whose profile
     does not show the pin for 10 minutes after its creation, then drops it.
   - Unpinned, the portal still launches and the Stage 1 warning applies.
   - A launch refusal reverts the pin, then disengages.

   `DesktopIsolation.engage` is split into `engage_setup` and `engage_launch`,
   and `engage_staged()` disengages on any exception between them. `engage`
   calls both stages and its behaviour is unchanged.
2. **`assigned-mac-address`, not `cloned-mac-address`.** The pin writes
   `802-11-wireless.assigned-mac-address` as a D-Bus string (`s`). The
   deprecated byte-array `cloned-mac-address` (`ay`) is stripped from the
   settings dict before sending. The value comes only from `Device.HwAddress`
   read while the device state is 100 (ACTIVATED), re-checked after the read.
   It never comes from a file the WebView or portal could write.
3. **`IN_MEMORY`, never `IN_MEMORY_ONLY`.**
   - The pin and the revert both use `Settings.Connection.Update2` with flags
     `IN_MEMORY | NO_REAPPLY` (0x42).
   - Never `TO_DISK` (0x1), and never `Update` or `Save`.
   - Never `IN_MEMORY_ONLY` (0x8): it deletes the on-disk profile file
     immediately.
   - `NO_REAPPLY` (0x40) is passed, but it only stops NM reapplying settings
     such as the firewall zone or metered flag. Whether NM reassociates or
     touches the link on an in-memory MAC change is **unverified** (BLOCKERS).
   - Compare-and-revert is not atomic: an edit to any profile field by another
     client between `GetSettings` and `Update2` is overwritten. NM offers no
     version token to close this window.
   - Update2 replaces the whole profile, so every other `GetSettings` value is
     sent back as a typed GLib variant. dasbus unpacking would lose the types.
4. **Journal and compare-and-revert.**
   - The journal is `$XDG_STATE_HOME/gatepath/mac-pins.json`, mode 0600,
     written atomically. Every directory up to `$XDG_STATE_HOME` must be the
     user's own and not world-writable; group write is accepted only for
     the user's private group (Debian/Ubuntu umask 002). Otherwise the pin
     is refused with `DIRECTORY_NOT_PRIVATE` (directory and mode shown).
   - Each entry holds the profile UUID, the `boot_id`, a random salt, the
     salted SHA-256 of the pinned value, the original policy keyword (`random`,
     `stable` or unset; never an address), the creation time on
     `CLOCK_BOOTTIME` (ages are measured on it, only within the same
     `boot_id`) and on the wall clock (display only), whether NM confirmed
     the pin, and whether NM was then seen marking it `Unsaved`. A profile
     with an entry is never pinned again until that entry is resolved. The MAC is
     not stored in clear, but the hash only obscures it: a locally
     administered MAC has at most 46 free bits and the salt is stored beside
     the hash, so it can be brute-forced. This is not a security boundary.
   - The file is untrusted: on a schema failure it reads as empty and the
     failure is logged.
   - Two instances of the same user can share the journal, so it is guarded by
     advisory `flock`s on separate files beside it (the journal itself is
     replaced on each write, which would leave a lock on the old file):
     - `mac-pins.json.lock`, held for each read-modify-write and never across
       an NM call. The wait is at most 2 s.
     - `mac-pins.json.pin-<profile uuid>.lock`, taken before the entry is
       written and held for the pin's lifetime: until the entry is cleared,
       the session stops while keeping it (`RELEASE_PIN_LOCK`), or the process
       dies. It is never waited for, and is removed on release.
     - Lock files get the journal's directory, owner, mode, symlink and
       hard-link checks. A lock that cannot be taken means no pin (`LOCKED`
       or `FAILED`).
     - Recovery takes an entry's pin lock before it looks at the profile and
       keeps the entry untouched (`KEPT_LOCKED`) if it cannot. If the owner
       crashes later, the next recovery run handles the entry.
   - Recovery runs only at app start today. Before wiring it must also run
     after the `KEPT_PENDING` window and for abandoned entries (BLOCKERS,
     BEFORE-WIRING checklist). It works from the journal only:
     - Another `boot_id`: drop the entry. First READ the profile: if it still
       holds the pinned value, another tool saved it to disk, so WARN once
       (never edit).
     - Current value does not match the hash: someone else changed it. Leave
       it and drop the entry.
     - Value matches and the profile is no longer Unsaved: if NM was seen
       marking our pin Unsaved, the pin was saved to disk. WARN only; never
       edit disk. If that was never seen, the flag cannot tell disk from
       memory: keep the entry (`FLAG_UNRELIABLE`).
     - Value matches and the profile is Unsaved: revert in memory.
   - It never reverts a profile just because NM marks it Unsaved.
5. **Revert triggers.** Revert on whichever comes first:
   - the device is ACTIVATED again on the pinned UUID;
   - a different profile activates;
   - a bounded timeout (`PIN_MAX_SECONDS` = 15 min, injectable clock);
   - app shutdown.

   The timeout counts from the pin. An inconclusive revert (saw the original
   value, or failed) is retried every 30 s, at most 5 times in total; after
   that the entry is left for startup recovery. The journal entry is cleared
   only after a revert that found and restored our value, or found a third
   party's value. The netns is tracked separately: a launch refusal
   disengages even if the deadline revert already ran, and shutdown sends
   `DISENGAGE` exactly once if setup succeeded and nothing disengaged yet. A
   shutdown while a revert is in flight does not send a second `REVERT`.
   Every `PIN` and `REVERT` must yield exactly one result event; the state
   machine has no timeout of its own for a missing result.

   NEVER on the 20 s "unknown" handoff result: NM may still reconnect after it.
6. **Refusals** (`PinReason`, exhaustive):
   - setting off (the default);
   - helper unavailable (Flatpak without the helper has no handoff);
   - device not ACTIVATED;
   - **secured profile** (`802-11-wireless-security` or `802-1x`);
   - policy not `random`, and not `stable` with a `connection.stable-id`
     containing `${RANDOM}`;
   - unset policy without `mac_pin_allow_unset_policy`;
   - address unreadable, or not locally-administered unicast;
   - **duplicate-MAC risk**: the profile is not bound to one device
     (`connection.interface-name` / `802-11-wireless.mac-address`) and more
     than one Wi-Fi device exists.
7. **How long a pin lasts, and its privacy cost.** A pin stays in place until
   the first of: a successful revert, the next app start (journal recovery
   runs only then), or a reboot (or NetworkManager restart, which drops
   in-memory changes; unverified). Turning the setting off does NOT remove an
   existing pin; only a revert, the next app start, or a reboot does. If
   another tool saves the profile while pinned, the pin is on disk and
   survives reboots until the user resets it: revert detects this (the
   profile is no longer Unsaved), returns `PIN_PERSISTED`, writes nothing,
   and the session emits `WARN_PIN_PERSISTED` and keeps the journal entry so
   the next start warns again. This ASSUMES that NM sets the Unsaved flag on
   an in-memory `Update2` (unverified). `pin()` checks it after its own
   write. If the flag was never seen, a revert that finds it clear returns
   `UNSAVED_FLAG_UNRELIABLE` instead (no write, entry kept), because
   otherwise every revert on such an NM would wrongly report a disk save.
   While a pin lasts the
   profile presents one fixed MAC.
   Venues that share an SSID (chains, hotspot networks) can then link the
   device across sites, which is the tracking `random` exists to prevent. It
   is a privacy cost, not a security one.

### Status (2026-12-04): safe half built, UNREACHABLE

The modules above exist with fake-NM tests only. No code path in `app.py`,
`window.py` or any other `gatepath` module imports, constructs or calls them,
or reads the setting (`tests/test_mac_pin_unreachable.py`, an AST scan of the
whole package). **Unverified on real
NetworkManager and real hardware.** The open gates before wiring are listed
in `docs/BLOCKERS.md` ("Stage 2 MAC pin").

Rejected: (A) helper writes NM settings, which breaks the authority bound and
leaves a mutated on-disk profile after a crash; (C) volatile profile, which
loses the autoconnect race to the saved profile; (D) random MAC generated in
the netns, which the host never matches and which makes the network see two
MACs. Also rejected: pinning before SetupCaptive (a setup refusal would then
need a revert); `cloned-mac-address` (deprecated `ay`, explicit MACs only);
reverting on NM's `Unsaved` flag (it would overwrite other tools' changes).

Tests still owed: hwsim `random` profile with the pin gives equal MACs and the
on-disk profile file is byte-identical afterwards; P4 real hardware. A shared
audit event only if wanted, and then `docs/audit_log_schema.json` and Android
change together (schema-parity).

## Rollback

One PR per stage. Stage 2 is behind a setting, so turning it off stops new
pins. It does not remove a pin already in place: that goes on the next
successful revert, the next app start (journal recovery), or a reboot. Stage 1's assert and the `mac_addr=0` line each revert on their own.

## Risks

1. MAC mismatch at handoff drops the portal session silently.
2. Driver behaviour: some drivers refuse or only allow a MAC change while the
   link is down; hwsim cannot show it.
3. Stage 2 relies on NM in-memory semantics recalled from memory.
4. Scope creep: any change that has the helper write NM settings must first
   amend the authority bound in `RATIONALE.md` and the security model.

## Owner decisions

1. Recommend NM `stable` in the docs; accept that true per-connection
   randomization comes from NM `random` plus Stage 2.
2. On a MAC mismatch inside the netns: hard refusal (recommended) or warning.
3. Stage 2 opt-in, default off (recommended), or default on.
4. Keep MAC events out of the shared audit schema (recommended), or extend
   Android parity.
5. Do not amend the RATIONALE bound (recommended). Choosing option A instead
   requires explicitly adding "writes NM profiles" to the helper's authority in
   `RATIONALE.md` and the security model.
