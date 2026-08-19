from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from .core import (
    Credentials,
    LoginProtocolError,
    LoginRejected,
    NetworkState,
    ProbeResult,
    TransportError,
    UPCClient,
)


@dataclass(frozen=True)
class CycleResult:
    probe: ProbeResult
    login_attempted: bool = False
    login_succeeded: bool = False


class Notifier(Protocol):
    def notify_recovery(
        self,
        outage_detected_at: datetime,
        recovered_at: datetime,
        *,
        login_performed: bool,
    ) -> None: ...

    def notify_circuit_open(
        self,
        attempts: int,
        outage_detected_at: datetime,
        circuit_opened_at: datetime,
    ) -> None: ...


@dataclass
class LoginAttemptCircuit:
    limit: int = 3
    attempts: int = 0
    blocked: bool = False

    def allow_attempt(self) -> bool:
        if self.blocked:
            return False
        self.attempts += 1
        if self.attempts >= self.limit:
            self.blocked = True
        return True

    def reset(self) -> None:
        self.attempts = 0
        self.blocked = False


def run_cycle(
    client: UPCClient,
    credentials: Credentials,
    *,
    attempt_circuit: LoginAttemptCircuit | None = None,
    probe_result: ProbeResult | None = None,
) -> CycleResult:
    probe = probe_result if probe_result is not None else client.probe()
    if probe.state is not NetworkState.CAPTIVE:
        return CycleResult(probe=probe)
    if probe.portal is None:
        return CycleResult(probe=probe)
    if attempt_circuit is not None and not attempt_circuit.allow_attempt():
        return CycleResult(probe=probe)

    client.login(probe.portal, credentials)
    return CycleResult(
        probe=probe,
        login_attempted=True,
        login_succeeded=True,
    )


def retry_delay(retry_base: float, max_backoff: float, failures: int) -> float:
    if failures <= 0:
        return retry_base
    if failures >= 4:
        return max_backoff
    return min(max_backoff, retry_base * (2 ** (failures - 1)))


def _notify_safely(
    logger: logging.Logger,
    event_name: str,
    action: Callable[..., None],
    *args: object,
    **kwargs: object,
) -> None:
    try:
        action(*args, **kwargs)
        logger.info("email notification sent: %s", event_name)
    except Exception as exc:
        logger.error(
            "email notification failed for %s: %s",
            event_name,
            exc,
        )


def run_daemon(
    client: UPCClient,
    credentials: Credentials,
    stop_event: threading.Event,
    *,
    interval: float = 300.0,
    retry_base: float = 30.0,
    max_backoff: float = 300.0,
    confirm_delay: float = 10.0,
    verify_delay: float = 3.0,
    max_login_attempts: int = 3,
    notifier: Notifier | None = None,
    logger: logging.Logger | None = None,
) -> None:
    log = logger or logging.getLogger("upc_reconnectd")
    failures = 0
    last_state: NetworkState | None = None
    login_circuit = LoginAttemptCircuit(limit=max_login_attempts)
    circuit_announced = False
    outage_detected_at: datetime | None = None

    while not stop_event.is_set():
        delay = interval
        try:
            probe = client.probe()
            first_abnormal_at: datetime | None = None
            if probe.state is not NetworkState.ONLINE and last_state in {
                None,
                NetworkState.ONLINE,
            }:
                first_abnormal_at = datetime.now().astimezone()
                log.warning(
                    "possible external connectivity loss detected; "
                    "confirming in %.0f seconds",
                    confirm_delay,
                )
                if stop_event.wait(confirm_delay):
                    break
                probe = client.probe()
                if probe.state is NetworkState.ONLINE:
                    log.info("transient probe failure cleared on confirmation")

            if (
                probe.state is NetworkState.ONLINE
                and last_state not in {None, NetworkState.ONLINE}
                and outage_detected_at is not None
            ):
                log.info(
                    "possible external connectivity recovery detected; "
                    "confirming in %.0f seconds",
                    verify_delay,
                )
                if stop_event.wait(verify_delay):
                    break
                probe = client.probe()

            state = probe.state
            observed_at = datetime.now().astimezone()
            if state is not NetworkState.ONLINE and outage_detected_at is None:
                outage_detected_at = first_abnormal_at or observed_at
                log.warning(
                    "external connectivity loss first detected at %s",
                    outage_detected_at.isoformat(),
                )
            if state is not last_state:
                log.info("network state: %s (%s)", state.value, probe.detail)
                last_state = state

            result = run_cycle(
                client,
                credentials,
                attempt_circuit=login_circuit,
                probe_result=probe,
            )

            if result.login_succeeded:
                log.info("portal accepted login; verifying external connectivity")
                if stop_event.wait(verify_delay):
                    break
                verified = client.probe()
                if verified.state is not NetworkState.ONLINE:
                    raise LoginProtocolError(
                        f"login was accepted but verification is {verified.state.value}"
                    )
                recovered_at = datetime.now().astimezone()
                log.info("external connectivity restored")
                if notifier is not None:
                    _notify_safely(
                        log,
                        "recovery",
                        notifier.notify_recovery,
                        outage_detected_at or recovered_at,
                        recovered_at,
                        login_performed=True,
                    )
                outage_detected_at = None
                failures = 0
                login_circuit.reset()
                circuit_announced = False
                last_state = NetworkState.ONLINE
            elif state is NetworkState.ONLINE:
                failures = 0
                if outage_detected_at is not None:
                    recovered_at = observed_at
                    log.info("external connectivity recovered without a portal login")
                    if notifier is not None:
                        _notify_safely(
                            log,
                            "recovery",
                            notifier.notify_recovery,
                            outage_detected_at,
                            recovered_at,
                            login_performed=False,
                        )
                    outage_detected_at = None
                if login_circuit.blocked:
                    log.info(
                        "external connectivity restored; login-attempt circuit reset"
                    )
                login_circuit.reset()
                circuit_announced = False
            elif state is NetworkState.OFFLINE:
                # Physical or upstream outage: do not submit credentials.
                failures += 1
            elif state is NetworkState.UNKNOWN:
                # Unknown/unsafe redirects are never treated as a login target.
                failures += 1
            elif state is NetworkState.CAPTIVE:
                # A captive response without a safe usable portal still needs
                # bounded fast retries, but never a speculative login target.
                failures += 1
        except LoginRejected as exc:
            failures += 1
            log.error("portal rejected login: %s", exc)
        except (LoginProtocolError, TransportError) as exc:
            failures += 1
            log.error("login cycle failed: %s", exc)
        except Exception:
            failures += 1
            log.exception("unexpected login-cycle failure")

        if login_circuit.blocked and not circuit_announced:
            circuit_opened_at = datetime.now().astimezone()
            log.critical(
                "login-attempt circuit opened after %d credential submissions; "
                "no more credentials will be submitted until external "
                "connectivity returns or the service is restarted",
                login_circuit.attempts,
            )
            if notifier is not None:
                _notify_safely(
                    log,
                    "circuit-open",
                    notifier.notify_circuit_open,
                    login_circuit.attempts,
                    outage_detected_at or circuit_opened_at,
                    circuit_opened_at,
                )
            circuit_announced = True

        if failures:
            delay = retry_delay(retry_base, max_backoff, failures)
            log.warning("next retry in %.0f seconds", delay)

        stop_event.wait(delay)
