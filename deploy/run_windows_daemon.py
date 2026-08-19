from __future__ import annotations

import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT / "src"))

from upc_reconnectd.windows_cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(["daemon"]))
