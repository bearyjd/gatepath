"""The hwsim MAC assertion pass, tested without root or a radio.

`tests/e2e-hwsim/assert_mac.py` re-reads artifacts the privileged run pulled
(host sysfs MAC, in-netns MAC from the runner verdict, the AP's station list)
and asserts on those directly, per the repo's separate-assertion-pass rule. The
hwsim run itself cannot execute in a sandbox, so the decision logic is pinned
here against synthetic artifacts, including the failure shapes it must catch.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO_ROOT / "tests" / "e2e-hwsim" / "assert_mac.py"

_spec = importlib.util.spec_from_file_location("assert_mac", SCRIPT)
assert _spec and _spec.loader
assert_mac = importlib.util.module_from_spec(_spec)
sys.modules["assert_mac"] = assert_mac
_spec.loader.exec_module(assert_mac)

X = "02:11:22:33:44:55"
Y = "02:aa:bb:cc:dd:ee"


def _run(profile: str, *, before=X, netns=X, during=(X,), after=X, **over):
    # `policy` is what the APP's own NM read (take_snapshot) recorded before
    # SetupCaptive; None for the unset `default` profile.
    b = {
        "host_mac": before,
        "ap_stations": [before],
        "policy": None if profile == "default" else profile,
    }
    a = {"host_mac": after, "nm_hwaddr": after, "ap_stations": [after]}
    b.update(over.get("before_extra", {}))
    a.update(over.get("after_extra", {}))
    return assert_mac.evaluate(profile, b, netns, list(during), a)


def _failed(checks) -> set[str]:
    return {c.name for c in checks if not c.ok}


@pytest.mark.parametrize("profile", ["default", "preserve", "stable", "permanent"])
def test_equal_macs_pass_for_non_random_profiles(profile: str) -> None:
    checks = _run(profile)
    assert checks, "must evaluate something"
    assert _failed(checks) == set()


def test_random_profile_passes_only_when_handoff_changes_and_warns() -> None:
    checks = _run("random", after=Y)
    assert _failed(checks) == set()
    assert any(c.name == "handoff_warning" and c.ok for c in checks)


def test_random_profile_whose_mac_did_not_change_fails_the_matrix() -> None:
    assert "random_changes_on_handoff" in _failed(_run("random", after=X))


@pytest.mark.parametrize("profile", ["preserve", "stable", "permanent", "default"])
def test_non_random_profile_that_changed_fails(profile: str) -> None:
    assert "mac_equal_after_handoff" in _failed(_run(profile, after=Y))


def test_netns_mac_mismatch_fails() -> None:
    assert "mac_equal_in_netns" in _failed(_run("stable", netns=Y))


def test_missing_netns_mac_is_a_failure_not_a_skip() -> None:
    assert "mac_equal_in_netns" in _failed(_run("stable", netns=""))


def test_gateway_seeing_a_second_identity_during_the_session_fails() -> None:
    assert "gateway_saw_one_identity_in_netns" in _failed(
        _run("stable", during=(X, Y))
    )


def test_gateway_seeing_nobody_during_the_session_is_not_a_pass() -> None:
    assert "gateway_saw_one_identity_in_netns" in _failed(_run("stable", during=()))


def test_gateway_must_have_seen_the_pre_move_mac() -> None:
    checks = _run("stable", before_extra={"ap_stations": []})
    assert "gateway_saw_mac_before" in _failed(checks)


def test_gateway_must_have_seen_the_post_handoff_mac() -> None:
    checks = _run("stable", after_extra={"ap_stations": []})
    assert "gateway_saw_mac_after" in _failed(checks)


def test_nm_hwaddr_disagreeing_with_sysfs_after_handoff_fails() -> None:
    checks = _run("stable", after_extra={"nm_hwaddr": Y})
    assert "nm_agrees_with_kernel_after" in _failed(checks)


def test_malformed_macs_fail_closed() -> None:
    assert _failed(_run("stable", before="not-a-mac", netns="not-a-mac", during=("not-a-mac",)))


def test_unknown_profile_is_rejected() -> None:
    with pytest.raises(ValueError):
        _run("wild")


def test_details_never_contain_a_raw_mac() -> None:
    for checks in (_run("random", after=Y), _run("stable", netns=Y)):
        for c in checks:
            assert X not in c.detail and Y not in c.detail


def test_cli_exit_code_follows_the_checks(tmp_path: Path) -> None:
    def write(name: str, obj) -> str:
        p = tmp_path / name
        p.write_text(json.dumps(obj), encoding="utf-8")
        return str(p)

    before = write("before.json", {"host_mac": X, "ap_stations": [X], "policy": "stable"})
    after = write("after.json", {"host_mac": X, "nm_hwaddr": X, "ap_stations": [X]})
    verdict = write("verdict.json", {"netns_mac": X})
    during = tmp_path / "during.txt"
    during.write_text(f"{X}\n{X}\n", encoding="utf-8")
    cmd = [sys.executable, "-I", str(SCRIPT), "--profile", "stable", "--before", before,
           "--verdict", verdict, "--during", str(during), "--after", after]
    ok = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert X not in ok.stdout + ok.stderr

    during.write_text(f"{X}\n{Y}\n", encoding="utf-8")
    bad = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert bad.returncode == 1
    assert X not in bad.stdout + bad.stderr and Y not in bad.stdout + bad.stderr


def test_harness_assisted_reconnect_is_flagged_not_passed() -> None:
    # run.sh had to run `nmcli connection up`: the post-handoff MAC then came
    # from the harness, not from NM reconnecting by itself.
    checks = _run("stable", after_extra={"assisted": 1})
    assert "reconnect_was_autonomous" in _failed(checks)


@pytest.mark.parametrize("extra", [{}, {"assisted": 0}])
def test_unassisted_reconnect_passes_that_check(extra: dict) -> None:
    checks = _run("stable", after_extra=extra)
    assert any(c.name == "reconnect_was_autonomous" and c.ok for c in checks)


# ── the app's own NM policy read must agree with the profile (adversarial #1) ──


@pytest.mark.parametrize("recorded", ["stable", "preserve", None, "explicit"])
def test_recorded_policy_disagreeing_with_the_random_profile_fails(recorded) -> None:
    checks = _run("random", after=Y, before_extra={"policy": recorded})
    assert "recorded_policy_matches_profile" in _failed(checks)


@pytest.mark.parametrize("profile", ["stable", "preserve", "permanent"])
def test_recorded_policy_disagreeing_with_a_non_random_profile_fails(profile: str) -> None:
    checks = _run(profile, before_extra={"policy": "random"})
    assert "recorded_policy_matches_profile" in _failed(checks)


def test_default_profile_expects_no_recorded_policy() -> None:
    assert "recorded_policy_matches_profile" in _failed(
        _run("default", before_extra={"policy": "stable"})
    )


def test_missing_recorded_policy_is_a_failure_not_a_skip() -> None:
    b = {"host_mac": X, "ap_stations": [X]}
    a = {"host_mac": X, "nm_hwaddr": X, "ap_stations": [X]}
    checks = assert_mac.evaluate("stable", b, X, [X], a)
    assert "recorded_policy_matches_profile" in _failed(checks)


def test_warning_is_decided_from_the_recorded_policy_not_the_profile_arg() -> None:
    # Profile says random and the MAC changed, but the app's read saw "stable":
    # feeding --profile into the decision would wrongly report a warning.
    checks = _run("random", after=Y, before_extra={"policy": "stable"})
    warn = next(c for c in checks if c.name == "handoff_warning")
    assert not warn.ok, "must be driven by the recorded policy ('stable' -> no warning)"


def test_matching_recorded_policy_passes() -> None:
    for profile in ("preserve", "stable", "permanent", "default"):
        assert "recorded_policy_matches_profile" not in _failed(_run(profile))
    assert "recorded_policy_matches_profile" not in _failed(_run("random", after=Y))


def test_record_policy_fails_closed_without_printing_when_the_read_fails() -> None:
    """No NM / unknown device: non-zero exit and NO policy on stdout, so the
    assertion pass sees a missing key rather than a false `null` (= unset)."""
    script = REPO_ROOT / "tests" / "e2e-hwsim" / "record_policy.py"
    proc = subprocess.run(
        [sys.executable, "-I", str(script), "gp-no-such-if0"],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode != 0
    assert proc.stdout.strip() == ""


# ── record_policy.py: a failed policy read must fail for EVERY profile ─────

_rp_spec = importlib.util.spec_from_file_location(
    "record_policy", REPO_ROOT / "tests" / "e2e-hwsim" / "record_policy.py"
)
assert _rp_spec and _rp_spec.loader
record_policy = importlib.util.module_from_spec(_rp_spec)
_rp_spec.loader.exec_module(record_policy)


class _Src:
    def __init__(self, *, activated=True, policy="random", policy_raises=False) -> None:
        self._a, self._p, self._r = activated, policy, policy_raises

    def is_activated(self, interface: str) -> bool:
        return self._a

    def cloned_mac_policy(self, interface: str):
        if self._r:
            raise RuntimeError("bus gone")
        return self._p


def test_policy_read_failure_is_not_recorded_as_unset() -> None:
    # The `default` profile expects null: swallowing the error would let a
    # FAILED read pass as "unset".
    assert record_policy.record(_Src(policy_raises=True), "wlan0") is None


@pytest.mark.parametrize("policy", ["random", "stable", None, "explicit"])
def test_successful_policy_read_is_recorded_verbatim_including_null(policy) -> None:
    assert record_policy.record(_Src(policy=policy), "wlan0") == {"policy": policy}


def test_deactivated_device_records_nothing() -> None:
    assert record_policy.record(_Src(activated=False), "wlan0") is None
