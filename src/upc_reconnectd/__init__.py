"""UPC campus-network reconnection service."""

from .core import (
    AUTH_BASE_URL,
    Credentials,
    LoginRejected,
    NetworkState,
    ProbeResult,
    UPCClient,
    load_credentials,
)
from .version import __version__

__all__ = [
    "__version__",
    "AUTH_BASE_URL",
    "Credentials",
    "LoginRejected",
    "NetworkState",
    "ProbeResult",
    "UPCClient",
    "load_credentials",
]
