//! Kernel-sourced Ethernet MAC address, parsed once at the boundary.
//!
//! The helper never *writes* a MAC. It only reads the address the kernel
//! reports for the Wi-Fi netdev before the PHY move and again inside the
//! netns, and refuses the session if the two differ (the captive portal
//! authorises the MAC it saw at sign-in, so a changed MAC would silently drop
//! the session). The raw value must never reach a log or audit entry; only the
//! derived booleans do.

use std::fmt;

use thiserror::Error;

/// A 48-bit MAC address.
#[derive(Clone, Copy, PartialEq, Eq)]
pub struct MacAddr([u8; 6]);

#[derive(Debug, Error, PartialEq, Eq)]
#[error("not a colon-separated 6-octet MAC address")]
pub struct MacParseError;

impl MacAddr {
    /// Parse `aa:bb:cc:dd:ee:ff` (exactly six two-digit hex octets separated
    /// by single colons). Everything else is rejected, including surrounding
    /// whitespace: callers trim the sysfs newline themselves.
    ///
    /// # Errors
    ///
    /// [`MacParseError`] for any other shape.
    pub fn parse(s: &str) -> Result<Self, MacParseError> {
        let bytes = s.as_bytes();
        // 6 octets * 2 digits + 5 separators. Checking the length first also
        // bounds the loop below on hostile input.
        if bytes.len() != 17 {
            return Err(MacParseError);
        }
        let mut octets = [0u8; 6];
        for (i, octet) in octets.iter_mut().enumerate() {
            let at = i * 3;
            if i > 0 && bytes[at - 1] != b':' {
                return Err(MacParseError);
            }
            let hi = hex_digit(bytes[at]).ok_or(MacParseError)?;
            let lo = hex_digit(bytes[at + 1]).ok_or(MacParseError)?;
            *octet = hi << 4 | lo;
        }
        Ok(Self(octets))
    }

    /// The locally-administered bit (`0x02` of the first octet). Set for
    /// randomised and NetworkManager-generated addresses.
    #[must_use]
    pub fn is_locally_administered(&self) -> bool {
        self.0[0] & 0x02 != 0
    }
}

impl fmt::Display for MacAddr {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let [a, b, c, d, e, g] = self.0;
        write!(f, "{a:02x}:{b:02x}:{c:02x}:{d:02x}:{e:02x}:{g:02x}")
    }
}

fn hex_digit(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

/// Deliberately does not print the address: a stray `{:?}` must not leak it.
impl fmt::Debug for MacAddr {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("MacAddr(<redacted>)")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_canonical_lowercase() {
        let m = MacAddr::parse("02:1a:2b:3c:4d:5e").expect("valid");
        assert_eq!(m.to_string(), "02:1a:2b:3c:4d:5e");
    }

    #[test]
    fn uppercase_is_canonicalised_to_lowercase() {
        let m = MacAddr::parse("AA:BB:CC:DD:EE:FF").expect("valid");
        assert_eq!(m.to_string(), "aa:bb:cc:dd:ee:ff");
    }

    #[test]
    fn rejects_everything_that_is_not_six_colon_hex_octets() {
        for bad in [
            "",
            "aa:bb:cc:dd:ee",
            "aa:bb:cc:dd:ee:ff:00",
            "aa-bb-cc-dd-ee-ff",
            "aabb.ccdd.eeff",
            "aabbccddeeff",
            "aa:bb:cc:dd:ee:f",
            "aa:bb:cc:dd:ee:fff",
            "aa:bb:cc:dd:ee:gg",
            "aa:bb:cc:dd:ee:ff\n",
            " aa:bb:cc:dd:ee:ff",
            "+a:bb:cc:dd:ee:ff",
            "aa::bb:cc:dd:ee:ff",
            "aa:bb:cc:dd:ee:\u{ff}\u{ff}",
        ] {
            assert!(MacAddr::parse(bad).is_err(), "must reject {bad:?}");
        }
    }

    #[test]
    fn locally_administered_bit_is_0x02_of_first_octet() {
        assert!(
            MacAddr::parse("02:00:00:00:00:00")
                .unwrap()
                .is_locally_administered()
        );
        assert!(
            MacAddr::parse("fe:00:00:00:00:00")
                .unwrap()
                .is_locally_administered()
        );
        assert!(
            !MacAddr::parse("00:11:22:33:44:55")
                .unwrap()
                .is_locally_administered()
        );
        // Multicast bit (0x01) alone is not the local bit.
        assert!(
            !MacAddr::parse("01:00:00:00:00:00")
                .unwrap()
                .is_locally_administered()
        );
    }

    #[test]
    fn debug_never_prints_the_address() {
        let m = MacAddr::parse("02:1a:2b:3c:4d:5e").unwrap();
        assert!(!format!("{m:?}").contains("1a"));
    }

    mod proptests {
        use super::*;
        use proptest::prelude::*;

        proptest! {
            #[test]
            fn display_parse_round_trips(octets in any::<[u8; 6]>()) {
                let text = octets
                    .iter()
                    .map(|b| format!("{b:02x}"))
                    .collect::<Vec<_>>()
                    .join(":");
                let m = MacAddr::parse(&text).unwrap();
                prop_assert_eq!(m.to_string(), text.clone());
                prop_assert_eq!(MacAddr::parse(&m.to_string()).unwrap(), m);
            }

            #[test]
            fn arbitrary_text_never_panics_and_only_canonical_shapes_parse(s in "\\PC{0,40}") {
                if let Ok(m) = MacAddr::parse(&s) {
                    prop_assert_eq!(m.to_string(), s.to_ascii_lowercase());
                    prop_assert_eq!(s.len(), 17);
                }
            }

            /// Distinct addresses never render to the same text.
            #[test]
            fn display_is_injective(a in any::<[u8; 6]>(), b in any::<[u8; 6]>()) {
                prop_assume!(a != b);
                prop_assert_ne!(MacAddr(a).to_string(), MacAddr(b).to_string());
            }

            /// One character replaced by a non-hex, non-matching one -> Err.
            #[test]
            fn one_corrupted_character_is_rejected(
                octets in any::<[u8; 6]>(),
                at in 0usize..17,
                bad in prop::sample::select(vec!['g', 'Z', ' ', '-', '.', '\n', 'x', '+', '\u{ff}']),
            ) {
                let mut chars: Vec<char> = MacAddr(octets).to_string().chars().collect();
                prop_assume!(chars[at] != bad);
                chars[at] = bad;
                let mutated: String = chars.into_iter().collect();
                prop_assert!(MacAddr::parse(&mutated).is_err(), "{mutated:?}");
            }

            /// A separator swapped for any other character -> Err.
            #[test]
            fn wrong_separator_is_rejected(
                octets in any::<[u8; 6]>(),
                sep in 0usize..5,
                other in prop::sample::select(vec!['-', '.', ' ', '_', ';', '0', 'a']),
            ) {
                let mut chars: Vec<char> = MacAddr(octets).to_string().chars().collect();
                chars[sep * 3 + 2] = other;
                let mutated: String = chars.into_iter().collect();
                prop_assert!(MacAddr::parse(&mutated).is_err(), "{mutated:?}");
            }

            /// Truncated or extended valid text -> Err.
            #[test]
            fn wrong_length_is_rejected(
                octets in any::<[u8; 6]>(),
                cut in 1usize..17,
                extra in "[0-9a-f:]{1,6}",
            ) {
                let text = MacAddr(octets).to_string();
                prop_assert!(MacAddr::parse(&text[..text.len() - cut]).is_err());
                let appended = format!("{}{}", text, extra);
                let prepended = format!("{}{}", extra, text);
                prop_assert!(MacAddr::parse(&appended).is_err());
                prop_assert!(MacAddr::parse(&prepended).is_err());
            }
        }
    }
}
