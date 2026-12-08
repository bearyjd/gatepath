import json
import os
import re
import subprocess
from pathlib import Path


COLLECTOR = (
    Path(__file__).resolve().parents[1]
    / "gatepath-netns-helper/packaging/collect-diagnostics.sh"
)


def run_filter(audit: bytes, redact: bool) -> subprocess.CompletedProcess[bytes]:
    # Exercise only the production shell function without running any host captures.
    match = re.search(r"(?ms)^redact\(\) \{\n.*?^\}", COLLECTOR.read_text())
    assert match is not None
    env = os.environ.copy()
    env.pop("BASH_ENV", None)
    return subprocess.run(
        [
            "bash", "--noprofile", "--norc", "-euc",
            f"{match.group()}\nREDACT=$1\nredact", "redact-test", str(int(redact)),
        ],
        input=audit,
        capture_output=True,
        check=True,
        env=env,
        timeout=10,
    )


def test_redact_audit_jsonl():
    audit = (
        br'{"ssid": "Cafe \"Guest\" \\ private", "gateway_ip" : "192.0.2.8",'
        br' "portal_\u0064omain":"private.example", "detail":{"ok":true,"count":3}}'
        b'\n{"ssid":"cut-off-private"\n'
        b'["array-private"]\n'
        b'{"ssid":"\xff"}\n'
        b'{"ssid":NaN}\n'
        b'{"ssid":null,"gateway_ip":null,"event":"r\xc3\xa9sum\xc3\xa9"}\n'
    )

    result = run_filter(audit, redact=True)

    records = result.stdout.splitlines()
    assert len(records) == 2
    assert [json.loads(record) for record in records] == [
        {
            "ssid": "REDACTED",
            "gateway_ip": "REDACTED",
            "portal_domain": "REDACTED",
            "detail": {"ok": True, "count": 3},
        },
        {"ssid": None, "gateway_ip": None, "event": "résumé"},
    ]
    assert result.stderr == b"collect-diagnostics: skipped 4 invalid audit record(s)\n"


def test_copy_audit_without_redaction():
    audit = b'{"ssid": "unredacted"}\nnot an object\n{"ssid":"\xff"}'

    result = run_filter(audit, redact=False)

    assert result.stdout == audit
    assert result.stderr == b""
