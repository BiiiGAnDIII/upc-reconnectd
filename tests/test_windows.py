from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from upc_reconnectd.core import HttpResponse, TransportError  # noqa: E402
from upc_reconnectd.windows import (  # noqa: E402
    DIRECT_CHECK_LOCATION,
    WindowsInterfaceTransport,
    WindowsSettings,
    cloudflare_direct_online,
    load_settings,
    protect_bytes,
    save_settings,
    unprotect_bytes,
)
from upc_reconnectd.windows_cli import (  # noqa: E402
    _mail_config_from_payload,
    _mail_config_payload,
)


class WindowsSupportTests(unittest.TestCase):
    def test_direct_online_requires_exact_cloudflare_response(self):
        valid = HttpResponse(
            status=301,
            headers={
                "Server": "cloudflare",
                "Location": DIRECT_CHECK_LOCATION,
            },
        )
        spoofed_location = HttpResponse(
            status=301,
            headers={
                "Server": "cloudflare",
                "Location": "http://example.com/",
            },
        )

        self.assertTrue(cloudflare_direct_online(valid))
        self.assertFalse(cloudflare_direct_online(spoofed_location))
        self.assertFalse(cloudflare_direct_online(HttpResponse(204, {})))

    def test_settings_round_trip(self):
        settings = WindowsSettings(
            interface_index=12,
            interface_alias="WLAN",
            interval=300,
            retry_base=30,
            max_backoff=300,
            confirm_delay=10,
            max_login_attempts=3,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            save_settings(path, settings)

            self.assertEqual(load_settings(path), settings)

    def test_settings_reject_non_numeric_intervals(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(
                json.dumps(
                    {
                        "interface_index": 12,
                        "interface_alias": "WLAN",
                        "interval": "300",
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError):
                load_settings(path)

    def test_windows_mail_payload_round_trip(self):
        payload = {
            "host": "smtp.gmail.com",
            "port": 465,
            "security": "ssl",
            "username": "sender@example.invalid",
            "password": "app-password",
            "sender": "sender@example.invalid",
            "recipients": ["receiver@example.com"],
            "timeout": 15.0,
        }

        config = _mail_config_from_payload(payload)

        self.assertEqual(_mail_config_payload(config), payload)
        self.assertNotIn("app-password", repr(config))

    @unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
    def test_dpapi_round_trip_is_not_plaintext(self):
        plaintext = b'{"username":"S00000000","password":"secret"}'

        protected = protect_bytes(plaintext)

        self.assertNotEqual(protected, plaintext)
        self.assertNotIn(b"secret", protected)
        self.assertEqual(unprotect_bytes(protected), plaintext)

    @unittest.skipUnless(os.name == "nt", "Windows transport is Windows-only")
    def test_transport_refuses_non_allowlisted_url_before_connecting(self):
        transport = WindowsInterfaceTransport(12)

        with self.assertRaises(TransportError):
            transport.request("GET", "http://example.com/")


if __name__ == "__main__":
    unittest.main()
