from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from upc_reconnectd.core import CredentialError  # noqa: E402
from upc_reconnectd.mail import (  # noqa: E402
    MailConfig,
    MailDeliveryError,
    SMTPNotifier,
    load_mail_config,
)


class FakeSMTP:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.events = []
        self.message = None

    def __enter__(self):
        self.events.append("enter")
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.events.append("exit")
        return False

    def ehlo(self):
        self.events.append("ehlo")

    def starttls(self, *, context):
        self.events.append("starttls")

    def login(self, username, password):
        self.events.append(("login", username, password))

    def send_message(self, message):
        self.events.append("send")
        self.message = message


def sample_config(security="ssl"):
    return MailConfig(
        host="smtp.example.com",
        port=465 if security == "ssl" else 587,
        security=security,
        username="sender@example.com",
        password="smtp-secret",
        sender="sender@example.com",
        recipients=("receiver@example.com",),
        timeout=15.0,
    )


class MailConfigTests(unittest.TestCase):
    def test_password_is_not_in_config_repr(self):
        self.assertNotIn("smtp-secret", repr(sample_config()))

    def test_valid_config_loads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mail.json"
            path.write_text(
                json.dumps(
                    {
                        "host": "smtp.example.com",
                        "port": 465,
                        "security": "ssl",
                        "username": "sender@example.com",
                        "password": "smtp-secret",
                        "sender": "sender@example.com",
                        "recipients": ["receiver@example.com"],
                        "timeout": 15,
                    }
                ),
                encoding="utf-8",
            )
            if os.name == "posix":
                path.chmod(0o600)

            config = load_mail_config(path)

        self.assertEqual(config.host, "smtp.example.com")
        self.assertEqual(config.recipients, ("receiver@example.com",))

    def test_header_injection_is_rejected(self):
        config = MailConfig(
            host="smtp.example.com",
            port=465,
            security="ssl",
            username="sender@example.com",
            password="smtp-secret",
            sender="sender@example.com\nBcc: victim@example.com",
            recipients=("receiver@example.com",),
        )
        with self.assertRaises(CredentialError):
            SMTPNotifier(config)

    @unittest.skipUnless(os.name == "posix", "POSIX permission semantics")
    def test_world_readable_direct_mail_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mail.json"
            path.write_text(
                json.dumps(
                    {
                        "host": "smtp.example.com",
                        "port": 465,
                        "security": "ssl",
                        "username": "sender@example.com",
                        "password": "smtp-secret",
                        "sender": "sender@example.com",
                        "recipients": ["receiver@example.com"],
                    }
                ),
                encoding="utf-8",
            )
            path.chmod(0o644)

            with mock.patch.dict(
                os.environ,
                {"CREDENTIALS_DIRECTORY": ""},
                clear=False,
            ):
                with self.assertRaises(CredentialError):
                    load_mail_config(path)


class SMTPNotifierTests(unittest.TestCase):
    def test_ssl_delivery_logs_in_and_sends(self):
        instances = []

        def ssl_factory(*args, **kwargs):
            instance = FakeSMTP(*args, **kwargs)
            instances.append(instance)
            return instance

        notifier = SMTPNotifier(
            sample_config("ssl"),
            smtp_ssl_factory=ssl_factory,
        )
        notifier.send_test()

        self.assertEqual(len(instances), 1)
        smtp = instances[0]
        self.assertIn(("login", "sender@example.com", "smtp-secret"), smtp.events)
        self.assertIn("send", smtp.events)
        self.assertEqual(smtp.message["To"], "receiver@example.com")
        self.assertNotIn("smtp-secret", smtp.message.as_string())

    def test_starttls_delivery_negotiates_tls_before_login(self):
        instances = []

        def factory(*args, **kwargs):
            instance = FakeSMTP(*args, **kwargs)
            instances.append(instance)
            return instance

        notifier = SMTPNotifier(
            sample_config("starttls"),
            smtp_factory=factory,
        )
        outage_detected_at = datetime(
            2026,
            7,
            31,
            8,
            0,
            tzinfo=timezone.utc,
        )
        recovered_at = outage_detected_at + timedelta(seconds=75)
        notifier.notify_recovery(
            outage_detected_at,
            recovered_at,
            login_performed=True,
        )

        events = instances[0].events
        self.assertEqual(events.count("ehlo"), 2)
        self.assertLess(
            events.index("starttls"),
            events.index(("login", "sender@example.com", "smtp-secret")),
        )
        self.assertLess(
            events.index(("login", "sender@example.com", "smtp-secret")),
            events.index("send"),
        )
        body = instances[0].message.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("断网检测时间：2026-07-31T08:00:00+00:00", body)
        self.assertIn("重连确认时间：2026-07-31T08:01:15+00:00", body)
        self.assertIn("估算中断时长：约 75 秒", body)
        self.assertIn("UPC 门户自动认证后恢复", body)
        self.assertIn("外网连通性探针已经恢复", body)

    def test_circuit_message_identifies_device_and_outage_times(self):
        instances = []

        def ssl_factory(*args, **kwargs):
            instance = FakeSMTP(*args, **kwargs)
            instances.append(instance)
            return instance

        notifier = SMTPNotifier(
            sample_config("ssl"),
            smtp_ssl_factory=ssl_factory,
        )
        outage_detected_at = datetime(
            2026,
            7,
            31,
            8,
            0,
            tzinfo=timezone.utc,
        )
        circuit_opened_at = outage_detected_at + timedelta(minutes=6)

        notifier.notify_circuit_open(
            3,
            outage_detected_at,
            circuit_opened_at,
        )

        body = instances[0].message.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("设备：", body)
        self.assertIn("断网检测时间：2026-07-31T08:00:00+00:00", body)
        self.assertIn("熔断时间：2026-07-31T08:06:00+00:00", body)
        self.assertIn("重连确认时间：尚未恢复", body)

    def test_transport_failure_becomes_mail_delivery_error(self):
        def failing_factory(*args, **kwargs):
            raise OSError("network unavailable")

        notifier = SMTPNotifier(
            sample_config("ssl"),
            smtp_ssl_factory=failing_factory,
        )

        with self.assertRaises(MailDeliveryError):
            notifier.send_test()


if __name__ == "__main__":
    unittest.main()
