//! Wire tests for the helper's `NetworkManager` reads: the production
//! [`NMCaptiveCheck`] against a python-dbusmock service on a private bus, so a
//! misspelt property or wrong type fails here. The unit tests cannot see that:
//! they use `FakeCaptiveCheck`.
//!
//! `#[ignore]`d only so that `cargo test` works without python-dbusmock; no
//! privilege is needed. CI runs them in `desktop.yml`'s `rust-helper` job:
//!
//! ```bash
//! cargo test --test nm_wire -- --include-ignored
//! ```

mod mock_nm;

use std::io;
use std::sync::{Arc, Mutex};

use gatepath_netns_helper::network_manager::{
    ApState, CaptiveStateChecker, NMCaptiveCheck, NMError,
};
use mock_nm::{AccessPoint, Device, MockNm};

// `NMConnectivityState`
const UNKNOWN: u32 = 0;
const PORTAL: u32 = 2;
const LIMITED: u32 = 3;
const FULL: u32 = 4;

// `NM80211ApFlags` / `NM80211ApSecurityFlags`
const PRIVACY: u32 = 0x1;
const KEY_MGMT_PSK: u32 = 0x100;

const IFACE: &str = "wlan0";
const SSID: &[u8] = b"Cafe WiFi";

fn access_point(flags: u32, wpa: u32, rsn: u32) -> AccessPoint {
    AccessPoint {
        ssid: SSID,
        flags,
        wpa,
        rsn,
    }
}

/// `IFACE` listed after a wired device that must be skipped over. The wired
/// device's answers differ from every expectation, so reading it by mistake
/// fails the test.
fn mock_with(ip4: u32, ip6: u32, ap: Option<AccessPoint>) -> (MockNm, NMCaptiveCheck) {
    let mock = MockNm::start(&[
        Device {
            interface: "eth0",
            ip4: LIMITED,
            ip6: LIMITED,
            ap: None,
        },
        Device {
            interface: IFACE,
            ip4,
            ip6,
            ap,
        },
    ]);
    let nm = NMCaptiveCheck::with_connection(mock.connection());
    (mock, nm)
}

fn ap_state(flags: u32, wpa: u32, rsn: u32) -> Result<ApState, NMError> {
    let (_mock, nm) = mock_with(PORTAL, FULL, Some(access_point(flags, wpa, rsn)));
    nm.active_ap_state(IFACE)
}

fn expected(is_open: bool) -> Result<ApState, NMError> {
    Ok(ApState {
        ssid: "Cafe WiFi".to_string(),
        is_open,
    })
}

fn captive(ip4: u32) -> Result<bool, NMError> {
    let (_mock, nm) = mock_with(ip4, FULL, None);
    nm.is_captive(IFACE)
}

#[test]
#[ignore = "needs dbus-daemon + python-dbusmock"]
fn open_access_point_is_open() {
    assert_eq!(ap_state(0, 0, 0), expected(true));
}

// Each secured case sets exactly one of the three properties, so that property
// alone has to make the network secured.

#[test]
#[ignore = "needs dbus-daemon + python-dbusmock"]
fn wep_privacy_flag_alone_is_secured() {
    assert_eq!(ap_state(PRIVACY, 0, 0), expected(false));
}

#[test]
#[ignore = "needs dbus-daemon + python-dbusmock"]
fn wpa_flags_alone_are_secured() {
    assert_eq!(ap_state(0, KEY_MGMT_PSK, 0), expected(false));
}

#[test]
#[ignore = "needs dbus-daemon + python-dbusmock"]
fn rsn_flags_alone_are_secured() {
    assert_eq!(ap_state(0, 0, KEY_MGMT_PSK), expected(false));
}

#[test]
#[ignore = "needs dbus-daemon + python-dbusmock"]
fn root_active_access_point_path_is_not_associated() {
    let (_mock, nm) = mock_with(PORTAL, FULL, None);
    assert_eq!(
        nm.active_ap_state(IFACE),
        Err(NMError::NotAssociated(IFACE.to_string()))
    );
}

#[test]
#[ignore = "needs dbus-daemon + python-dbusmock"]
fn unknown_interface_is_not_found() {
    let (_mock, nm) = mock_with(PORTAL, FULL, Some(access_point(0, 0, 0)));
    let not_found = NMError::InterfaceNotFound("wlan9".to_string());
    assert_eq!(nm.is_captive("wlan9"), Err(not_found));
    assert_eq!(
        nm.active_ap_state("wlan9"),
        Err(NMError::InterfaceNotFound("wlan9".to_string()))
    );
}

#[test]
#[ignore = "needs dbus-daemon + python-dbusmock"]
fn portal_connectivity_is_captive() {
    assert_eq!(captive(PORTAL), Ok(true));
}

#[test]
#[ignore = "needs dbus-daemon + python-dbusmock"]
fn full_and_limited_connectivity_are_not_captive() {
    assert_eq!(captive(FULL), Ok(false));
    assert_eq!(captive(LIMITED), Ok(false));
}

#[test]
#[ignore = "needs dbus-daemon + python-dbusmock"]
fn unknown_connectivity_is_pending() {
    assert_eq!(captive(UNKNOWN), Err(NMError::Pending(IFACE.to_string())));
}

#[derive(Clone, Default)]
struct Captured(Arc<Mutex<Vec<u8>>>);

impl io::Write for Captured {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        self.0.lock().expect("log buffer").extend_from_slice(buf);
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

// `Ip6Connectivity` never changes the answer; the log line is its only effect.
#[test]
#[ignore = "needs dbus-daemon + python-dbusmock"]
fn ipv6_only_portal_is_refused_and_logged() {
    let (_mock, nm) = mock_with(FULL, PORTAL, None);
    let log = Captured::default();
    let writer = log.clone();
    let subscriber = tracing_subscriber::fmt()
        .with_writer(move || writer.clone())
        .finish();

    let answer = tracing::subscriber::with_default(subscriber, || nm.is_captive(IFACE));

    assert_eq!(answer, Ok(false));
    let log = String::from_utf8(log.0.lock().expect("log buffer").clone()).expect("UTF-8 log");
    assert!(log.contains("IPv6-only captive portal"), "log was: {log:?}");
}
