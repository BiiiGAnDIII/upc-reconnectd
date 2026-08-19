from __future__ import annotations

import sys
import unittest
import urllib.parse
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from upc_reconnectd.core import (  # noqa: E402
    Credentials,
    LoginProtocolError,
    LoginRejected,
    NetworkState,
    PortalInfo,
    ProbeResult,
)
from upc_reconnectd.daemon import (  # noqa: E402
    LoginAttemptCircuit,
    retry_delay,
    run_cycle,
    run_daemon,
)

PORTAL_URL = (
    "http://121.251.251.207/eportal/index.jsp?wlanuserip=192.0.2.10&wlanacname=RG-SAM"
)


class StubClient:
    def __init__(self, probe, login_error=None):
        self.probe_result = probe
        self.login_error = login_error
        self.login_calls = 0

    def probe(self):
        return self.probe_result

    def login(self, portal, credentials):
        self.login_calls += 1
        if self.login_error:
            raise self.login_error
        return object()


class SequenceClient:
    def __init__(self, probes):
        self.probes = list(probes)
        self.login_calls = 0

    def probe(self):
        if len(self.probes) > 1:
            return self.probes.pop(0)
        return self.probes[0]

    def login(self, portal, credentials):
        self.login_calls += 1
        return object()


class StopAfterWaits:
    def __init__(self, limit):
        self.limit = limit
        self.waits = 0
        self.timeouts = []
        self.stopped = False

    def is_set(self):
        return self.stopped

    def wait(self, timeout):
        self.waits += 1
        self.timeouts.append(timeout)
        if self.waits >= self.limit:
            self.stopped = True
            return True
        return False


class RecordingNotifier:
    def __init__(self):
        self.recoveries = []
        self.circuit_events = []

    def notify_recovery(
        self,
        outage_detected_at,
        recovered_at,
        *,
        login_performed,
    ):
        self.recoveries.append((outage_detected_at, recovered_at, login_performed))

    def notify_circuit_open(
        self,
        attempts,
        outage_detected_at,
        circuit_opened_at,
    ):
        self.circuit_events.append((attempts, outage_detected_at, circuit_opened_at))


class DaemonCycleTests(unittest.TestCase):
    def setUp(self):
        self.credentials = Credentials("S00000000", "secret", "default")
        self.portal = PortalInfo(
            query_string=urllib.parse.urlsplit(PORTAL_URL).query,
            referer=PORTAL_URL,
        )

    def test_physical_outage_never_calls_login(self):
        client = StubClient(ProbeResult(NetworkState.OFFLINE, "gateway unavailable"))

        result = run_cycle(client, self.credentials)

        self.assertFalse(result.login_attempted)
        self.assertEqual(client.login_calls, 0)

    def test_portal_rejection_propagates_to_daemon(self):
        client = StubClient(
            ProbeResult(
                NetworkState.CAPTIVE,
                "portal",
                portal=self.portal,
            ),
            login_error=LoginRejected("密码错误"),
        )

        with self.assertRaises(LoginRejected):
            run_cycle(client, self.credentials)
        self.assertEqual(client.login_calls, 1)

    def test_retry_delay_is_exponential_and_capped(self):
        self.assertEqual(retry_delay(30, 300, 0), 30)
        self.assertEqual(retry_delay(30, 300, 1), 30)
        self.assertEqual(retry_delay(30, 300, 2), 60)
        self.assertEqual(retry_delay(30, 300, 3), 120)
        self.assertEqual(retry_delay(30, 300, 4), 300)
        self.assertEqual(retry_delay(30, 300, 99), 300)

    def test_three_attempts_open_the_hard_circuit(self):
        circuit = LoginAttemptCircuit(limit=3)

        self.assertTrue(circuit.allow_attempt())
        self.assertTrue(circuit.allow_attempt())
        self.assertTrue(circuit.allow_attempt())
        self.assertTrue(circuit.blocked)
        self.assertFalse(circuit.allow_attempt())
        self.assertEqual(circuit.attempts, 3)

        circuit.reset()
        self.assertFalse(circuit.blocked)
        self.assertEqual(circuit.attempts, 0)

    def test_protocol_failures_cannot_submit_more_than_three_times(self):
        client = StubClient(
            ProbeResult(
                NetworkState.CAPTIVE,
                "portal",
                portal=self.portal,
            ),
            login_error=LoginProtocolError("verification failed"),
        )
        circuit = LoginAttemptCircuit(limit=3)

        for _ in range(3):
            with self.assertRaises(LoginProtocolError):
                run_cycle(
                    client,
                    self.credentials,
                    attempt_circuit=circuit,
                )

        result = run_cycle(
            client,
            self.credentials,
            attempt_circuit=circuit,
        )

        self.assertEqual(client.login_calls, 3)
        self.assertFalse(result.login_attempted)
        self.assertTrue(circuit.blocked)

    def test_recovery_notification_contains_outage_window(self):
        client = SequenceClient(
            [
                ProbeResult(
                    NetworkState.CAPTIVE,
                    "portal",
                    portal=self.portal,
                ),
                ProbeResult(
                    NetworkState.CAPTIVE,
                    "portal confirmed",
                    portal=self.portal,
                ),
                ProbeResult(NetworkState.ONLINE, "204"),
            ]
        )
        notifier = RecordingNotifier()
        stop_event = StopAfterWaits(3)

        run_daemon(
            client,
            self.credentials,
            stop_event,
            interval=1,
            retry_base=1,
            max_backoff=1,
            confirm_delay=1,
            verify_delay=1,
            max_login_attempts=3,
            notifier=notifier,
        )

        self.assertEqual(client.login_calls, 1)
        self.assertEqual(len(notifier.recoveries), 1)
        outage_detected_at, recovered_at, login_performed = notifier.recoveries[0]
        self.assertTrue(login_performed)
        self.assertLessEqual(outage_detected_at, recovered_at)
        self.assertEqual(notifier.circuit_events, [])

    def test_transient_abnormal_probe_does_not_login_or_notify(self):
        client = SequenceClient(
            [
                ProbeResult(
                    NetworkState.CAPTIVE,
                    "transient portal",
                    portal=self.portal,
                ),
                ProbeResult(NetworkState.ONLINE, "204"),
            ]
        )
        notifier = RecordingNotifier()
        stop_event = StopAfterWaits(2)

        run_daemon(
            client,
            self.credentials,
            stop_event,
            interval=300,
            retry_base=30,
            max_backoff=300,
            confirm_delay=10,
            verify_delay=3,
            notifier=notifier,
        )

        self.assertEqual(client.login_calls, 0)
        self.assertEqual(notifier.recoveries, [])
        self.assertEqual(stop_event.timeouts, [10, 300])

    def test_recovery_without_login_is_confirmed_once(self):
        client = SequenceClient(
            [
                ProbeResult(NetworkState.OFFLINE, "unreachable"),
                ProbeResult(NetworkState.OFFLINE, "confirmed unreachable"),
                ProbeResult(NetworkState.ONLINE, "204 candidate"),
                ProbeResult(NetworkState.ONLINE, "204 confirmed"),
            ]
        )
        notifier = RecordingNotifier()
        stop_event = StopAfterWaits(4)

        run_daemon(
            client,
            self.credentials,
            stop_event,
            interval=300,
            retry_base=30,
            max_backoff=300,
            confirm_delay=10,
            verify_delay=3,
            notifier=notifier,
        )

        self.assertEqual(client.login_calls, 0)
        self.assertEqual(len(notifier.recoveries), 1)
        self.assertFalse(notifier.recoveries[0][2])
        self.assertEqual(stop_event.timeouts, [10, 30, 3, 300])

    def test_daemon_announces_hard_limit_after_any_three_failures(self):
        client = StubClient(
            ProbeResult(
                NetworkState.CAPTIVE,
                "portal",
                portal=self.portal,
            ),
            login_error=LoginProtocolError("verification failed"),
        )
        notifier = RecordingNotifier()
        stop_event = StopAfterWaits(5)

        run_daemon(
            client,
            self.credentials,
            stop_event,
            interval=300,
            retry_base=30,
            max_backoff=300,
            confirm_delay=10,
            verify_delay=3,
            max_login_attempts=3,
            notifier=notifier,
        )

        self.assertEqual(client.login_calls, 3)
        self.assertEqual(len(notifier.circuit_events), 1)
        attempts, outage_detected_at, circuit_opened_at = notifier.circuit_events[0]
        self.assertEqual(attempts, 3)
        self.assertLessEqual(outage_detected_at, circuit_opened_at)
        self.assertEqual(stop_event.timeouts, [10, 30, 60, 120, 300])


if __name__ == "__main__":
    unittest.main()
