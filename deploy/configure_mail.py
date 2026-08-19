#!/usr/bin/env python3
from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(PROJECT_SRC))

from upc_reconnectd.mail import MailConfig, _validate_mail_config  # noqa: E402

MAIL_TARGET = Path("/etc/upc-reconnectd/mail.json")
DROPIN_DIR = Path("/etc/systemd/system/upc-reconnectd.service.d")
DROPIN_TARGET = DROPIN_DIR / "10-mail-credential.conf"
PRESETS = {
    "qq": ("smtp.qq.com", 465, "ssl"),
    "163": ("smtp.163.com", 465, "ssl"),
    "gmail": ("smtp.gmail.com", 465, "ssl"),
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="在本机终端安全配置 UPC Reconnectd 邮件通知",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="明确替换已经存在的邮件配置",
    )
    return parser


def _read_nonempty(prompt: str) -> str:
    value = input(prompt).strip()
    if not value or "\r" in value or "\n" in value:
        raise ValueError("输入不能为空")
    return value


def _read_secret() -> str:
    first = getpass.getpass("SMTP 授权码/应用专用密码（不会显示）: ")
    second = getpass.getpass("再次输入授权码: ")
    if not first:
        raise ValueError("SMTP 授权码不能为空")
    if first != second:
        raise ValueError("两次授权码输入不一致")
    if "\r" in first or "\n" in first:
        raise ValueError("SMTP 授权码不能包含换行")
    return first


def _read_provider() -> tuple[str, int, str]:
    provider = (
        input("邮箱类型 [qq/163/gmail/custom]（默认 qq）: ").strip().lower() or "qq"
    )
    if provider in PRESETS:
        return PRESETS[provider]
    if provider != "custom":
        raise ValueError("邮箱类型必须是 qq、163、gmail 或 custom")

    host = _read_nonempty("SMTP 主机，例如 smtp.example.com: ")
    port_text = _read_nonempty("SMTP 端口: ")
    try:
        port = int(port_text)
    except ValueError as exc:
        raise ValueError("SMTP 端口必须是整数") from exc
    if port < 1 or port > 65535:
        raise ValueError("SMTP 端口必须在 1 到 65535 之间")
    security = input("加密方式 [ssl/starttls]（默认 ssl）: ").strip() or "ssl"
    if security not in {"ssl", "starttls"}:
        raise ValueError("加密方式必须是 ssl 或 starttls")
    return host, port, security


def _read_recipients() -> list[str]:
    raw = _read_nonempty("收件地址（多个地址用英文逗号分隔）: ")
    recipients = [item.strip() for item in raw.split(",") if item.strip()]
    if not recipients or len(recipients) > 10:
        raise ValueError("收件地址数量必须在 1 到 10 之间")
    if any("\r" in item or "\n" in item or "@" not in item for item in recipients):
        raise ValueError("收件地址格式无效")
    return recipients


def _atomic_json_write(payload: dict[str, object], *, replace: bool) -> None:
    if not MAIL_TARGET.parent.is_dir():
        raise RuntimeError(f"配置目录不存在: {MAIL_TARGET.parent}")
    if MAIL_TARGET.exists() and not replace:
        raise FileExistsError(
            f"邮件配置已经存在: {MAIL_TARGET}；如需替换，请添加 --replace"
        )

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".mail.json.",
        dir=MAIL_TARGET.parent,
        text=True,
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, MAIL_TARGET)
        os.chmod(MAIL_TARGET, 0o600)
        os.chown(MAIL_TARGET, 0, 0)
    finally:
        if temporary.exists():
            temporary.unlink()


def _atomic_dropin_write() -> None:
    DROPIN_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    content = "[Service]\nLoadCredential=mail.json:/etc/upc-reconnectd/mail.json\n"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".10-mail-credential.conf.",
        dir=DROPIN_DIR,
        text=True,
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o644)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, DROPIN_TARGET)
        os.chmod(DROPIN_TARGET, 0o644)
        os.chown(DROPIN_TARGET, 0, 0)
    finally:
        if temporary.exists():
            temporary.unlink()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if os.geteuid() != 0:
        print("error: 请使用 sudo 运行此配置器", file=sys.stderr)
        return 1
    if DROPIN_TARGET.exists() and not args.replace:
        print(
            f"error: 邮件 service drop-in 已存在: {DROPIN_TARGET}；"
            "如需替换，请添加 --replace",
            file=sys.stderr,
        )
        return 2

    try:
        host, port, security = _read_provider()
        username = _read_nonempty("SMTP 登录账号（通常是发件邮箱）: ")
        password = _read_secret()
        sender = input(f"发件地址（默认 {username}）: ").strip() or username
        recipients = _read_recipients()
        payload = {
            "host": host,
            "port": port,
            "security": security,
            "username": username,
            "password": password,
            "sender": sender,
            "recipients": recipients,
            "timeout": 15,
        }
        _validate_mail_config(
            MailConfig(
                host=host,
                port=port,
                security=security,
                username=username,
                password=password,
                sender=sender,
                recipients=tuple(recipients),
                timeout=15,
            )
        )
        _atomic_json_write(
            payload,
            replace=args.replace,
        )
        _atomic_dropin_write()
        subprocess.run(["systemctl", "daemon-reload"], check=True)
    except (EOFError, KeyboardInterrupt):
        print("\n已取消，未完成邮件配置", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"邮件凭据已安全写入 {MAIL_TARGET}，权限为 0600")
    print(f"systemd 凭据 drop-in 已写入 {DROPIN_TARGET}")
    print("服务尚未重启；请先发送测试邮件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
