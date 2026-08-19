from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from unittest import mock


def _load_configure_mail():
    script = Path(__file__).resolve().parents[1] / "deploy" / "configure_mail.py"
    spec = importlib.util.spec_from_file_location("configure_mail", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProviderPresetTests(unittest.TestCase):
    def test_gmail_preset(self) -> None:
        configure_mail = _load_configure_mail()

        with mock.patch("builtins.input", return_value="gmail"):
            result = configure_mail._read_provider()

        self.assertEqual(result, ("smtp.gmail.com", 465, "ssl"))

    def test_provider_is_case_insensitive(self) -> None:
        configure_mail = _load_configure_mail()

        with mock.patch("builtins.input", return_value="GMAIL"):
            result = configure_mail._read_provider()

        self.assertEqual(result, ("smtp.gmail.com", 465, "ssl"))


if __name__ == "__main__":
    unittest.main()
