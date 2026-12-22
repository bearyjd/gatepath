//! A python-dbusmock `NetworkManager` on a private `dbus-daemon`. No root, and
//! the host's system bus is never touched.
//!
//! Needs `dbus-daemon` on PATH and a Python that can `import dbusmock`
//! (`python3`, or the interpreter named by `GATEPATH_DBUSMOCK_PYTHON`). A
//! missing dependency panics: there is deliberately no skip path.

use std::collections::HashMap;
use std::io::{BufRead, BufReader};
use std::process::{Child, Command, Stdio};
use std::thread::sleep;
use std::time::{Duration, Instant};

use zbus::blocking::{Connection, Proxy, connection::Builder, fdo::DBusProxy};
use zbus::zvariant::{ObjectPath, Value};

const NM: &str = "org.freedesktop.NetworkManager";
const NM_PATH: &str = "/org/freedesktop/NetworkManager";
const DEVICE: &str = "org.freedesktop.NetworkManager.Device";
const WIRELESS: &str = "org.freedesktop.NetworkManager.Device.Wireless";
const ACCESS_POINT: &str = "org.freedesktop.NetworkManager.AccessPoint";
const MOCK: &str = "org.freedesktop.DBus.Mock";

/// Kills and reaps the process on drop, so a failing test leaves nothing behind.
struct Reaped(Child);

impl Drop for Reaped {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

pub struct Device {
    pub interface: &'static str,
    pub ip4: u32,
    pub ip6: u32,
    /// `None` publishes `/`, NetworkManager's "not associated".
    pub ap: Option<AccessPoint>,
}

pub struct AccessPoint {
    pub ssid: &'static [u8],
    pub flags: u32,
    pub wpa: u32,
    pub rsn: u32,
}

pub struct MockNm {
    address: String,
    conn: Connection,
    // Field order is drop order: the mock goes before the bus it is on.
    _mock: Reaped,
    _daemon: Reaped,
}

impl MockNm {
    /// Start a bus and a mock publishing `devices`, in `GetDevices` order.
    pub fn start(devices: &[Device]) -> Self {
        let mut daemon = Reaped(
            Command::new("dbus-daemon")
                .args(["--session", "--nofork", "--print-address"])
                .stdout(Stdio::piped())
                .spawn()
                .expect("spawn dbus-daemon (is it installed?)"),
        );
        let mut address = String::new();
        BufReader::new(daemon.0.stdout.take().expect("piped stdout"))
            .read_line(&mut address)
            .expect("read the bus address");
        let address = address.trim().to_string();
        assert!(!address.is_empty(), "dbus-daemon printed no address");

        let python =
            std::env::var("GATEPATH_DBUSMOCK_PYTHON").unwrap_or_else(|_| "python3".to_string());
        let mock = Reaped(
            Command::new(&python)
                .args(["-m", "dbusmock", "--system", NM, NM_PATH, NM])
                .env("DBUS_SYSTEM_BUS_ADDRESS", &address)
                .stdout(Stdio::null())
                .spawn()
                .unwrap_or_else(|e| panic!("spawn {python} -m dbusmock: {e}")),
        );
        let conn = connect(&address);
        let mut this = Self {
            address,
            conn,
            _mock: mock,
            _daemon: daemon,
        };
        this.wait_for_name();
        this.publish(devices);
        this
    }

    /// A fresh client connection to the private bus, for the code under test.
    pub fn connection(&self) -> Connection {
        connect(&self.address)
    }

    fn wait_for_name(&mut self) {
        let bus = DBusProxy::new(&self.conn).expect("bus proxy");
        let deadline = Instant::now() + Duration::from_secs(20);
        while !bus
            .name_has_owner(NM.try_into().expect("bus name"))
            .expect("NameHasOwner")
        {
            let exited = self._mock.0.try_wait().expect("poll the mock");
            assert!(
                exited.is_none(),
                "python-dbusmock exited ({exited:?}); is `dbusmock` importable?"
            );
            assert!(Instant::now() < deadline, "python-dbusmock never took {NM}");
            sleep(Duration::from_millis(20));
        }
    }

    fn publish(&self, devices: &[Device]) {
        let mut paths = Vec::new();
        for (index, device) in devices.iter().enumerate() {
            let path = format!("{NM_PATH}/Devices/{index}");
            let ap_path = match &device.ap {
                Some(ap) => {
                    let ap_path = format!("{NM_PATH}/AccessPoint/{index}");
                    self.add_object(
                        &ap_path,
                        ACCESS_POINT,
                        HashMap::from([
                            ("Ssid", Value::from(ap.ssid.to_vec())),
                            ("Flags", Value::from(ap.flags)),
                            ("WpaFlags", Value::from(ap.wpa)),
                            ("RsnFlags", Value::from(ap.rsn)),
                        ]),
                    );
                    ap_path
                }
                None => "/".to_string(),
            };
            self.add_object(
                &path,
                DEVICE,
                HashMap::from([
                    ("Interface", Value::from(device.interface)),
                    ("Ip4Connectivity", Value::from(device.ip4)),
                    ("Ip6Connectivity", Value::from(device.ip6)),
                ]),
            );
            let ap_path = ObjectPath::try_from(ap_path).expect("AP path");
            self.mock_at(&path)
                .call_method(
                    "AddProperties",
                    &(
                        WIRELESS,
                        HashMap::from([("ActiveAccessPoint", Value::from(ap_path))]),
                    ),
                )
                .expect("AddProperties");
            paths.push(format!("'{path}'"));
        }
        let code = format!("ret = [{}]", paths.join(", "));
        self.mock_at(NM_PATH)
            .call_method("AddMethod", &(NM, "GetDevices", "", "ao", code))
            .expect("AddMethod");
    }

    fn add_object(&self, path: &str, interface: &str, properties: HashMap<&str, Value<'_>>) {
        let no_methods: Vec<(&str, &str, &str, &str)> = Vec::new();
        self.mock_at(NM_PATH)
            .call_method("AddObject", &(path, interface, properties, no_methods))
            .expect("AddObject");
    }

    fn mock_at<'a>(&self, path: &'a str) -> Proxy<'a> {
        Proxy::new(&self.conn, NM, path, MOCK).expect("mock control proxy")
    }
}

fn connect(address: &str) -> Connection {
    Builder::address(address)
        .expect("parse the bus address")
        .build()
        .expect("connect to the private bus")
}
