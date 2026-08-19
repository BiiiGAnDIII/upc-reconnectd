from __future__ import annotations

import ctypes
import http.client
import json
import os
import socket
import tempfile
import urllib.parse
from collections.abc import Mapping
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from .core import (
    USER_AGENT,
    HttpResponse,
    TransportError,
    UPCClient,
)

DIRECT_CHECK_URL = "http://1.1.1.1/cdn-cgi/trace"
DIRECT_CHECK_LOCATION = "https://1.1.1.1/cdn-cgi/trace"
IP_UNICAST_IF = 31
CRYPTPROTECT_UI_FORBIDDEN = 0x1
ERROR_ALREADY_EXISTS = 183
MAX_RESPONSE_BYTES = 256 * 1024

_FIXED_TARGETS = {
    "1.1.1.1": "1.1.1.1",
    "121.251.251.207": "121.251.251.207",
    "lan.upc.edu.cn": "121.251.251.207",
    "wlan.upc.edu.cn": "121.251.251.217",
}


@dataclass(frozen=True)
class WindowsSettings:
    interface_index: int
    interface_alias: str
    interval: float = 300.0
    retry_base: float = 30.0
    max_backoff: float = 300.0
    confirm_delay: float = 10.0
    max_login_attempts: int = 3


class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


class _InterfaceBoundHTTPConnection(http.client.HTTPConnection):
    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float,
        interface_index: int,
    ) -> None:
        super().__init__(host, port, timeout=timeout)
        self.interface_index = interface_index
        self.local_address: tuple[str, int] | None = None

    def connect(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.setsockopt(
                socket.IPPROTO_IP,
                IP_UNICAST_IF,
                socket.htonl(self.interface_index),
            )
            sock.connect((self.host, self.port))
            local_address = sock.getsockname()
            if local_address[0].startswith("198.18.") or local_address[0].startswith(
                "198.19."
            ):
                raise OSError(
                    "interface-bound socket still selected the Mihomo fake-IP range"
                )
        except Exception:
            sock.close()
            raise
        self.local_address = local_address
        self.sock = sock


class WindowsInterfaceTransport:
    """HTTP transport that pins each socket to one physical Windows interface.

    It accepts only the fixed direct probe and the audited UPC portal targets.
    DNS is never consulted, so a TUN fake-DNS response cannot redirect campus
    credentials into the proxy path.
    """

    def __init__(self, interface_index: int) -> None:
        if os.name != "nt":
            raise OSError("Windows interface binding is only available on Windows")
        if not isinstance(interface_index, int) or isinstance(interface_index, bool):
            raise ValueError("interface_index must be an integer")
        if interface_index <= 0:
            raise ValueError("interface_index must be positive")
        self.interface_index = interface_index
        self.last_local_address: tuple[str, int] | None = None

    def request(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 8.0,
    ) -> HttpResponse:
        parsed = urllib.parse.urlsplit(url)
        hostname = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "http"
            or parsed.username is not None
            or parsed.password is not None
            or hostname not in _FIXED_TARGETS
        ):
            raise TransportError("refused a URL outside the Windows direct allowlist")
        if parsed.port not in {None, 80}:
            raise TransportError("refused a nonstandard HTTP port")

        target_ip = _FIXED_TARGETS[hostname]
        path = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        request_headers = {
            "User-Agent": USER_AGENT,
            "Host": parsed.netloc,
            "Connection": "close",
        }
        if headers:
            request_headers.update(headers)

        connection = _InterfaceBoundHTTPConnection(
            target_ip,
            80,
            timeout=timeout,
            interface_index=self.interface_index,
        )
        try:
            connection.request(
                method,
                path,
                body=data,
                headers=request_headers,
            )
            response = connection.getresponse()
            body = response.read(MAX_RESPONSE_BYTES)
            self.last_local_address = connection.local_address
            return HttpResponse(
                status=response.status,
                headers=dict(response.getheaders()),
                body=body,
            )
        except (OSError, TimeoutError, http.client.HTTPException) as exc:
            raise TransportError(f"{method} {url} failed: {exc}") from exc
        finally:
            connection.close()


def cloudflare_direct_online(response: HttpResponse) -> bool:
    server = (response.header("Server") or "").strip().lower()
    location = (response.header("Location") or "").strip()
    return (
        response.status == 301
        and server == "cloudflare"
        and location == DIRECT_CHECK_LOCATION
    )


def build_windows_client(
    settings: WindowsSettings,
    *,
    timeout: float = 8.0,
) -> tuple[UPCClient, WindowsInterfaceTransport]:
    transport = WindowsInterfaceTransport(settings.interface_index)
    client = UPCClient(
        transport=transport,
        timeout=timeout,
        check_url=DIRECT_CHECK_URL,
        online_check=cloudflare_direct_online,
    )
    return client, transport


def _validate_settings(settings: WindowsSettings) -> None:
    if not isinstance(settings.interface_index, int) or isinstance(
        settings.interface_index,
        bool,
    ):
        raise ValueError("interface_index must be an integer")
    if settings.interface_index <= 0:
        raise ValueError("interface_index must be positive")
    if (
        not settings.interface_alias
        or len(settings.interface_alias) > 256
        or settings.interface_alias.strip() != settings.interface_alias
        or "\r" in settings.interface_alias
        or "\n" in settings.interface_alias
    ):
        raise ValueError("interface_alias is invalid")
    intervals = (
        settings.interval,
        settings.retry_base,
        settings.max_backoff,
        settings.confirm_delay,
    )
    if any(
        not isinstance(value, int | float) or isinstance(value, bool) or value <= 0
        for value in intervals
    ):
        raise ValueError("poll intervals must be positive")
    if (
        not isinstance(settings.max_login_attempts, int)
        or isinstance(settings.max_login_attempts, bool)
        or settings.max_login_attempts <= 0
    ):
        raise ValueError("max_login_attempts must be a positive integer")


def save_settings(path: Path, settings: WindowsSettings) -> None:
    _validate_settings(settings)
    payload = {
        "interface_index": settings.interface_index,
        "interface_alias": settings.interface_alias,
        "interval": settings.interval,
        "retry_base": settings.retry_base,
        "max_backoff": settings.max_backoff,
        "confirm_delay": settings.confirm_delay,
        "max_login_attempts": settings.max_login_attempts,
    }
    _atomic_write(
        path,
        (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )


def load_settings(path: Path) -> WindowsSettings:
    try:
        if path.stat().st_size > 16 * 1024:
            raise ValueError("settings file is unexpectedly large")
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load Windows settings: {path}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Windows settings must contain a JSON object")

    settings = WindowsSettings(
        interface_index=payload.get("interface_index"),
        interface_alias=payload.get("interface_alias"),
        interval=payload.get("interval", 300.0),
        retry_base=payload.get("retry_base", 30.0),
        max_backoff=payload.get("max_backoff", 300.0),
        confirm_delay=payload.get("confirm_delay", 10.0),
        max_login_attempts=payload.get("max_login_attempts", 3),
    )
    _validate_settings(settings)
    return settings


def protect_bytes(data: bytes) -> bytes:
    if os.name != "nt":
        raise OSError("DPAPI is only available on Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    source_buffer = ctypes.create_string_buffer(data)
    source = DATA_BLOB(
        len(data),
        ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)),
    )
    protected = DATA_BLOB()
    if not crypt32.CryptProtectData(
        ctypes.byref(source),
        "UPC Reconnectd credential",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(protected),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(protected.pbData, protected.cbData)
    finally:
        kernel32.LocalFree(protected.pbData)


def unprotect_bytes(data: bytes) -> bytes:
    if os.name != "nt":
        raise OSError("DPAPI is only available on Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    source_buffer = ctypes.create_string_buffer(data)
    source = DATA_BLOB(
        len(data),
        ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)),
    )
    plaintext = DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(source),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(plaintext),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(plaintext.pbData, plaintext.cbData)
    finally:
        kernel32.LocalFree(plaintext.pbData)


def save_protected_json(path: Path, payload: dict[str, object]) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    _atomic_write(path, protect_bytes(raw))


def load_protected_json(path: Path) -> dict[str, object]:
    try:
        if path.stat().st_size > 64 * 1024:
            raise ValueError("protected credential file is unexpectedly large")
        raw = unprotect_bytes(path.read_bytes())
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load DPAPI credential: {path}") from exc
    if not isinstance(payload, dict):
        raise ValueError("DPAPI credential must contain a JSON object")
    return payload


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def acquire_single_instance(name: str) -> int | None:
    if os.name != "nt":
        raise OSError("Windows mutexes are only available on Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [
        wintypes.LPVOID,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)
