from __future__ import annotations

import ipaddress
import json
import os
import stat
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Protocol

from .version import __version__

CHECK_URL = "http://connectivitycheck.gstatic.com/generate_204"
AUTH_BASE_URL = "http://121.251.251.207"
WLAN_AUTH_BASE_URL = "http://wlan.upc.edu.cn"
DISCOVERY_URLS = (
    f"{AUTH_BASE_URL}/",
    "http://lan.upc.edu.cn/",
    f"{WLAN_AUTH_BASE_URL}/",
)
_PORTAL_AUTH_BASE_URLS = {
    "121.251.251.207": AUTH_BASE_URL,
    "lan.upc.edu.cn": AUTH_BASE_URL,
    "wlan.upc.edu.cn": WLAN_AUTH_BASE_URL,
}
ALLOWED_REDIRECT_HOSTS = frozenset(_PORTAL_AUTH_BASE_URLS)
ALLOWED_SERVICES = frozenset({"default", "unicom", "cmcc", "ctcc", "local"})
USER_AGENT = f"upc-reconnectd/{__version__}"


class NetworkState(str, Enum):
    ONLINE = "online"
    CAPTIVE = "captive"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes = b""

    def header(self, name: str) -> str | None:
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return value
        return None


@dataclass(frozen=True)
class PortalInfo:
    query_string: str
    referer: str
    base_url: str = AUTH_BASE_URL


@dataclass(frozen=True)
class ProbeResult:
    state: NetworkState
    detail: str
    portal: PortalInfo | None = None


@dataclass(frozen=True, repr=False)
class Credentials:
    username: str
    password: str = field(repr=False)
    service: str = "default"


@dataclass(frozen=True)
class LoginResult:
    message: str


class UPCError(RuntimeError):
    """Base error for this program."""


class TransportError(UPCError):
    """The HTTP request could not reach its destination."""


class UnsafePortalError(UPCError):
    """A redirect or destination is outside the fixed UPC allowlist."""


class CredentialError(UPCError):
    """The credential file is absent, malformed, or insufficiently protected."""


class LoginRejected(UPCError):
    """The portal explicitly rejected the login."""


class LoginProtocolError(UPCError):
    """The portal returned an unexpected response."""


class Transport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 8.0,
    ) -> HttpResponse: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


class UrllibTransport:
    """Small direct HTTP transport.

    Proxy environment variables are deliberately ignored so that campus-network
    credentials cannot be forwarded to a configured HTTP proxy.
    """

    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
        )

    def request(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 8.0,
    ) -> HttpResponse:
        request_headers = {"User-Agent": USER_AGENT}
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(
            url,
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                body = response.read(256 * 1024)
                return HttpResponse(
                    status=response.status,
                    headers=dict(response.headers.items()),
                    body=body,
                )
        except urllib.error.HTTPError as exc:
            # With redirects disabled, urllib exposes 30x responses as
            # HTTPError. They are expected inputs to captive-portal discovery.
            body = exc.read(256 * 1024)
            return HttpResponse(
                status=exc.code,
                headers=dict(exc.headers.items()),
                body=body,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransportError(f"{method} {url} failed: {exc}") from exc


def _resolved_location(source_url: str, response: HttpResponse) -> str | None:
    if response.status not in {301, 302, 303, 307, 308}:
        return None
    location = response.header("Location")
    if not location:
        return None
    return urllib.parse.urljoin(source_url, location)


def _redacted_redirect(url: str) -> str:
    """Return a one-line redirect target without query data or credentials."""

    try:
        parsed = urllib.parse.urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return "<invalid redirect>"
    if not parsed.scheme or not hostname:
        return "<invalid redirect>"

    safe_scheme = "".join(
        character
        for character in parsed.scheme.lower()
        if character.isascii() and (character.isalnum() or character in "+-.")
    )
    safe_host = "".join(
        character
        for character in hostname.lower()
        if character.isascii() and (character.isalnum() or character in ".-:")
    )
    if not safe_scheme or not safe_host:
        return "<invalid redirect>"
    if ":" in safe_host and not safe_host.startswith("["):
        safe_host = f"[{safe_host}]"
    authority = f"{safe_host}:{port}" if port is not None else safe_host
    safe_path = "".join(
        character if character.isprintable() and character not in "\r\n" else "?"
        for character in (parsed.path or "/")[:512]
    )
    return f"{safe_scheme}://{authority}{safe_path}"


def _double_quote(value: str) -> str:
    """Match the WLAN portal's encodeURIComponent(encodeURIComponent(...))."""

    return urllib.parse.quote(
        urllib.parse.quote(value, safe=""),
        safe="",
    )


def _is_allowed_url(url: str) -> bool:
    if "\r" in url or "\n" in url:
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    expected_port = 80 if parsed.scheme == "http" else 443
    return (
        parsed.scheme in {"http", "https"}
        and parsed.hostname is not None
        and parsed.hostname.lower() in ALLOWED_REDIRECT_HOSTS
        and parsed.username is None
        and parsed.password is None
        and port in {None, expected_port}
    )


def _is_success_url(url: str) -> bool:
    if not _is_allowed_url(url):
        return False
    path = urllib.parse.urlsplit(url).path.lower()
    return path.endswith("/success.jsp") or path.endswith("/redirectortosuccess.jsp")


def _portal_from_redirect(url: str) -> PortalInfo:
    if not _is_allowed_url(url):
        raise UnsafePortalError("redirect host is not an approved UPC portal")
    if _is_success_url(url):
        raise LoginProtocolError("success redirect is not a login portal")

    parsed = urllib.parse.urlsplit(url)
    if parsed.path.lower() != "/eportal/index.jsp":
        raise LoginProtocolError("redirect path is not the UPC login portal")
    query = parsed.query
    if not query or len(query) > 8192:
        raise LoginProtocolError("portal redirect has no usable query string")

    try:
        query_fields = urllib.parse.parse_qsl(
            query,
            keep_blank_values=True,
            strict_parsing=False,
            max_num_fields=128,
        )
    except ValueError as exc:
        raise LoginProtocolError("portal query is malformed") from exc
    client_addresses = [
        value for key, value in query_fields if key.lower() in {"wlanuserip", "userip"}
    ]
    if not client_addresses:
        raise LoginProtocolError("portal query does not identify the client IP")
    try:
        for value in client_addresses:
            ipaddress.ip_address(value)
    except ValueError as exc:
        raise LoginProtocolError("portal query has an invalid client IP") from exc

    hostname = (parsed.hostname or "").lower()
    return PortalInfo(
        query_string=query,
        referer=url,
        base_url=_PORTAL_AUTH_BASE_URLS[hostname],
    )


class UPCClient:
    def __init__(
        self,
        transport: Transport | None = None,
        timeout: float = 8.0,
        *,
        check_url: str = CHECK_URL,
        online_check: Callable[[HttpResponse], bool] | None = None,
    ):
        self.transport = transport or UrllibTransport()
        self.timeout = timeout
        self.check_url = check_url
        self.online_check = online_check or (lambda response: response.status == 204)

    def probe(self) -> ProbeResult:
        """Classify connectivity without ever submitting credentials."""

        try:
            response = self.transport.request(
                "GET",
                self.check_url,
                timeout=self.timeout,
            )
        except TransportError:
            return self._probe_known_portal()

        if self.online_check(response):
            return ProbeResult(
                NetworkState.ONLINE,
                f"direct connectivity check succeeded (HTTP {response.status})",
            )

        location = _resolved_location(self.check_url, response)
        if location:
            return self._classify_redirect(location)

        return self._probe_known_portal()

    def _probe_known_portal(self) -> ProbeResult:
        reached_any = False
        last_detail = "no discovery endpoint was reachable"

        for url in DISCOVERY_URLS:
            try:
                response = self.transport.request(
                    "GET",
                    url,
                    timeout=self.timeout,
                )
            except TransportError as exc:
                last_detail = str(exc)
                continue

            reached_any = True
            location = _resolved_location(url, response)
            if location:
                return self._classify_redirect(location)

            text = response.body.decode("utf-8", errors="replace").lower()
            if "interface.do?method=login" in text or "loginlink_div" in text:
                last_detail = (
                    "UPC portal page was reachable but supplied no login query"
                )
            else:
                last_detail = (
                    f"unexpected response from {urllib.parse.urlsplit(url).hostname}"
                )

        if reached_any:
            return ProbeResult(NetworkState.UNKNOWN, last_detail)
        return ProbeResult(NetworkState.OFFLINE, last_detail)

    @staticmethod
    def _classify_redirect(location: str) -> ProbeResult:
        if not _is_allowed_url(location):
            return ProbeResult(
                NetworkState.UNKNOWN,
                "refused a redirect outside the UPC portal allowlist: "
                f"{_redacted_redirect(location)}",
            )
        if _is_success_url(location):
            return ProbeResult(
                NetworkState.UNKNOWN,
                "UPC portal reports a session but external connectivity is unconfirmed",
            )
        try:
            portal = _portal_from_redirect(location)
        except (UnsafePortalError, LoginProtocolError) as exc:
            return ProbeResult(NetworkState.UNKNOWN, str(exc))
        return ProbeResult(
            NetworkState.CAPTIVE,
            "UPC login portal detected",
            portal=portal,
        )

    def login(self, portal: PortalInfo, credentials: Credentials) -> LoginResult:
        _validate_credentials(credentials)
        # Revalidate even if PortalInfo was constructed by another caller.
        validated = _portal_from_redirect(portal.referer)
        if portal.base_url != validated.base_url:
            raise UnsafePortalError("authentication destination was modified")
        if validated.query_string != portal.query_string:
            raise UnsafePortalError("portal query does not match its referer")

        fields = (
            ("userId", credentials.username),
            ("password", credentials.password),
            ("service", credentials.service),
            ("queryString", portal.query_string),
            ("operatorPwd", ""),
            ("operatorUserId", ""),
            ("validcode", ""),
            ("passwordEncrypt", "false"),
        )
        if validated.base_url == WLAN_AUTH_BASE_URL:
            encoded = "&".join(
                f"{key}={_double_quote(value)}" for key, value in fields
            ).encode("ascii")
        else:
            encoded = urllib.parse.urlencode(fields).encode("utf-8")

        response = self.transport.request(
            "POST",
            f"{validated.base_url}/eportal/InterFace.do?method=login",
            data=encoded,
            headers={
                "Accept": "*/*",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Origin": validated.base_url,
                "Referer": portal.referer,
            },
            timeout=self.timeout,
        )
        if response.status < 200 or response.status >= 300:
            raise LoginProtocolError(f"portal login returned HTTP {response.status}")

        payload = None
        last_decode_error: UnicodeError | json.JSONDecodeError | None = None
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                payload = json.loads(response.body.decode(encoding))
                break
            except (UnicodeError, json.JSONDecodeError) as exc:
                last_decode_error = exc
        if payload is None:
            raise LoginProtocolError(
                "portal login response was not JSON"
            ) from last_decode_error

        if not isinstance(payload, dict):
            raise LoginProtocolError("portal login response must be a JSON object")

        result = payload.get("result")
        message = payload.get("message", "未提供原因")
        if not isinstance(result, str):
            raise LoginProtocolError("portal login response has an invalid result")
        if not isinstance(message, str):
            raise LoginProtocolError("portal login response has an invalid message")
        if result.lower() != "success":
            raise LoginRejected(message)
        return LoginResult(message=message)


def _validate_credentials(credentials: Credentials) -> None:
    if not credentials.username or credentials.username.strip() != credentials.username:
        raise CredentialError("username is empty or has surrounding whitespace")
    if len(credentials.username) > 256:
        raise CredentialError("username is too long")
    if "\n" in credentials.username or "\r" in credentials.username:
        raise CredentialError("username contains a line break")
    if not credentials.password:
        raise CredentialError("password is empty")
    if len(credentials.password) > 4096:
        raise CredentialError("password is too long")
    if "\n" in credentials.password or "\r" in credentials.password:
        raise CredentialError("password contains a line break")
    if credentials.service not in ALLOWED_SERVICES:
        allowed = ", ".join(sorted(ALLOWED_SERVICES))
        raise CredentialError(f"service must be one of: {allowed}")


def load_credentials(path: str | os.PathLike[str]) -> Credentials:
    credential_path = Path(path)
    try:
        file_stat = credential_path.stat()
    except OSError as exc:
        raise CredentialError(
            f"cannot stat credential file: {credential_path}"
        ) from exc

    if not stat.S_ISREG(file_stat.st_mode):
        raise CredentialError("credential path is not a regular file")
    if file_stat.st_size > 16 * 1024:
        raise CredentialError("credential file is unexpectedly large")

    systemd_managed = _is_systemd_managed_credential(credential_path)
    if os.name == "posix" and not systemd_managed:
        if file_stat.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise CredentialError(
                "credential file must not grant group or other permissions"
            )
        current_uid = os.geteuid()
        if file_stat.st_uid not in {0, current_uid}:
            raise CredentialError(
                "credential file must be owned by root or the service user"
            )

    try:
        raw = credential_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CredentialError("credential file is not valid UTF-8 JSON") from exc

    if not isinstance(data, dict):
        raise CredentialError("credential file must contain a JSON object")

    username = data.get("username")
    password = data.get("password")
    service = data.get("service", "default")
    if not isinstance(username, str):
        raise CredentialError("username must be a JSON string")
    if not isinstance(password, str):
        raise CredentialError("password must be a JSON string")
    if not isinstance(service, str):
        raise CredentialError("service must be a JSON string")

    credentials = Credentials(
        username=username,
        password=password,
        service=service,
    )
    _validate_credentials(credentials)
    return credentials


def _is_systemd_managed_credential(credential_path: Path) -> bool:
    """Recognize the read-only per-unit credential directory from systemd.

    systemd already makes this directory accessible only to the unit's
    User=/DynamicUser= identity and root. Its presented mode bits therefore
    are not equivalent to those of a normal file in /etc.
    """

    directory_value = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory_value:
        return False
    managed_directory = Path(directory_value)
    if not managed_directory.is_absolute():
        return False
    try:
        return os.path.samefile(credential_path.parent, managed_directory)
    except OSError:
        return False
