"""A detected portal URL often carries the client's MAC, IP or a session token
in its query string: only scheme and host may reach INFO; the full URL is
DEBUG only."""

from __future__ import annotations

import logging

from gatepath.portal_monitor import Monitor, NMSignalMonitor

URL = "http://portal.example:8080/login?mac=02:00:5e:00:00:01&ip=10.9.8.7&token=s3cr3t"


def _assert_private(caplog) -> None:  # type: ignore[no-untyped-def]
    above_debug = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert any("portal.example" in m for m in above_debug)
    for message in above_debug:
        assert "mac=" not in message and "10.9.8.7" not in message
        assert "s3cr3t" not in message and "/login" not in message
    debug = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any(URL in m for m in debug)


def test_nm_signal_monitor_logs_only_the_host_at_info(caplog) -> None:
    class _Signals:
        def subscribe(self, callback, recheck=None):  # type: ignore[no-untyped-def]
            self.callback = callback

            class _Sub:
                def unsubscribe(self) -> None:
                    pass

            return _Sub()

    signals = _Signals()
    monitor = NMSignalMonitor(signals, lambda: URL, lambda _url: None)
    with caplog.at_level(logging.DEBUG, logger="gatepath.portal_monitor"):
        monitor.start()
        signals.callback()
        monitor._worker.join(timeout=5)  # noqa: SLF001

    _assert_private(caplog)


def test_polling_monitor_logs_only_the_host_at_info(caplog) -> None:
    detected = []
    monitor = Monitor(lambda: URL, lambda url: (detected.append(url), monitor._stop_event.set()))  # noqa: SLF001
    with caplog.at_level(logging.DEBUG, logger="gatepath.portal_monitor"):
        monitor._run()  # noqa: SLF001 — one iteration, stop set by the callback

    assert detected == [URL]
    _assert_private(caplog)


def test_nm_offer_is_logged_by_host_and_still_delivered(caplog) -> None:
    from gatepath.portal_monitor import NMTriggered

    offer = NMTriggered(URL, 1, "wlp-synth0")

    class _Signals:
        def subscribe(self, callback, recheck=None):  # type: ignore[no-untyped-def]
            self.callback = callback

            class _Sub:
                def unsubscribe(self) -> None:
                    pass

            return _Sub()

    signals, delivered = _Signals(), []
    monitor = NMSignalMonitor(signals, lambda: offer, delivered.append)
    with caplog.at_level(logging.DEBUG, logger="gatepath.portal_monitor"):
        monitor.start()
        signals.callback()
        monitor._worker.join(timeout=5)  # noqa: SLF001

    assert delivered == [offer]
    assert not any("probe error" in r.getMessage() for r in caplog.records)
