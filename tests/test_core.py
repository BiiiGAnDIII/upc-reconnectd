from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from upc_reconnectd.core import (  # noqa: E402
    AUTH_BASE_URL,
    CHECK_URL,
    CredentialError,
    Credentials,
    HttpResponse,
    LoginProtocolError,
    LoginRejected,
    NetworkState,
    PortalInfo,
    TransportError,
    UnsafePortalError,
    UPCClient,
    load_credentials,
)

PORTAL_REDIRECT = (
    "http://121.251.251.207/eportal/index.jsp?"
    "wlanuserip=192.0.2.10&"
    "wlanacname=RG-SAM&"
    "mac=02%3A00%3A00%3A00%3A00%3A01"
)
WLAN_PORTAL_REDIRECT = (
    "http://wlan.upc.edu.cn/eportal/index.jsp?wlanuserip=192.0.2.20&wlanacname=RG-SAM"
)


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(
        self,
        method,
        url,
        *,
        data=None,
        headers=None,
        timeout=8.0,
    ):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "data": data,
                "headers": dict(headers or {}),
                "timeout": timeout,
            }
        )
        if not self.responses:
            raise AssertionError(f"unexpected request: {method} {url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class ProbeTests(unittest.TestCase):
    def test_online_when_connectivity_check_returns_204(self):
        transport = FakeTransport([HttpResponse(204, {})])
        result = UPCClient(transport=transport).probe()

        self.assertEqual(result.state, NetworkState.ONLINE)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["url"], CHECK_URL)

    def test_captive_portal_extracts_raw_query(self):
        transport = FakeTransport([HttpResponse(302, {"Location": PORTAL_REDIRECT})])
        result = UPCClient(transport=transport).probe()

        self.assertEqual(result.state, NetworkState.CAPTIVE)
        self.assertIsNotNone(result.portal)
        self.assertEqual(
            result.portal.query_string,
            urllib.parse.urlsplit(PORTAL_REDIRECT).query,
        )

    def test_wlan_portal_selects_wlan_authentication_endpoint(self):
        transport = FakeTransport(
            [HttpResponse(302, {"Location": WLAN_PORTAL_REDIRECT})]
        )
        result = UPCClient(transport=transport).probe()

        self.assertEqual(result.state, NetworkState.CAPTIVE)
        self.assertIsNotNone(result.portal)
        self.assertEqual(result.portal.base_url, "http://wlan.upc.edu.cn")

    def test_success_redirect_does_not_overstate_external_connectivity(self):
        transport = FakeTransport(
            [
                HttpResponse(200, {}, b"not the expected 204"),
                HttpResponse(
                    302,
                    {"Location": "/eportal/redirectortosuccess.jsp"},
                ),
            ]
        )
        result = UPCClient(transport=transport).probe()

        self.assertEqual(result.state, NetworkState.UNKNOWN)

    def test_physical_outage_is_offline_and_never_posts(self):
        transport = FakeTransport(
            [
                TransportError("check unavailable"),
                TransportError("portal IP unavailable"),
                TransportError("portal DNS unavailable"),
                TransportError("WLAN portal unavailable"),
            ]
        )
        result = UPCClient(transport=transport).probe()

        self.assertEqual(result.state, NetworkState.OFFLINE)
        self.assertTrue(all(call["method"] == "GET" for call in transport.calls))

    def test_external_redirect_is_unknown_and_never_followed(self):
        transport = FakeTransport(
            [
                HttpResponse(
                    302,
                    {
                        "Location": (
                            "http://evil.example/eportal/index.jsp?"
                            "wlanuserip=192.0.2.10"
                        )
                    },
                )
            ]
        )
        result = UPCClient(transport=transport).probe()

        self.assertEqual(result.state, NetworkState.UNKNOWN)
        self.assertEqual(len(transport.calls), 1)
        self.assertIn(
            "http://evil.example/eportal/index.jsp",
            result.detail,
        )
        self.assertNotIn("wlanuserip", result.detail)
        self.assertNotIn("192.0.2.10", result.detail)

    def test_malformed_redirect_is_reported_as_unknown(self):
        transport = FakeTransport(
            [
                HttpResponse(
                    302,
                    {
                        "Location": (
                            "http://wlan.upc.edu.cn:invalid/eportal/index.jsp?"
                            "wlanuserip=192.0.2.10"
                        )
                    },
                )
            ]
        )

        result = UPCClient(transport=transport).probe()

        self.assertEqual(result.state, NetworkState.UNKNOWN)
        self.assertEqual(len(transport.calls), 1)

    def test_invalid_client_ip_is_reported_as_unknown(self):
        transport = FakeTransport(
            [
                HttpResponse(
                    302,
                    {
                        "Location": (
                            "http://121.251.251.207/eportal/index.jsp?"
                            "wlanuserip=not-an-ip"
                        )
                    },
                )
            ]
        )

        result = UPCClient(transport=transport).probe()

        self.assertEqual(result.state, NetworkState.UNKNOWN)
        self.assertIn("invalid client IP", result.detail)

    def test_unexpected_portal_path_is_reported_as_unknown(self):
        transport = FakeTransport(
            [
                HttpResponse(
                    302,
                    {
                        "Location": (
                            "http://121.251.251.207/other/page?wlanuserip=192.0.2.10"
                        )
                    },
                )
            ]
        )

        result = UPCClient(transport=transport).probe()

        self.assertEqual(result.state, NetworkState.UNKNOWN)
        self.assertIn("not the UPC login portal", result.detail)


class LoginTests(unittest.TestCase):
    def test_login_posts_only_to_fixed_upc_wired_endpoint(self):
        transport = FakeTransport(
            [
                HttpResponse(302, {"Location": PORTAL_REDIRECT}),
                HttpResponse(
                    200,
                    {"Content-Type": "application/json"},
                    json.dumps({"result": "success", "message": "登录成功"}).encode(
                        "utf-8"
                    ),
                ),
            ]
        )
        client = UPCClient(transport=transport)
        probe = client.probe()
        credentials = Credentials(
            username="S00000000",
            password="not-a-real-password",
            service="default",
        )

        result = client.login(probe.portal, credentials)

        self.assertEqual(result.message, "登录成功")
        post = transport.calls[1]
        self.assertEqual(
            post["url"],
            f"{AUTH_BASE_URL}/eportal/InterFace.do?method=login",
        )
        fields = urllib.parse.parse_qs(post["data"].decode("utf-8"))
        self.assertEqual(fields["userId"], ["S00000000"])
        self.assertEqual(fields["password"], ["not-a-real-password"])
        self.assertEqual(
            fields["queryString"],
            [urllib.parse.urlsplit(PORTAL_REDIRECT).query],
        )

    def test_rejected_login_raises_instead_of_looking_successful(self):
        transport = FakeTransport(
            [
                HttpResponse(
                    200,
                    {"Content-Type": "application/json"},
                    json.dumps({"result": "fail", "message": "密码错误"}).encode(
                        "utf-8"
                    ),
                )
            ]
        )
        client = UPCClient(transport=transport)
        credentials = Credentials("S00000000", "wrong", "default")
        portal = PortalInfo(
            query_string=urllib.parse.urlsplit(PORTAL_REDIRECT).query,
            referer=PORTAL_REDIRECT,
        )

        with self.assertRaises(LoginRejected):
            client.login(portal, credentials)

    def test_wlan_login_posts_only_to_fixed_wlan_endpoint(self):
        transport = FakeTransport(
            [
                HttpResponse(302, {"Location": WLAN_PORTAL_REDIRECT}),
                HttpResponse(
                    200,
                    {"Content-Type": "application/json"},
                    json.dumps(
                        {"result": "success", "message": "login succeeded"}
                    ).encode("utf-8"),
                ),
            ]
        )
        client = UPCClient(transport=transport)
        probe = client.probe()

        client.login(
            probe.portal,
            Credentials("S00000000", "p@ss%word", "default"),
        )

        self.assertEqual(
            transport.calls[1]["url"],
            "http://wlan.upc.edu.cn/eportal/InterFace.do?method=login",
        )
        self.assertEqual(
            transport.calls[1]["headers"]["Origin"],
            "http://wlan.upc.edu.cn",
        )
        self.assertIn(b"password=p%2540ss%2525word", transport.calls[1]["data"])
        self.assertIn(
            b"queryString=wlanuserip%253D192.0.2.20%2526wlanacname%253DRG-SAM",
            transport.calls[1]["data"],
        )

    def test_modified_authentication_destination_is_rejected_before_post(self):
        transport = FakeTransport([])
        client = UPCClient(transport=transport)
        credentials = Credentials("S00000000", "secret", "default")
        portal = PortalInfo(
            query_string=urllib.parse.urlsplit(PORTAL_REDIRECT).query,
            referer=PORTAL_REDIRECT,
            base_url="http://evil.example",
        )

        with self.assertRaises(UnsafePortalError):
            client.login(portal, credentials)
        self.assertEqual(transport.calls, [])

    def test_non_object_login_response_is_rejected(self):
        transport = FakeTransport(
            [
                HttpResponse(
                    200,
                    {"Content-Type": "application/json"},
                    b"[]",
                )
            ]
        )
        client = UPCClient(transport=transport)
        portal = PortalInfo(
            query_string=urllib.parse.urlsplit(PORTAL_REDIRECT).query,
            referer=PORTAL_REDIRECT,
        )

        with self.assertRaises(LoginProtocolError):
            client.login(
                portal,
                Credentials("S00000000", "not-a-real-password", "default"),
            )

    def test_credentials_repr_does_not_contain_password(self):
        credentials = Credentials("S00000000", "top-secret", "default")
        self.assertNotIn("top-secret", repr(credentials))


class CredentialFileTests(unittest.TestCase):
    def test_valid_credential_file_loads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "account.json"
            path.write_text(
                json.dumps(
                    {
                        "username": "S00000000",
                        "password": "secret",
                        "service": "default",
                    }
                ),
                encoding="utf-8",
            )
            if os.name == "posix":
                path.chmod(0o600)

            credentials = load_credentials(path)

        self.assertEqual(credentials.username, "S00000000")
        self.assertEqual(credentials.service, "default")

    def test_unknown_service_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "account.json"
            path.write_text(
                json.dumps(
                    {
                        "username": "S00000000",
                        "password": "secret",
                        "service": "not-a-service",
                    }
                ),
                encoding="utf-8",
            )
            if os.name == "posix":
                path.chmod(0o600)

            with self.assertRaises(CredentialError):
                load_credentials(path)

    def test_json_null_is_not_coerced_into_a_credential(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "account.json"
            path.write_text(
                json.dumps(
                    {
                        "username": None,
                        "password": "secret",
                        "service": "default",
                    }
                ),
                encoding="utf-8",
            )
            if os.name == "posix":
                path.chmod(0o600)

            with self.assertRaises(CredentialError):
                load_credentials(path)

    @unittest.skipUnless(os.name == "posix", "POSIX permission semantics")
    def test_direct_world_readable_credential_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "account.json"
            path.write_text(
                json.dumps(
                    {
                        "username": "S00000000",
                        "password": "secret",
                        "service": "default",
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
                    load_credentials(path)

    @unittest.skipUnless(os.name == "posix", "systemd is a Linux facility")
    def test_systemd_managed_credential_uses_directory_security_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "account.json"
            path.write_text(
                json.dumps(
                    {
                        "username": "S00000000",
                        "password": "secret",
                        "service": "default",
                    }
                ),
                encoding="utf-8",
            )
            path.chmod(0o644)

            with mock.patch.dict(
                os.environ,
                {"CREDENTIALS_DIRECTORY": directory},
                clear=False,
            ):
                credentials = load_credentials(path)

        self.assertEqual(credentials.username, "S00000000")


if __name__ == "__main__":
    unittest.main()
