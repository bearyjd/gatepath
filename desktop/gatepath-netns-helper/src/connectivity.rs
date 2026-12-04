//! In-netns connectivity bring-up (BLOCKER-DESK-002).
//!
//! Moving the Wi-Fi PHY into the gatepath netns ([`crate::netns`]) leaves the
//! interface **unassociated and address-less**: NetworkManager stays in the
//! host netns and can no longer manage the device, moving a connected wiphy
//! drops the L2 association on most drivers, and the DHCP lease does not
//! travel with the PHY. So before the portal WebView can load anything, the
//! helper must, *inside* the netns:
//!
//!   1. Bring the loopback and the Wi-Fi link up.
//!   2. Run its own `wpa_supplicant` to re-associate to the captive SSID.
//!   3. Run a DHCP client to reacquire an address + the gateway/portal route.
//!
//! …and tear all three down when the session ends. This module owns that
//! lifecycle behind the [`NetnsConnectivity`] trait so the orchestrator
//! ([`crate::service`]) can drive it without root and tests can substitute
//! [`FakeNetnsConnectivity`].
//!
//! ## What is — and isn't — covered here
//!
//! The command **construction** (wpa_supplicant config rendering, `ip`/
//! supplicant/DHCP argv) is pure and unit-tested below. The actual process
//! execution in [`LinuxNetnsConnectivity`] requires real Wi-Fi hardware plus
//! `iw`, `wpa_supplicant`, and a DHCP client on the host, so — like the rest
//! of the privileged kernel surface — it is exercised only by the
//! `--ignored` integration path, never by the unit suite.
//!
//! ## Scope limitation: open networks only (for now)
//!
//! Captive portals are overwhelmingly **open** SSIDs (`key_mgmt=NONE`). This
//! MVP re-associates open networks only. Secured captive networks (WPA2-PSK,
//! enterprise EAP) would require lifting the PSK/credentials out of
//! NetworkManager's secret store, which is a separate, security-sensitive
//! piece of work; [`bring_up`](NetnsConnectivity::bring_up) returns
//! [`ConnectivityError::Unsupported`] for them rather than silently producing
//! a session that can never associate.

use std::path::{Path, PathBuf};

use thiserror::Error;

use crate::mac::MacAddr;

/// Runtime directory for per-session wpa_supplicant configs and pidfiles.
/// Root-owned, `0700`. Lives on a tmpfs in production (`/run`).
pub const RUNTIME_DIR: &str = "/run/gatepath";

/// Wi-Fi security of the captive network being re-joined. Only [`Open`] is
/// supported today; the secured variants are placeholders that keep the
/// match sites honest (and the wire ready) for when credential capture lands.
///
/// [`Open`]: WifiSecurity::Open
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WifiSecurity {
    /// Open network — no key management (`key_mgmt=NONE`).
    Open,
    /// WPA2/WPA3 personal. Carries the pre-shared key. **Not yet wired** end
    /// to end — present so [`render_wpa_config`] and the orchestrator can be
    /// extended without an enum-shape break.
    Psk(String),
}

/// Everything [`NetnsConnectivity::bring_up`] needs to re-establish the link.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConnectivityParams {
    /// Named netns the PHY was moved into (e.g. `gatepath`).
    pub netns_name: String,
    /// Wireless interface name inside the netns (e.g. `wlan0`).
    pub interface: String,
    /// SSID captured from NetworkManager *before* the PHY was moved.
    pub ssid: String,
    /// Security of the captive network.
    pub security: WifiSecurity,
    /// MAC the netdev had in the host namespace before the PHY move. The
    /// in-netns address must equal it before the link comes up.
    pub expected_mac: MacAddr,
}

/// Failure modes for connectivity bring-up. All are fatal to the session: on
/// any error the caller tears the netns down (which, together with dropping
/// the partially-built session, stops any child processes already spawned).
#[derive(Debug, Error)]
pub enum ConnectivityError {
    #[error("network '{ssid}' is not open; secured captive networks are not yet supported")]
    Unsupported { ssid: String },
    #[error("preparing runtime dir/config at {path}: {detail}")]
    RuntimeFile { path: String, detail: String },
    #[error("bringing up link '{interface}' in netns '{netns}': {detail}")]
    LinkUp {
        netns: String,
        interface: String,
        detail: String,
    },
    #[error("wpa_supplicant failed to associate in netns '{netns}': {detail}")]
    Supplicant { netns: String, detail: String },
    #[error("interface '{interface}' changed MAC address across the move into netns '{netns}'")]
    MacMismatch { netns: String, interface: String },
    #[error("could not read the MAC of '{interface}' inside netns '{netns}': {detail}")]
    MacRead {
        netns: String,
        interface: String,
        detail: String,
    },
    #[error("DHCP client failed to acquire a lease in netns '{netns}': {detail}")]
    Dhcp { netns: String, detail: String },
}

/// A live connectivity session. **Dropping it tears down** the in-netns
/// wpa_supplicant + DHCP client (and removes their runtime files). The trait
/// is a marker so the concrete teardown lives in each implementor's `Drop`.
///
/// The orchestrator stores the boxed session for the lifetime of the captive
/// session and drops it — before destroying the netns — on every teardown
/// path (explicit, sender-disconnect, and backstop).
///
/// `Debug` is required so the orchestrator (and tests) can log/inspect a
/// `Box<dyn ConnectivitySession>` without downcasting.
pub trait ConnectivitySession: Send + Sync + std::fmt::Debug {}

/// The privileged connectivity surface. Production wiring uses
/// [`LinuxNetnsConnectivity`]; tests use [`FakeNetnsConnectivity`].
pub trait NetnsConnectivity: Send + Sync {
    /// Inside the named netns: bring the link up, associate to the captive
    /// SSID, and acquire a DHCP lease. Returns a session handle whose `Drop`
    /// stops the supplicant and DHCP client.
    ///
    /// # Errors
    ///
    /// See [`ConnectivityError`]. Implementations MUST leave no running child
    /// processes behind on the error path.
    fn bring_up(
        &self,
        params: &ConnectivityParams,
    ) -> Result<Box<dyn ConnectivitySession>, ConnectivityError>;
}

// ── Pure command construction (unit-tested) ─────────────────────────────────

/// Render a minimal `wpa_supplicant` config for the captive network.
///
/// The SSID is emitted as an **unquoted hex string** (`ssid=<hex>`), the
/// wpa_supplicant form for binary SSIDs. That sidesteps all quote/backslash
/// escaping and means an attacker-influenced SSID (it comes from the AP
/// beacon) can never break out of the value into another config directive.
/// `scan_ssid=1` lets us find hidden/edge-case captive SSIDs.
///
/// The global `mac_addr=0` line is explicit documentation of wpa_supplicant's
/// default ("0 = use permanent MAC address"; the shipped sample config lists
/// `#mac_addr=0` as the default, which is all that was checked). It is
/// probably inert for a fresh supplicant. The line is not asserted to have
/// any effect: the unit test pins the rendered text, not a behaviour, and
/// whether the supplicant ever rewrites a non-permanent address on a real
/// driver is unverified (a clean hwsim run says nothing about real drivers).
/// `bring_up` re-reads the MAC after DHCP and refuses on a change, as a
/// detector; the check before link-up does not cover the association.
///
/// Returns `None` for [`WifiSecurity::Psk`] — secured networks aren't wired
/// yet (callers map this to [`ConnectivityError::Unsupported`]).
pub fn render_wpa_config(ssid: &str, security: &WifiSecurity) -> Option<String> {
    match security {
        WifiSecurity::Open => Some(format!(
            "mac_addr=0\n\nnetwork={{\n\tscan_ssid=1\n\tssid={}\n\tkey_mgmt=NONE\n}}\n",
            to_hex(ssid.as_bytes()),
        )),
        WifiSecurity::Psk(_) => None,
    }
}

/// Extract the MAC from `ip -o link show dev <if>` output (the `link/ether`
/// field). Parse failures never echo the raw output.
///
/// # Errors
///
/// A short description when no valid `link/ether` field is present.
pub fn parse_ip_link_mac(stdout: &str) -> Result<MacAddr, String> {
    let mut tokens = stdout.split_whitespace();
    while let Some(tok) = tokens.next() {
        if tok == "link/ether" {
            return tokens
                .next()
                .and_then(|v| MacAddr::parse(v).ok())
                .ok_or_else(|| "link/ether field is not a MAC address".to_string());
        }
    }
    Err("no link/ether field in `ip link` output".into())
}

/// Compare the MAC read from inside the netns with the pre-move one. Shared by
/// the production bring-up and the test fake so both apply the same rule:
/// an unreadable address is a refusal, never a pass.
///
/// # Errors
///
/// [`ConnectivityError::MacRead`] when `read` is an error,
/// [`ConnectivityError::MacMismatch`] when the addresses differ. Neither
/// error carries an address.
pub fn check_mac(
    params: &ConnectivityParams,
    read: Result<MacAddr, String>,
) -> Result<(), ConnectivityError> {
    match read {
        Err(detail) => Err(ConnectivityError::MacRead {
            netns: params.netns_name.clone(),
            interface: params.interface.clone(),
            detail,
        }),
        Ok(mac) if mac != params.expected_mac => Err(ConnectivityError::MacMismatch {
            netns: params.netns_name.clone(),
            interface: params.interface.clone(),
        }),
        Ok(_) => Ok(()),
    }
}

/// `ip` argv that prints one interface's link state on one line inside the
/// netns: `ip -n <netns> -o link show dev <dev>`. Read-only.
pub fn link_show_args<'a>(netns: &'a str, dev: &'a str) -> [&'a str; 7] {
    ["-n", netns, "-o", "link", "show", "dev", dev]
}

fn to_hex(bytes: &[u8]) -> String {
    use std::fmt::Write as _;
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        let _ = write!(s, "{b:02x}");
    }
    s
}

/// `ip` argv to bring an interface up inside a named netns:
/// `ip -n <netns> link set dev <dev> up`.
pub fn link_up_args<'a>(netns: &'a str, dev: &'a str) -> [&'a str; 7] {
    ["-n", netns, "link", "set", "dev", dev, "up"]
}

/// `ip` argv that runs `wpa_supplicant` in the foreground inside the netns:
/// `ip netns exec <netns> wpa_supplicant -D nl80211 -i <iface> -c <conf>`.
///
/// Foreground (no `-B`) on purpose: the spawned process becomes a tracked
/// child whose PID we can signal on teardown, rather than a daemon we'd have
/// to chase through a pidfile.
pub fn wpa_supplicant_args(netns: &str, interface: &str, conf_path: &Path) -> Vec<String> {
    vec![
        "netns".into(),
        "exec".into(),
        netns.into(),
        "wpa_supplicant".into(),
        "-D".into(),
        "nl80211".into(),
        "-i".into(),
        interface.into(),
        "-c".into(),
        conf_path.to_string_lossy().into_owned(),
    ]
}

/// Supported DHCP clients. Different distros ship different ones; the helper
/// picks whichever is present at deploy time. All are run in the foreground
/// so they stay tracked children.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DhcpClient {
    /// ISC `dhclient` (`-d` foreground, `-1` give up after one attempt).
    Dhclient,
    /// BusyBox `udhcpc` (`-f` foreground, `-q` exit after lease, `-n` give up
    /// if no lease).
    Udhcpc,
}

/// dhclient's `-timeout` bound (seconds). The client is run **one-shot** (it
/// exits after acquiring a lease or giving up), so the orchestrator can't be
/// wedged holding the session lock indefinitely behind a dead AP. Kept short
/// because a captive portal that doesn't answer DHCP promptly isn't usable
/// anyway. NOTE: this applies to dhclient only; the udhcpc path is bounded
/// separately via `-t 6` (six discover attempts) rather than this constant.
const DHCP_TIMEOUT_SECS: u32 = 30;

/// `ip` argv that runs the chosen DHCP client **one-shot, in the foreground**
/// inside the netns: `ip netns exec <netns> <client ...> <iface>`. One-shot so
/// [`LinuxNetnsConnectivity::bring_up`] can wait on it and turn "did we get an
/// address" into a real success/failure signal (rather than reporting success
/// on mere process launch), and time-bounded so a non-answering network fails
/// instead of hanging.
pub fn dhcp_args(client: DhcpClient, netns: &str, interface: &str) -> Vec<String> {
    let mut args: Vec<String> = vec!["netns".into(), "exec".into(), netns.into()];
    match client {
        DhcpClient::Dhclient => {
            args.extend([
                "dhclient".into(),
                "-d".into(),
                "-1".into(),
                "-timeout".into(),
                DHCP_TIMEOUT_SECS.to_string(),
            ]);
        }
        DhcpClient::Udhcpc => {
            args.extend([
                "udhcpc".into(),
                "-f".into(),
                "-q".into(),
                "-n".into(),
                "-t".into(),
                "6".into(),
                "-i".into(),
                interface.into(),
            ]);
            return args;
        }
    }
    args.push(interface.into());
    args
}

/// Environment variable that selects the in-netns DHCP client at helper
/// startup. Recognized values: `dhclient` (the compiled-in default) and
/// `udhcpc`. Distros ship different DHCP clients — Fedora/atomic hosts, for
/// example, carry neither ISC `dhclient` nor BusyBox by default — so packagers
/// and the `mac80211_hwsim` test harness set this to match what's installed. An
/// unset, empty, or unrecognized value falls back to the default, so shipping
/// behavior is unchanged unless the variable is set explicitly.
pub const DHCP_CLIENT_ENV: &str = "GATEPATH_DHCP_CLIENT";

/// Maps a [`DHCP_CLIENT_ENV`] value to a [`DhcpClient`]. Split out from
/// [`LinuxNetnsConnectivity::new`] so it is unit-testable without mutating
/// process-global environment state. A non-empty, unrecognized value is logged
/// (the only side effect) before falling back to the compiled-in default.
fn parse_dhcp_client(value: Option<&str>) -> DhcpClient {
    match value {
        Some("udhcpc") => DhcpClient::Udhcpc,
        // `dhclient`, unset, or empty → compiled-in default, silently.
        Some("dhclient" | "") | None => DhcpClient::Dhclient,
        // A non-empty, unrecognized value is almost always a typo (`udhcp`,
        // `dhcpcd`, …). Warn so it doesn't fall back invisibly, then use the
        // compiled-in default to keep shipping behavior unchanged.
        Some(other) => {
            tracing::warn!(
                value = other,
                "unrecognized {DHCP_CLIENT_ENV} value; falling back to dhclient"
            );
            DhcpClient::Dhclient
        }
    }
}

fn runtime_conf_path(runtime_dir: &Path, netns_name: &str) -> PathBuf {
    runtime_dir.join(format!("wpa-{netns_name}.conf"))
}

// ── Production impl ─────────────────────────────────────────────────────────

use std::process::{Child, Command};

/// Production [`NetnsConnectivity`]. Spawns `wpa_supplicant` and a DHCP client
/// as tracked foreground children inside the netns via `ip netns exec`.
///
/// Integration-only: requires real Wi-Fi hardware + `iw`/`wpa_supplicant`/DHCP
/// client on the host. The unit suite covers the pure builders above and the
/// orchestration via [`FakeNetnsConnectivity`].
pub struct LinuxNetnsConnectivity {
    ip_binary: PathBuf,
    dhcp_client: DhcpClient,
    runtime_dir: PathBuf,
}

impl LinuxNetnsConnectivity {
    pub fn new() -> Self {
        let dhcp_client = parse_dhcp_client(std::env::var(DHCP_CLIENT_ENV).ok().as_deref());
        Self {
            ip_binary: PathBuf::from("ip"),
            dhcp_client,
            runtime_dir: PathBuf::from(RUNTIME_DIR),
        }
    }

    fn run_ip(&self, args: &[&str]) -> Result<(), String> {
        let output = Command::new(&self.ip_binary)
            .args(args)
            .output()
            .map_err(|e| format!("exec ip: {e}"))?;
        if output.status.success() {
            Ok(())
        } else {
            Err(String::from_utf8_lossy(&output.stderr).into_owned())
        }
    }

    /// Run `ip` to completion with owned-string argv (for the `Vec<String>`
    /// builders). Blocks until the command exits.
    fn run_ip_args(&self, args: &[String]) -> Result<(), String> {
        let argv: Vec<&str> = args.iter().map(String::as_str).collect();
        self.run_ip(&argv)
    }

    /// The interface's current MAC as seen from inside the netns.
    fn read_netns_mac(&self, params: &ConnectivityParams) -> Result<MacAddr, String> {
        self.run_ip_stdout(&link_show_args(&params.netns_name, &params.interface))
            .and_then(|out| parse_ip_link_mac(&out))
    }

    /// Run `ip` to completion and return its stdout.
    fn run_ip_stdout(&self, args: &[&str]) -> Result<String, String> {
        let output = Command::new(&self.ip_binary)
            .args(args)
            .output()
            .map_err(|e| format!("exec ip: {e}"))?;
        if output.status.success() {
            Ok(String::from_utf8_lossy(&output.stdout).into_owned())
        } else {
            Err(String::from_utf8_lossy(&output.stderr).into_owned())
        }
    }

    fn spawn_ip(&self, args: &[String]) -> Result<Child, String> {
        Command::new(&self.ip_binary)
            .args(args)
            .spawn()
            .map_err(|e| format!("spawn ip: {e}"))
    }
}

impl Default for LinuxNetnsConnectivity {
    fn default() -> Self {
        Self::new()
    }
}

impl NetnsConnectivity for LinuxNetnsConnectivity {
    fn bring_up(
        &self,
        params: &ConnectivityParams,
    ) -> Result<Box<dyn ConnectivitySession>, ConnectivityError> {
        let netns = &params.netns_name;

        // Secured networks aren't supported yet — fail loudly rather than
        // spawn a supplicant that can never associate.
        let conf_body = render_wpa_config(&params.ssid, &params.security).ok_or_else(|| {
            ConnectivityError::Unsupported {
                ssid: params.ssid.clone(),
            }
        })?;

        // Fail closed if the netdev's MAC changed across the PHY move. This
        // runs before anything is written or brought up: the portal authorised
        // the MAC it saw, so a different one would silently drop the sign-in.
        check_mac(params, self.read_netns_mac(params))?;

        // Runtime dir (0700) + per-session config (0600). Both root-owned, but
        // tight perms keep the SSID (and future credentials) private. We both
        // create with mode 0700 AND set_permissions afterwards, because the
        // mode argument only applies on creation — set_permissions tightens a
        // dir that some earlier stage left world-readable.
        ensure_private_dir(&self.runtime_dir).map_err(|detail| ConnectivityError::RuntimeFile {
            path: self.runtime_dir.display().to_string(),
            detail,
        })?;
        let conf_path = runtime_conf_path(&self.runtime_dir, netns);
        write_private(&conf_path, &conf_body).map_err(|detail| ConnectivityError::RuntimeFile {
            path: conf_path.display().to_string(),
            detail,
        })?;

        // Bring loopback + the Wi-Fi link up inside the netns.
        for dev in ["lo", params.interface.as_str()] {
            self.run_ip(&link_up_args(netns, dev))
                .map_err(|detail| ConnectivityError::LinkUp {
                    netns: netns.clone(),
                    interface: dev.to_string(),
                    detail,
                })?;
        }

        // Build the session up front so that if anything below errors, the
        // returned-early Drop reaps whatever we already spawned.
        let mut session = LinuxConnectivitySession {
            children: Vec::new(),
            conf_path: Some(conf_path.clone()),
            ip_binary: self.ip_binary.clone(),
            netns: netns.clone(),
        };

        // wpa_supplicant runs for the whole session — a long-lived tracked
        // child the session signals on teardown.
        let wpa = self
            .spawn_ip(&wpa_supplicant_args(netns, &params.interface, &conf_path))
            .map_err(|detail| ConnectivityError::Supplicant {
                netns: netns.clone(),
                detail,
            })?;
        session.children.push(wpa);

        // The DHCP client is one-shot: run it to COMPLETION so its exit status
        // is a real "did we get an address" signal. Without this, bring_up
        // would report success on mere process launch and the WebView would
        // load into a netns with no L2 association and no IP. A non-zero exit
        // (which also covers "wpa_supplicant never associated", since DHCP
        // can't complete without L2) returns `Dhcp` — and the early return
        // drops `session`, killing wpa_supplicant. The DHCP client has already
        // exited, so it is NOT stored as a tracked child.
        self.run_ip_args(&dhcp_args(self.dhcp_client, netns, &params.interface))
            .map_err(|detail| ConnectivityError::Dhcp {
                netns: netns.clone(),
                detail,
            })?;

        // Re-read after association + DHCP: the check above ran before the
        // supplicant ever associated, so it cannot see a rewrite made later.
        // Dropping `session` on the error path stops wpa_supplicant.
        check_mac(params, self.read_netns_mac(params))?;

        Ok(Box::new(session))
    }
}

/// Create `dir` (recursively) with mode `0700` and tighten it to `0700` even
/// if it already existed with looser perms. Root-owned in production.
fn ensure_private_dir(dir: &Path) -> Result<(), String> {
    use std::os::unix::fs::{DirBuilderExt as _, PermissionsExt as _};
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(dir)
        .map_err(|e| e.to_string())?;
    // Refuse to operate through a symlink. If some earlier boot stage (or a
    // local actor able to write `/run`) planted `/run/gatepath` as a symlink,
    // chmod-ing and then writing the config through it would expose the SSID
    // (and future PSK) at an attacker-chosen target — set_permissions and the
    // config write both follow symlinks, so reject one here first.
    let meta = std::fs::symlink_metadata(dir).map_err(|e| e.to_string())?;
    if meta.file_type().is_symlink() {
        return Err(format!("{} is a symlink; refusing", dir.display()));
    }
    std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700)).map_err(|e| e.to_string())
}

/// Write `contents` to `path` with `0600` perms (create or truncate).
fn write_private(path: &Path, contents: &str) -> Result<(), String> {
    use std::io::Write as _;
    use std::os::unix::fs::OpenOptionsExt as _;
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        // O_NOFOLLOW: never write through a symlink at the final path
        // component (defence-in-depth; the filename is a fixed constant).
        .custom_flags(libc::O_NOFOLLOW)
        .open(path)
        .map_err(|e| e.to_string())?;
    f.write_all(contents.as_bytes()).map_err(|e| e.to_string())
}

/// Concrete session: owns the supplicant/DHCP children and the config file.
#[derive(Debug)]
struct LinuxConnectivitySession {
    children: Vec<Child>,
    conf_path: Option<PathBuf>,
    ip_binary: PathBuf,
    netns: String,
}

impl ConnectivitySession for LinuxConnectivitySession {}

impl Drop for LinuxConnectivitySession {
    fn drop(&mut self) {
        // Stop the long-lived tracked child(ren) — wpa_supplicant — first so
        // they release their netns sockets (a process still pinned to the
        // netns would keep it alive past the orchestrator's `ip netns del`).
        for child in &mut self.children {
            let _ = child.kill();
            let _ = child.wait();
        }
        // Then sweep anything still pinned to the netns (a DHCP client that
        // re-exec'd a hook, say). Best-effort — the orchestrator's netns
        // teardown is the ultimate backstop.
        let _ = kill_netns_stragglers(&self.ip_binary, &self.netns);
        if let Some(path) = &self.conf_path {
            let _ = std::fs::remove_file(path);
        }
    }
}

/// Reap every process still pinned to the netns, escalating SIGTERM → SIGKILL.
/// Implemented without a shell (`ip netns pids` then `kill`), and without
/// `unsafe` (the crate denies it outside `spawn.rs`), so it reuses `kill(1)`
/// rather than a raw syscall. PIDs are enumerated in the host PID namespace;
/// the parse rejects non-numeric lines, so crafted stdout can't inject args.
fn kill_netns_stragglers(ip_binary: &Path, netns: &str) -> Result<(), String> {
    for signal in ["-TERM", "-KILL"] {
        let out = Command::new(ip_binary)
            .args(["netns", "pids", netns])
            .output()
            .map_err(|e| e.to_string())?;
        if !out.status.success() {
            return Ok(()); // netns likely already gone
        }
        let pids: Vec<String> = String::from_utf8_lossy(&out.stdout)
            .lines()
            .filter_map(|l| l.trim().parse::<i32>().ok())
            .map(|pid| pid.to_string())
            .collect();
        if pids.is_empty() {
            return Ok(());
        }
        for pid in &pids {
            let _ = Command::new("kill").arg(signal).arg(pid).status();
        }
        // Give SIGTERM a moment to land before re-listing for the SIGKILL pass.
        std::thread::sleep(std::time::Duration::from_millis(200));
    }
    Ok(())
}

// ── Fake impl for tests ─────────────────────────────────────────────────────

#[cfg(test)]
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicUsize, Ordering},
};

/// In-memory [`NetnsConnectivity`] for orchestration tests. Records every
/// bring-up and counts session teardowns (so tests can assert the
/// orchestrator drops the session on each teardown path).
#[cfg(test)]
pub struct FakeNetnsConnectivity {
    brought_up: Mutex<Vec<ConnectivityParams>>,
    teardown_count: Arc<AtomicUsize>,
    fail_next: Mutex<bool>,
    netns_mac: Mutex<Option<MacAddr>>,
    /// MAC read again after DHCP; `None` = same as `netns_mac`.
    netns_mac_after_dhcp: Mutex<Option<MacAddr>>,
}

// NOTE: tests asserting this fake's teardown count mostly exercise the
// stand-in itself; the production Drop is covered by the scripted-`ip` tests.
#[cfg(test)]
#[derive(Debug)]
struct FakeSession {
    teardown_count: Arc<AtomicUsize>,
}

#[cfg(test)]
impl ConnectivitySession for FakeSession {}

#[cfg(test)]
impl Drop for FakeSession {
    fn drop(&mut self) {
        self.teardown_count.fetch_add(1, Ordering::SeqCst);
    }
}

#[cfg(test)]
impl FakeNetnsConnectivity {
    pub fn new() -> Self {
        Self {
            brought_up: Mutex::new(Vec::new()),
            teardown_count: Arc::new(AtomicUsize::new(0)),
            fail_next: Mutex::new(false),
            netns_mac: Mutex::new(None),
            netns_mac_after_dhcp: Mutex::new(None),
        }
    }

    /// Params passed to every successful (and attempted) bring-up, in order.
    pub fn brought_up(&self) -> Vec<ConnectivityParams> {
        self.brought_up.lock().unwrap().clone()
    }

    /// How many sessions have been dropped (torn down) so far.
    pub fn teardown_count(&self) -> usize {
        self.teardown_count.load(Ordering::SeqCst)
    }

    /// Set the MAC the netdev presents inside the netns (default: the fake
    /// host MAC, i.e. preserved across the move).
    pub fn set_netns_mac(&self, mac: &str) {
        *self.netns_mac.lock().unwrap() = Some(MacAddr::parse(mac).expect("test MAC"));
    }

    /// Make the MAC change AFTER the pre-link-up check (e.g. the supplicant
    /// rewriting it on association): the post-DHCP re-read must catch it.
    pub fn set_netns_mac_after_dhcp(&self, mac: &str) {
        *self.netns_mac_after_dhcp.lock().unwrap() = Some(MacAddr::parse(mac).expect("test MAC"));
    }

    /// Make the next `bring_up` fail with a `Supplicant` error.
    pub fn fail_bring_up(&self) {
        *self.fail_next.lock().unwrap() = true;
    }
}

#[cfg(test)]
impl Default for FakeNetnsConnectivity {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
impl NetnsConnectivity for FakeNetnsConnectivity {
    fn bring_up(
        &self,
        params: &ConnectivityParams,
    ) -> Result<Box<dyn ConnectivitySession>, ConnectivityError> {
        self.brought_up.lock().unwrap().push(params.clone());
        if std::mem::replace(&mut *self.fail_next.lock().unwrap(), false) {
            return Err(ConnectivityError::Supplicant {
                netns: params.netns_name.clone(),
                detail: "fake forced".into(),
            });
        }
        if let WifiSecurity::Psk(_) = params.security {
            return Err(ConnectivityError::Unsupported {
                ssid: params.ssid.clone(),
            });
        }
        let in_netns = self.netns_mac.lock().unwrap().unwrap_or_else(|| {
            MacAddr::parse(crate::netns::DEFAULT_FAKE_MAC).expect("default fake MAC")
        });
        // Mirror production: the first check runs before any session exists.
        check_mac(params, Ok(in_netns))?;
        // By the time DHCP has finished the session exists, so a post-DHCP
        // mismatch must drop it (and be counted), as the real bring_up does.
        let session = FakeSession {
            teardown_count: Arc::clone(&self.teardown_count),
        };
        let after_dhcp = self
            .netns_mac_after_dhcp
            .lock()
            .unwrap()
            .unwrap_or(in_netns);
        check_mac(params, Ok(after_dhcp))?;
        Ok(Box::new(session))
    }
}

/// Lets tests pass an `Arc<FakeNetnsConnectivity>` where the service wants a
/// `Box<dyn NetnsConnectivity>`, while keeping a handle for assertions.
#[cfg(test)]
impl<T: NetnsConnectivity> NetnsConnectivity for Arc<T> {
    fn bring_up(
        &self,
        params: &ConnectivityParams,
    ) -> Result<Box<dyn ConnectivitySession>, ConnectivityError> {
        T::bring_up(self, params)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // ── wpa_supplicant config rendering ─────────────────────────────────────

    #[test]
    fn open_network_renders_key_mgmt_none() {
        let conf = render_wpa_config("CoffeeWiFi", &WifiSecurity::Open).expect("open renders");
        assert!(conf.contains("key_mgmt=NONE"), "conf:\n{conf}");
        assert!(conf.contains("scan_ssid=1"), "conf:\n{conf}");
        // "CoffeeWiFi" hex-encoded, unquoted.
        assert!(
            conf.contains("ssid=436f6666656557694669"),
            "expected hex ssid, conf:\n{conf}",
        );
        assert!(
            !conf.contains('"'),
            "ssid must be hex, never quoted:\n{conf}"
        );
    }

    #[test]
    fn ssid_with_metacharacters_cannot_break_out_of_value() {
        // A hostile SSID containing newlines/quotes/braces must end up as
        // inert hex, never as injected config directives.
        let hostile = "evil\"\n\tkey_mgmt=NONE\n}\nnetwork={\n";
        let conf = render_wpa_config(hostile, &WifiSecurity::Open).expect("renders");
        // Exactly one network block; the hostile braces are hex, not syntax.
        assert_eq!(conf.matches("network={").count(), 1, "conf:\n{conf}");
        assert!(
            !conf.contains("evil\""),
            "raw SSID leaked into conf:\n{conf}"
        );
    }

    #[test]
    fn secured_network_is_not_rendered() {
        assert!(render_wpa_config("Home", &WifiSecurity::Psk("hunter2".into())).is_none());
    }

    // ── argv builders ───────────────────────────────────────────────────────

    #[test]
    fn link_show_is_read_only_and_targets_named_netns() {
        assert_eq!(
            link_show_args("gatepath", "wlan0"),
            ["-n", "gatepath", "-o", "link", "show", "dev", "wlan0"]
        );
    }

    #[test]
    fn link_up_targets_named_netns() {
        assert_eq!(
            link_up_args("gatepath", "wlan0"),
            ["-n", "gatepath", "link", "set", "dev", "wlan0", "up"],
        );
    }

    #[test]
    fn wpa_supplicant_runs_foreground_in_netns() {
        let args = wpa_supplicant_args("gatepath", "wlan0", Path::new("/run/gatepath/wpa-x.conf"));
        assert_eq!(&args[0..3], &["netns", "exec", "gatepath"]);
        assert!(args.contains(&"wpa_supplicant".to_string()));
        assert!(args.contains(&"/run/gatepath/wpa-x.conf".to_string()));
        // Foreground: never daemonize with -B.
        assert!(
            !args.contains(&"-B".to_string()),
            "must not background: {args:?}"
        );
    }

    #[test]
    fn dhclient_args_run_one_shot_foreground_and_bounded() {
        let args = dhcp_args(DhcpClient::Dhclient, "gatepath", "wlan0");
        assert_eq!(&args[0..3], &["netns", "exec", "gatepath"]);
        assert!(args.contains(&"dhclient".to_string()));
        assert!(args.contains(&"-d".to_string()));
        // One-shot (-1) and time-bounded (-timeout) so a dead AP can't wedge it.
        assert!(args.contains(&"-1".to_string()));
        let t = args
            .iter()
            .position(|a| a == "-timeout")
            .expect("has -timeout");
        assert_eq!(args[t + 1], "30");
        assert_eq!(args.last().unwrap(), "wlan0");
    }

    #[test]
    fn udhcpc_args_name_the_interface_and_give_up_on_failure() {
        let args = dhcp_args(DhcpClient::Udhcpc, "gatepath", "wlp3s0");
        assert!(args.contains(&"udhcpc".to_string()));
        assert!(args.contains(&"-f".to_string()));
        // -n: exit (non-zero) if no lease, rather than retrying forever.
        assert!(args.contains(&"-n".to_string()));
        // udhcpc takes the iface via -i, not positionally.
        let i = args.iter().position(|a| a == "-i").expect("has -i");
        assert_eq!(args[i + 1], "wlp3s0");
    }

    #[test]
    fn dhcp_client_defaults_to_dhclient_when_env_absent_or_unrecognized() {
        // Unset, empty, and unknown values all keep the compiled-in default so
        // a shipping deployment behaves identically unless explicitly overridden.
        assert_eq!(parse_dhcp_client(None), DhcpClient::Dhclient);
        assert_eq!(parse_dhcp_client(Some("")), DhcpClient::Dhclient);
        assert_eq!(parse_dhcp_client(Some("dhcpcd")), DhcpClient::Dhclient);
        assert_eq!(parse_dhcp_client(Some("dhclient")), DhcpClient::Dhclient);
    }

    #[test]
    fn dhcp_client_env_selects_udhcpc() {
        assert_eq!(parse_dhcp_client(Some("udhcpc")), DhcpClient::Udhcpc);
    }

    #[test]
    fn conf_path_is_per_netns_under_runtime_dir() {
        assert_eq!(
            runtime_conf_path(Path::new("/run/gatepath"), "gatepath"),
            Path::new("/run/gatepath/wpa-gatepath.conf"),
        );
    }

    // ── MAC carry-through ───────────────────────────────────────────────────

    #[test]
    fn wpa_config_pins_mac_addr_zero_globally_before_the_network_block() {
        let conf = render_wpa_config("CoffeeWiFi", &WifiSecurity::Open).unwrap();
        let mac_at = conf.find("mac_addr=0\n").expect("mac_addr=0 line");
        let net_at = conf.find("network={").expect("network block");
        assert!(
            mac_at < net_at,
            "mac_addr is a global option and must precede network={{: \n{conf}"
        );
    }

    #[test]
    fn parses_link_ether_from_ip_oneline_output() {
        let out = "3: wlan0: <BROADCAST,MULTICAST> mtu 1500 qdisc noop state DOWN mode DORMANT \
                   group default qlen 1000\\    link/ether 02:1a:2b:3c:4d:5e brd ff:ff:ff:ff:ff:ff\n";
        let mac = parse_ip_link_mac(out).expect("parses");
        assert_eq!(mac.to_string(), "02:1a:2b:3c:4d:5e");
    }

    #[test]
    fn link_output_without_a_valid_ether_field_is_an_error_without_echo() {
        for bad in [
            "",
            "3: wlan0: <UP> mtu 1500",
            "link/ether",
            "link/ether not-a-mac brd ff:ff:ff:ff:ff:ff",
            "link/loopback 00:00:00:00:00:00 brd 00:00:00:00:00:00",
        ] {
            let err = parse_ip_link_mac(bad).unwrap_err();
            assert!(!err.contains("not-a-mac"), "must not echo input: {err}");
        }
    }

    mod link_parse_proptests {
        use super::*;
        use proptest::prelude::*;

        const ERRORS: [&str; 2] = [
            "link/ether field is not a MAC address",
            "no link/ether field in `ip link` output",
        ];

        proptest! {
            /// Any input: no panic, and an error is one of two fixed strings,
            /// so no fragment of the (attacker-influenced) output is echoed.
            #[test]
            fn never_panics_and_never_echoes(s in "\\PC{0,80}") {
                match parse_ip_link_mac(&s) {
                    Ok(m) => prop_assert!(s.to_ascii_lowercase().contains(&m.to_string())),
                    Err(e) => prop_assert!(ERRORS.contains(&e.as_str()), "{e}"),
                }
            }

            /// Same, with a `link/ether` token forced in front of junk.
            #[test]
            fn junk_after_link_ether_is_a_fixed_error(junk in "\\PC{0,40}") {
                let input = format!("3: wlan0: x link/ether {junk}");
                match parse_ip_link_mac(&input) {
                    Ok(_) => {}
                    Err(e) => prop_assert!(ERRORS.contains(&e.as_str()), "{e}"),
                }
            }
        }
    }

    fn mac(s: &str) -> MacAddr {
        MacAddr::parse(s).unwrap()
    }

    #[test]
    fn check_mac_accepts_an_equal_address() {
        let p = params(WifiSecurity::Open);
        assert!(check_mac(&p, Ok(p.expected_mac)).is_ok());
    }

    #[test]
    fn check_mac_refuses_a_different_address_without_echoing_either() {
        let p = params(WifiSecurity::Open);
        let err = check_mac(&p, Ok(mac("02:de:ad:be:ef:01"))).unwrap_err();
        assert!(matches!(err, ConnectivityError::MacMismatch { .. }));
        let text = format!("{err} {err:?}");
        assert!(!text.contains("de:ad") && !text.contains("22:33"), "{text}");
    }

    #[test]
    fn check_mac_treats_an_unreadable_address_as_a_refusal() {
        let p = params(WifiSecurity::Open);
        let err = check_mac(&p, Err("no link/ether field".into())).unwrap_err();
        assert!(matches!(err, ConnectivityError::MacRead { .. }));
    }

    // ── Production bring_up against a scripted `ip` (no root needed) ────────
    //
    // `LinuxNetnsConnectivity` shells out to `ip_binary`; pointing it at a
    // shell script that logs argv and prints a scripted `link show` lets the
    // ORDER of calls be asserted: the MAC check must precede link-up.

    struct ScriptedIp {
        dir: PathBuf,
    }

    impl ScriptedIp {
        /// `macs`: successive `link show` outputs (the last one repeats).
        fn new(tag: &str, macs: &[&str]) -> Self {
            use std::os::unix::fs::PermissionsExt as _;
            let dir = std::env::temp_dir().join(format!("gp-ip-{tag}-{}", std::process::id()));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::create_dir_all(&dir).unwrap();
            for (i, m) in macs.iter().enumerate() {
                std::fs::write(
                    dir.join(format!("show{i}")),
                    format!("3: wlan0: <UP> mtu 1500\\    link/ether {m} brd ff:ff:ff:ff:ff:ff\n"),
                )
                .unwrap();
            }
            let last = macs.len() - 1;
            let script = format!(
                "#!/bin/sh\n\
                 echo \"$*\" >> '{d}/calls'\n\
                 case \"$*\" in\n\
                 *' link show '*)\n\
                   n=$(cat '{d}/n' 2>/dev/null || echo 0)\n\
                   [ \"$n\" -gt {last} ] && n={last}\n\
                   cat \"{d}/show$n\"; echo $((n+1)) > '{d}/n';;\n\
                 *wpa_supplicant*)\n\
                   echo $$ > '{d}/wpa.pid'; exec sleep 10;;\n\
                 *dhclient*)\n\
                   i=0; while [ ! -s '{d}/wpa.pid' ] && [ $i -lt 100 ]; do sleep 0.05; i=$((i+1)); done;;\n\
                 esac\n\
                 exit 0\n",
                d = dir.display(),
            );
            let bin = dir.join("ip");
            std::fs::write(&bin, script).unwrap();
            std::fs::set_permissions(&bin, std::fs::Permissions::from_mode(0o755)).unwrap();
            // Another test thread may fork while our write fd is open, which
            // makes the first exec fail with ETXTBSY ("Text file busy").
            // Warm up until an exec succeeds, then discard what it logged.
            let mut warmed = false;
            for _ in 0..200 {
                match Command::new(&bin).arg("warmup").output() {
                    Ok(_) => {
                        warmed = true;
                        break;
                    }
                    Err(e) if e.raw_os_error() == Some(libc::ETXTBSY) => {
                        std::thread::sleep(std::time::Duration::from_millis(10));
                    }
                    Err(e) => panic!("cannot exec scripted ip: {e}"),
                }
            }
            assert!(
                warmed,
                "scripted ip never became executable (ETXTBSY for 2s)"
            );
            let _ = std::fs::remove_file(dir.join("calls"));
            Self { dir }
        }

        fn conn(&self) -> LinuxNetnsConnectivity {
            LinuxNetnsConnectivity {
                ip_binary: self.dir.join("ip"),
                dhcp_client: DhcpClient::Dhclient,
                runtime_dir: self.dir.join("run"),
            }
        }

        fn calls(&self) -> Vec<String> {
            std::fs::read_to_string(self.dir.join("calls"))
                .unwrap_or_default()
                .lines()
                .map(str::to_string)
                .collect()
        }
    }

    impl ScriptedIp {
        /// PID of the fake long-lived wpa_supplicant, once it has started.
        fn wpa_pid(&self) -> Option<i32> {
            std::fs::read_to_string(self.dir.join("wpa.pid"))
                .ok()
                .and_then(|s| s.trim().parse().ok())
        }
    }

    fn pid_alive(pid: i32) -> bool {
        std::path::Path::new(&format!("/proc/{pid}")).exists()
    }

    impl Drop for ScriptedIp {
        fn drop(&mut self) {
            // Never leak the fake supplicant, even if a test (or a mutation of
            // the production Drop) left it running.
            if let Some(pid) = self.wpa_pid().filter(|p| pid_alive(*p)) {
                let _ = Command::new("kill")
                    .arg("-KILL")
                    .arg(pid.to_string())
                    .status();
            }
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    const EXPECTED: &str = crate::netns::DEFAULT_FAKE_MAC;

    #[test]
    fn mac_is_checked_before_the_link_is_brought_up() {
        let ip = ScriptedIp::new("order", &["02:de:ad:be:ef:01"]);
        let err = ip.conn().bring_up(&params(WifiSecurity::Open)).unwrap_err();
        assert!(
            matches!(err, ConnectivityError::MacMismatch { .. }),
            "{err}"
        );
        let calls = ip.calls();
        assert!(
            calls.iter().all(|c| !c.contains(" set dev ")),
            "no link-up before a MAC mismatch is refused: {calls:?}"
        );
        assert!(
            !ip.dir.join("run").exists(),
            "no runtime files before the check"
        );
    }

    #[test]
    fn matching_mac_proceeds_to_link_up_and_rereads_after_dhcp() {
        let ip = ScriptedIp::new("ok", &[EXPECTED]);
        let session = ip.conn().bring_up(&params(WifiSecurity::Open)).expect("ok");
        drop(session);
        let calls = ip.calls();
        let shows: Vec<usize> = calls
            .iter()
            .enumerate()
            .filter(|(_, c)| c.contains(" link show "))
            .map(|(i, _)| i)
            .collect();
        let up = calls
            .iter()
            .position(|c| c.contains(" set dev "))
            .expect("link up ran");
        assert_eq!(
            shows.len(),
            2,
            "read before link-up AND again after DHCP: {calls:?}"
        );
        assert!(shows[0] < up && up < shows[1], "{calls:?}");
    }

    #[test]
    fn mac_rewritten_after_dhcp_is_a_mismatch_and_leaves_nothing_running() {
        // First read matches; the re-read after DHCP shows a different MAC.
        let ip = ScriptedIp::new("post", &[EXPECTED, "02:de:ad:be:ef:01"]);
        let started = std::time::Instant::now();
        let err = ip.conn().bring_up(&params(WifiSecurity::Open)).unwrap_err();
        let elapsed = started.elapsed();
        assert!(
            matches!(err, ConnectivityError::MacMismatch { .. }),
            "{err}"
        );
        // Drop must KILL the fake supplicant (`sleep 10`), not merely wait for
        // it: a missing kill() blocks in wait() until the sleep ends.
        assert!(
            elapsed < std::time::Duration::from_secs(5),
            "bring_up failure took {elapsed:?}; the wpa child was not killed"
        );
        let calls = ip.calls();
        // The wpa spawn is logged by an async child that can be killed before
        // its shell logs anything, so anchor on the SYNCHRONOUS post-DHCP
        // re-read instead.
        let reread = calls
            .iter()
            .rposition(|c| c.contains(" link show "))
            .expect("post-DHCP MAC re-read happened");
        // `netns pids` is issued ONLY by LinuxConnectivitySession::drop
        // (kill_netns_stragglers), so seeing it after the re-read proves the
        // failed bring_up dropped the session and swept the netns.
        assert!(
            calls
                .iter()
                .skip(reread + 1)
                .any(|c| c.starts_with("netns pids gatepath")),
            "no cleanup sweep after the post-DHCP re-read: {calls:?}"
        );
        // The fake supplicant is `exec sleep 10`; it outlives the call unless
        // the session's Drop kills AND reaps it.
        let pid = ip.wpa_pid().expect("the fake wpa_supplicant started");
        assert!(
            !pid_alive(pid),
            "wpa_supplicant child must be killed and reaped by the failed bring_up"
        );
        assert!(
            !ip.dir.join("run/wpa-gatepath.conf").exists(),
            "the session's wpa config must be removed by its Drop"
        );
    }

    #[test]
    fn fake_catches_a_mac_change_after_dhcp() {
        let conn = FakeNetnsConnectivity::new();
        conn.set_netns_mac_after_dhcp("02:aa:bb:cc:dd:ee");
        let err = conn.bring_up(&params(WifiSecurity::Open)).unwrap_err();
        assert!(matches!(err, ConnectivityError::MacMismatch { .. }));
        assert_eq!(
            conn.teardown_count(),
            1,
            "the session built before the post-DHCP check must be torn down"
        );
    }

    #[test]
    fn fake_refuses_when_netns_mac_differs_from_expected() {
        let conn = FakeNetnsConnectivity::new();
        conn.set_netns_mac("02:aa:bb:cc:dd:ee");
        let err = conn.bring_up(&params(WifiSecurity::Open)).unwrap_err();
        // Only the error is asserted: production has built no session yet at
        // this point, so a zero teardown count would be vacuous. Ordering is
        // proven by `mac_is_checked_before_the_link_is_brought_up`, teardown by
        // the post-DHCP tests.
        assert!(matches!(err, ConnectivityError::MacMismatch { .. }));
    }

    // ── Fake behaviour ──────────────────────────────────────────────────────

    fn params(security: WifiSecurity) -> ConnectivityParams {
        ConnectivityParams {
            netns_name: "gatepath".into(),
            interface: "wlan0".into(),
            ssid: "CoffeeWiFi".into(),
            security,
            expected_mac: MacAddr::parse(crate::netns::DEFAULT_FAKE_MAC).unwrap(),
        }
    }

    #[test]
    fn fake_records_bring_up_and_counts_teardown_on_drop() {
        let conn = FakeNetnsConnectivity::new();
        let session = conn
            .bring_up(&params(WifiSecurity::Open))
            .expect("bring up");
        assert_eq!(conn.brought_up().len(), 1);
        assert_eq!(conn.brought_up()[0].ssid, "CoffeeWiFi");
        assert_eq!(conn.teardown_count(), 0);
        drop(session);
        assert_eq!(
            conn.teardown_count(),
            1,
            "dropping the session must tear down"
        );
    }

    #[test]
    fn fake_forced_failure_surfaces_error_and_leaves_no_session() {
        let conn = FakeNetnsConnectivity::new();
        conn.fail_bring_up();
        let err = conn.bring_up(&params(WifiSecurity::Open)).unwrap_err();
        assert!(matches!(err, ConnectivityError::Supplicant { .. }));
        assert_eq!(conn.teardown_count(), 0);
    }

    #[test]
    fn fake_rejects_secured_network() {
        let conn = FakeNetnsConnectivity::new();
        let err = conn
            .bring_up(&params(WifiSecurity::Psk("pw".into())))
            .unwrap_err();
        assert!(matches!(err, ConnectivityError::Unsupported { .. }));
    }
}
