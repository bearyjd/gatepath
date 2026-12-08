# Security Policy

Gatepath is a security-focused captive-portal handler, so vulnerability
reports are taken seriously.

## Supported versions

Only the latest release receives security fixes. Please reproduce against the
latest release (or current `main`) before reporting.

## Reporting a vulnerability

Use GitHub private vulnerability reporting: open the repository's **Security**
tab and choose **Report a vulnerability**.

If you do not see that button, private reporting has not been switched on for the
repository yet. In that case open a public issue that says only "I have a
security report and need a private channel", with **no details**, and the
maintainer will arrange one.

**Do not open a public issue, pull request or discussion for a vulnerability.**
Public reports expose users before a fix exists.

## In scope

- The Android app (`android/`)
- The desktop app (`desktop/`)
- The privileged netns helper (`desktop/gatepath-netns-helper/`), which is the
  most sensitive component: it runs with elevated privilege and validates
  untrusted input at its boundary
- Audit-log handling and anything that could leak data off the device, for
  example in a shared diagnostics bundle

Out of scope: the mock portal (`mockportal/`), which is a test fixture and
must only be bound to loopback, and the test harnesses under `tests/`.

## What to include

- Affected platform, app version and OS/Android version
- Steps to reproduce, or a proof of concept
- What an attacker needs (network position, privileges) and what they gain
- Any logs or audit entries, with personal data removed

## What to expect

This is a solo-maintained project. Responses are best-effort and there is no
SLA. I aim to acknowledge a report within about a week, and to coordinate a
fix and disclosure timeline with you. Credit is given on request.

## Threat model and non-goals

See [`docs/SECURITY_MODEL.md`](docs/SECURITY_MODEL.md) for what Gatepath
protects and what it does not. Documented non-goals are not vulnerabilities.
Gatepath observes and allows trackers and off-domain requests during
sign-in. Desktop portal traffic uses the host route when a Flatpak install
has no reachable host helper. Reports that show a documented guarantee
failing are in scope.
