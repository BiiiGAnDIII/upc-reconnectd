from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .core import (
    CredentialError,
    LoginProtocolError,
    LoginRejected,
    NetworkState,
    TransportError,
    UPCClient,
    load_credentials,
)
from .daemon import run_cycle, run_daemon
from .mail import MailDeliveryError, SMTPNotifier, load_mail_config


def _default_credential_path() -> str:
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if credential_dir:
        return os.path.join(credential_dir, "account.json")
    return "/etc/upc-reconnectd/account.json"


def _default_mail_credential_path() -> str:
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if credential_dir:
        return os.path.join(credential_dir, "mail.json")
    return "/etc/upc-reconnectd/mail.json"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="upc-reconnectd",
        description="UPC（华东）校园网自动重连守护程序",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "--timeout",
        type=float,
        default=8.0,
        help="单次 HTTP 请求超时秒数（默认 8）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    status = subparsers.add_parser("status", help="只检测状态，不读取凭据")
    status.add_argument("--json", action="store_true", help="输出 JSON")

    once = subparsers.add_parser("once", help="需要时登录一次")
    once.add_argument(
        "--credentials",
        default=_default_credential_path(),
        help="凭据 JSON 路径",
    )

    mail_test = subparsers.add_parser("mail-test", help="发送一封 SMTP 测试邮件")
    mail_test.add_argument(
        "--credentials",
        default=_default_mail_credential_path(),
        help="邮件凭据 JSON 路径",
    )

    daemon = subparsers.add_parser("daemon", help="持续检测并在门户出现时重登")
    daemon.add_argument(
        "--credentials",
        default=_default_credential_path(),
        help="凭据 JSON 路径",
    )
    daemon.add_argument(
        "--interval",
        type=float,
        default=300.0,
        help="正常检测间隔秒数（默认 300）",
    )
    daemon.add_argument(
        "--retry-base",
        type=float,
        default=30.0,
        help="确认故障后的首次重试秒数（默认 30）",
    )
    daemon.add_argument(
        "--max-backoff",
        type=float,
        default=300.0,
        help="失败退避上限秒数（默认 300）",
    )
    daemon.add_argument(
        "--confirm-delay",
        type=float,
        default=10.0,
        help="首次异常探测后的复核等待秒数（默认 10）",
    )
    daemon.add_argument(
        "--verify-delay",
        type=float,
        default=3.0,
        help="登录后等待验证秒数（默认 3）",
    )
    daemon.add_argument(
        "--max-login-attempts",
        "--max-rejections",
        dest="max_login_attempts",
        type=int,
        default=3,
        help="一次掉线期间最多提交多少次凭据（默认 3）",
    )
    daemon.add_argument(
        "--mail-credentials",
        default=None,
        help="可选邮件凭据路径；systemd 下会自动发现 mail.json",
    )
    return parser


def _validate_positive(
    parser: argparse.ArgumentParser, name: str, value: float
) -> None:
    if value <= 0:
        parser.error(f"{name} 必须大于 0")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _validate_positive(parser, "--timeout", args.timeout)
    client = UPCClient(timeout=args.timeout)

    if args.command == "status":
        result = client.probe()
        if args.json:
            print(
                json.dumps(
                    {
                        "state": result.state.value,
                        "detail": result.detail,
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(f"{result.state.value}: {result.detail}")
        return 0 if result.state is NetworkState.ONLINE else 1

    if args.command == "mail-test":
        try:
            notifier = SMTPNotifier(load_mail_config(args.credentials))
            notifier.send_test()
        except CredentialError as exc:
            print(f"mail credential error: {exc}", file=sys.stderr)
            return 2
        except MailDeliveryError as exc:
            print(f"mail delivery error: {exc}", file=sys.stderr)
            return 6
        print("test email sent")
        return 0

    try:
        credentials = load_credentials(args.credentials)
    except CredentialError as exc:
        print(f"credential error: {exc}", file=sys.stderr)
        return 2

    if args.command == "once":
        try:
            result = run_cycle(client, credentials)
        except LoginRejected as exc:
            print(f"login rejected: {exc}", file=sys.stderr)
            return 3
        except (LoginProtocolError, TransportError) as exc:
            print(f"login protocol error: {exc}", file=sys.stderr)
            return 4

        if result.login_succeeded:
            time.sleep(3.0)
            verified = client.probe()
            if verified.state is NetworkState.ONLINE:
                print("login accepted and external connectivity verified")
                return 0
            print(
                "login accepted but external connectivity was not verified: "
                f"{verified.state.value}",
                file=sys.stderr,
            )
            return 5
        print(f"{result.probe.state.value}: {result.probe.detail}")
        return 0 if result.probe.state is NetworkState.ONLINE else 1

    _validate_positive(parser, "--interval", args.interval)
    _validate_positive(parser, "--retry-base", args.retry_base)
    _validate_positive(parser, "--max-backoff", args.max_backoff)
    _validate_positive(parser, "--confirm-delay", args.confirm_delay)
    _validate_positive(parser, "--verify-delay", args.verify_delay)
    _validate_positive(
        parser,
        "--max-login-attempts",
        args.max_login_attempts,
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    notifier = None
    mail_path_value = args.mail_credentials
    if mail_path_value is None:
        candidate = Path(_default_mail_credential_path())
        if candidate.is_file():
            mail_path_value = str(candidate)
    if mail_path_value is not None:
        try:
            notifier = SMTPNotifier(load_mail_config(mail_path_value))
        except CredentialError as exc:
            logging.getLogger("upc_reconnectd").error(
                "email notifications disabled: %s",
                exc,
            )
            notifier = None

    stop_event = threading.Event()

    def request_stop(signum, frame):  # noqa: ANN001
        logging.getLogger("upc_reconnectd").info(
            "received signal %s; stopping",
            signum,
        )
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    run_daemon(
        client,
        credentials,
        stop_event,
        interval=args.interval,
        retry_base=args.retry_base,
        max_backoff=args.max_backoff,
        confirm_delay=args.confirm_delay,
        verify_delay=args.verify_delay,
        max_login_attempts=args.max_login_attempts,
        notifier=notifier,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
