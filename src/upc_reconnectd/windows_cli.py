from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import signal
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .core import (
    Credentials,
    NetworkState,
    _validate_credentials,
)
from .daemon import run_daemon
from .mail import MailConfig, SMTPNotifier
from .windows import (
    WindowsSettings,
    acquire_single_instance,
    build_windows_client,
    load_protected_json,
    load_settings,
    save_protected_json,
    save_settings,
)


def _data_root() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("LOCALAPPDATA is not defined")
    return Path(local_app_data) / "upc-reconnectd"


def _parser() -> argparse.ArgumentParser:
    root = _data_root()
    parser = argparse.ArgumentParser(
        description="Windows UPC Reconnectd（物理网卡直连、绕过 TUN）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    configure = subparsers.add_parser("configure", help="交互配置 DPAPI 凭据")
    configure.add_argument("--interface-index", required=True, type=int)
    configure.add_argument("--interface-alias", required=True)
    configure.add_argument(
        "--settings",
        type=Path,
        default=root / "settings.json",
    )
    configure.add_argument(
        "--credentials",
        type=Path,
        default=root / "account.dat",
    )

    status = subparsers.add_parser("status", help="只检测物理链路，不登录")
    status.add_argument(
        "--settings",
        type=Path,
        default=root / "settings.json",
    )

    configure_mail = subparsers.add_parser(
        "configure-mail",
        help="配置 Gmail 并发送测试邮件",
    )
    configure_mail.add_argument(
        "--credentials",
        type=Path,
        default=root / "mail.dat",
    )

    mail_test = subparsers.add_parser("mail-test", help="发送 Gmail 测试邮件")
    mail_test.add_argument(
        "--credentials",
        type=Path,
        default=root / "mail.dat",
    )

    daemon = subparsers.add_parser("daemon", help="持续检测并自动重连")
    daemon.add_argument(
        "--settings",
        type=Path,
        default=root / "settings.json",
    )
    daemon.add_argument(
        "--credentials",
        type=Path,
        default=root / "account.dat",
    )
    daemon.add_argument(
        "--log",
        type=Path,
        default=root / "upc-reconnectd.log",
    )
    daemon.add_argument(
        "--mail-credentials",
        type=Path,
        default=root / "mail.dat",
    )
    return parser


def _read_credentials() -> Credentials:
    username = input("UPC 登录账号: ").strip()
    service = (
        input("服务 [default/unicom/cmcc/ctcc/local]（默认 default）: ").strip()
        or "default"
    )
    first = getpass.getpass("UPC 密码（不会显示）: ")
    second = getpass.getpass("再次输入 UPC 密码: ")
    if first != second:
        raise ValueError("两次密码输入不一致")
    credentials = Credentials(username=username, password=first, service=service)
    _validate_credentials(credentials)
    return credentials


def _credentials_payload(credentials: Credentials) -> dict[str, object]:
    return {
        "username": credentials.username,
        "password": credentials.password,
        "service": credentials.service,
    }


def _credentials_from_payload(payload: dict[str, object]) -> Credentials:
    username = payload.get("username")
    password = payload.get("password")
    service = payload.get("service", "default")
    if not isinstance(username, str):
        raise ValueError("DPAPI username is invalid")
    if not isinstance(password, str):
        raise ValueError("DPAPI password is invalid")
    if not isinstance(service, str):
        raise ValueError("DPAPI service is invalid")
    credentials = Credentials(username, password, service)
    _validate_credentials(credentials)
    return credentials


def _read_gmail_config() -> MailConfig:
    address = input("Gmail 地址: ").strip()
    recipient = input("接收地址（默认同 Gmail 地址）: ").strip() or address
    first = getpass.getpass("Gmail 应用专用密码（不会显示）: ").replace(" ", "")
    second = getpass.getpass("再次输入应用专用密码: ").replace(" ", "")
    if first != second:
        raise ValueError("两次应用专用密码输入不一致")
    config = MailConfig(
        host="smtp.gmail.com",
        port=465,
        security="ssl",
        username=address,
        password=first,
        sender=address,
        recipients=(recipient,),
        timeout=15.0,
    )
    SMTPNotifier(config)
    return config


def _mail_config_payload(config: MailConfig) -> dict[str, object]:
    return {
        "host": config.host,
        "port": config.port,
        "security": config.security,
        "username": config.username,
        "password": config.password,
        "sender": config.sender,
        "recipients": list(config.recipients),
        "timeout": config.timeout,
    }


def _mail_config_from_payload(payload: dict[str, object]) -> MailConfig:
    host = payload.get("host")
    port = payload.get("port")
    security = payload.get("security")
    username = payload.get("username")
    password = payload.get("password")
    sender = payload.get("sender")
    recipients = payload.get("recipients")
    timeout = payload.get("timeout", 15.0)
    if not isinstance(host, str):
        raise ValueError("DPAPI SMTP host is invalid")
    if not isinstance(port, int) or isinstance(port, bool):
        raise ValueError("DPAPI SMTP port is invalid")
    if not isinstance(security, str):
        raise ValueError("DPAPI SMTP security is invalid")
    if not isinstance(username, str):
        raise ValueError("DPAPI SMTP username is invalid")
    if not isinstance(password, str):
        raise ValueError("DPAPI SMTP password is invalid")
    if not isinstance(sender, str):
        raise ValueError("DPAPI SMTP sender is invalid")
    if not isinstance(recipients, list) or not all(
        isinstance(item, str) for item in recipients
    ):
        raise ValueError("DPAPI SMTP recipients are invalid")
    if not isinstance(timeout, int | float) or isinstance(timeout, bool):
        raise ValueError("DPAPI SMTP timeout is invalid")
    config = MailConfig(
        host=host,
        port=port,
        security=security,
        username=username,
        password=password,
        sender=sender,
        recipients=tuple(recipients),
        timeout=float(timeout),
    )
    SMTPNotifier(config)
    return config


def _configure_logging(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("upc_reconnectd")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = RotatingFileHandler(
        log_path,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


def _configure(args: argparse.Namespace) -> int:
    settings = WindowsSettings(
        interface_index=args.interface_index,
        interface_alias=args.interface_alias,
    )
    client, transport = build_windows_client(settings)
    result = client.probe()
    local_source = (
        transport.last_local_address[0]
        if transport.last_local_address is not None
        else None
    )
    print(
        "物理接口探测："
        f"{result.state.value}；接口={settings.interface_alias}"
        f"({settings.interface_index})；源地址={local_source or '未建立连接'}"
    )
    if local_source is not None and local_source.startswith(("198.18.", "198.19.")):
        raise RuntimeError("探测仍然经过 Mihomo TUN，拒绝保存配置")

    credentials = _read_credentials()
    save_settings(args.settings, settings)
    save_protected_json(args.credentials, _credentials_payload(credentials))
    roundtrip = _credentials_from_payload(load_protected_json(args.credentials))
    if roundtrip != credentials:
        raise RuntimeError("DPAPI credential round-trip verification failed")
    print(f"设置已写入：{args.settings}")
    print(f"凭据已由当前 Windows 用户的 DPAPI 加密：{args.credentials}")
    return 0


def _configure_mail(args: argparse.Namespace) -> int:
    config = _read_gmail_config()
    SMTPNotifier(config).send_test()
    save_protected_json(args.credentials, _mail_config_payload(config))
    roundtrip = _mail_config_from_payload(load_protected_json(args.credentials))
    if roundtrip != config:
        raise RuntimeError("DPAPI mail credential round-trip verification failed")
    print("测试邮件已发送")
    print(f"邮件凭据已由当前 Windows 用户的 DPAPI 加密：{args.credentials}")
    return 0


def _mail_test(args: argparse.Namespace) -> int:
    config = _mail_config_from_payload(load_protected_json(args.credentials))
    SMTPNotifier(config).send_test()
    print("测试邮件已发送")
    return 0


def _status(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    client, transport = build_windows_client(settings)
    result = client.probe()
    local_source = (
        transport.last_local_address[0]
        if transport.last_local_address is not None
        else None
    )
    print(
        json.dumps(
            {
                "state": result.state.value,
                "detail": result.detail,
                "interface_alias": settings.interface_alias,
                "interface_index": settings.interface_index,
                "local_source": local_source,
                "tun_bypassed": bool(
                    local_source and not local_source.startswith(("198.18.", "198.19."))
                ),
            },
            ensure_ascii=False,
        )
    )
    return 0 if result.state is NetworkState.ONLINE else 1


def _daemon(args: argparse.Namespace) -> int:
    logger = _configure_logging(args.log)
    mutex = acquire_single_instance("Local\\UPCReconnectd")
    if mutex is None:
        logger.info("another Windows UPC Reconnectd daemon is already running")
        return 0

    try:
        settings = load_settings(args.settings)
        credentials = _credentials_from_payload(load_protected_json(args.credentials))
        client, transport = build_windows_client(settings)
        notifier = None
        if args.mail_credentials.is_file():
            notifier = SMTPNotifier(
                _mail_config_from_payload(load_protected_json(args.mail_credentials))
            )
    except Exception:
        logger.exception("Windows daemon configuration failed")
        return 2

    logger.info(
        "Windows daemon started: interface=%s(%d), interval=%.0fs, "
        "confirm_delay=%.0fs, retry_base=%.0fs, max_login_attempts=%d",
        settings.interface_alias,
        settings.interface_index,
        settings.interval,
        settings.confirm_delay,
        settings.retry_base,
        settings.max_login_attempts,
    )
    if notifier is None:
        logger.info("email notifications disabled: mail.dat is not configured")
    else:
        logger.info("email notifications enabled")
    stop_event = threading.Event()

    def request_stop(signum, frame):  # noqa: ANN001
        logger.info("received signal %s; stopping", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, request_stop)

    run_daemon(
        client,
        credentials,
        stop_event,
        interval=settings.interval,
        retry_base=settings.retry_base,
        max_backoff=settings.max_backoff,
        confirm_delay=settings.confirm_delay,
        max_login_attempts=settings.max_login_attempts,
        notifier=notifier,
        logger=logger,
    )
    logger.info("Windows daemon stopped")
    return 0


def main(argv: list[str] | None = None) -> int:
    if os.name != "nt":
        print("error: this command is only available on Windows", file=sys.stderr)
        return 2
    args = _parser().parse_args(argv)
    try:
        if args.command == "configure":
            return _configure(args)
        if args.command == "status":
            return _status(args)
        if args.command == "configure-mail":
            return _configure_mail(args)
        if args.command == "mail-test":
            return _mail_test(args)
        if args.command == "daemon":
            return _daemon(args)
    except KeyboardInterrupt:
        print("\n已取消", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
