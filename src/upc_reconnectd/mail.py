from __future__ import annotations

import json
import os
import smtplib
import socket
import ssl
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid, parseaddr
from pathlib import Path

from .core import (
    CredentialError,
    UPCError,
    _is_systemd_managed_credential,
)


@dataclass(frozen=True, repr=False)
class MailConfig:
    host: str
    port: int
    security: str
    username: str
    password: str = field(repr=False)
    sender: str
    recipients: tuple[str, ...]
    timeout: float = 15.0


class MailDeliveryError(UPCError):
    """SMTP delivery failed without affecting network recovery."""


def _validated_email(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise CredentialError(f"{field_name} must be a JSON string")
    if "\r" in value or "\n" in value:
        raise CredentialError(f"{field_name} contains a line break")
    display_name, address = parseaddr(value)
    if display_name or address != value or "@" not in address:
        raise CredentialError(f"{field_name} must be a plain email address")
    return address


def _validate_mail_config(config: MailConfig) -> None:
    if not config.host or any(
        char.isspace() or char in "/\r\n" for char in config.host
    ):
        raise CredentialError("SMTP host is invalid")
    if config.port < 1 or config.port > 65535:
        raise CredentialError("SMTP port must be between 1 and 65535")
    if config.security not in {"ssl", "starttls"}:
        raise CredentialError("SMTP security must be ssl or starttls")
    if not config.username:
        raise CredentialError("SMTP username is empty")
    if "\r" in config.username or "\n" in config.username:
        raise CredentialError("SMTP username contains a line break")
    if not config.password:
        raise CredentialError("SMTP authorization code is empty")
    if "\r" in config.password or "\n" in config.password:
        raise CredentialError("SMTP authorization code contains a line break")
    _validated_email(config.sender, "sender")
    if not config.recipients or len(config.recipients) > 10:
        raise CredentialError("recipients must contain between 1 and 10 addresses")
    for index, recipient in enumerate(config.recipients):
        _validated_email(recipient, f"recipients[{index}]")
    if config.timeout <= 0 or config.timeout > 60:
        raise CredentialError("SMTP timeout must be between 0 and 60 seconds")


def load_mail_config(path: str | os.PathLike[str]) -> MailConfig:
    config_path = Path(path)
    try:
        file_stat = config_path.stat()
    except OSError as exc:
        raise CredentialError(
            f"cannot stat mail credential file: {config_path}"
        ) from exc

    if not stat.S_ISREG(file_stat.st_mode):
        raise CredentialError("mail credential path is not a regular file")
    if file_stat.st_size > 32 * 1024:
        raise CredentialError("mail credential file is unexpectedly large")

    systemd_managed = _is_systemd_managed_credential(config_path)
    if os.name == "posix" and not systemd_managed:
        if file_stat.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise CredentialError(
                "mail credential file must not grant group or other permissions"
            )
        current_uid = os.geteuid()
        if file_stat.st_uid not in {0, current_uid}:
            raise CredentialError(
                "mail credential file must be owned by root or the service user"
            )

    try:
        raw = config_path.read_text(encoding="utf-8")
        payload = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CredentialError("mail credential file is not valid UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise CredentialError("mail credential file must contain a JSON object")

    recipients_value = payload.get("recipients")
    if not isinstance(recipients_value, list) or not all(
        isinstance(item, str) for item in recipients_value
    ):
        raise CredentialError("recipients must be a JSON array of strings")

    host = payload.get("host")
    security = payload.get("security")
    username = payload.get("username")
    password = payload.get("password")
    sender = payload.get("sender")
    port = payload.get("port")
    timeout = payload.get("timeout", 15.0)
    if not isinstance(host, str):
        raise CredentialError("SMTP host must be a JSON string")
    if not isinstance(security, str):
        raise CredentialError("SMTP security must be a JSON string")
    if not isinstance(username, str):
        raise CredentialError("SMTP username must be a JSON string")
    if not isinstance(password, str):
        raise CredentialError("SMTP password must be a JSON string")
    if not isinstance(sender, str):
        raise CredentialError("sender must be a JSON string")
    if not isinstance(port, int) or isinstance(port, bool):
        raise CredentialError("SMTP port must be a JSON integer")
    if not isinstance(timeout, int | float) or isinstance(timeout, bool):
        raise CredentialError("SMTP timeout must be a JSON number")

    config = MailConfig(
        host=host,
        port=port,
        security=security,
        username=username,
        password=password,
        sender=sender,
        recipients=tuple(recipients_value),
        timeout=float(timeout),
    )
    _validate_mail_config(config)
    return config


class SMTPNotifier:
    def __init__(
        self,
        config: MailConfig,
        *,
        smtp_factory: Callable[..., smtplib.SMTP] = smtplib.SMTP,
        smtp_ssl_factory: Callable[..., smtplib.SMTP_SSL] = smtplib.SMTP_SSL,
    ) -> None:
        _validate_mail_config(config)
        self.config = config
        self._smtp_factory = smtp_factory
        self._smtp_ssl_factory = smtp_ssl_factory

    def _message(self, subject: str, body: str) -> EmailMessage:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self.config.sender
        message["To"] = ", ".join(self.config.recipients)
        now = datetime.now().astimezone()
        message["Date"] = format_datetime(now)
        domain = self.config.sender.rsplit("@", 1)[-1]
        message["Message-ID"] = make_msgid(domain=domain)
        message.set_content(body)
        return message

    def _deliver(self, subject: str, body: str) -> None:
        message = self._message(subject, body)
        context = ssl.create_default_context()
        try:
            if self.config.security == "ssl":
                connection = self._smtp_ssl_factory(
                    self.config.host,
                    self.config.port,
                    timeout=self.config.timeout,
                    context=context,
                )
                with connection as smtp:
                    smtp.ehlo()
                    smtp.login(self.config.username, self.config.password)
                    smtp.send_message(message)
            else:
                connection = self._smtp_factory(
                    self.config.host,
                    self.config.port,
                    timeout=self.config.timeout,
                )
                with connection as smtp:
                    smtp.ehlo()
                    smtp.starttls(context=context)
                    smtp.ehlo()
                    smtp.login(self.config.username, self.config.password)
                    smtp.send_message(message)
        except (OSError, TimeoutError, smtplib.SMTPException) as exc:
            raise MailDeliveryError(
                f"SMTP delivery failed: {type(exc).__name__}: {exc}"
            ) from exc

    def send_test(self) -> None:
        hostname = socket.gethostname()
        self._deliver(
            f"[{hostname}] UPC Reconnectd 邮件测试",
            (
                f"主机：{hostname}\n"
                f"时间：{datetime.now().astimezone().isoformat()}\n"
                "结果：SMTP 配置和测试邮件发送成功。\n"
            ),
        )

    def notify_recovery(
        self,
        outage_detected_at: datetime,
        recovered_at: datetime,
        *,
        login_performed: bool,
    ) -> None:
        hostname = socket.gethostname()
        duration_seconds = max(
            0,
            int((recovered_at - outage_detected_at).total_seconds()),
        )
        recovery_mode = (
            "UPC 门户自动认证后恢复"
            if login_performed
            else "网络自行恢复，未提交登录凭据"
        )
        self._deliver(
            f"[{hostname}] UPC 校园网已恢复",
            (
                f"设备：{hostname}\n"
                f"断网检测时间：{outage_detected_at.isoformat(timespec='seconds')}\n"
                f"重连确认时间：{recovered_at.isoformat(timespec='seconds')}\n"
                f"估算中断时长：约 {duration_seconds} 秒\n"
                f"恢复方式：{recovery_mode}\n"
                "验证结果：外网连通性探针已经恢复。\n"
                "说明：断网时间是轮询首次检测时间，误差不超过一个轮询周期。\n"
            ),
        )

    def notify_circuit_open(
        self,
        attempts: int,
        outage_detected_at: datetime,
        circuit_opened_at: datetime,
    ) -> None:
        hostname = socket.gethostname()
        self._deliver(
            f"[{hostname}] UPC Reconnectd 已停止认证",
            (
                f"设备：{hostname}\n"
                f"断网检测时间：{outage_detected_at.isoformat(timespec='seconds')}\n"
                f"熔断时间：{circuit_opened_at.isoformat(timespec='seconds')}\n"
                "重连确认时间：尚未恢复\n"
                f"事件：本次掉线已提交登录凭据 {attempts} 次，达到安全上限。\n"
                "动作：服务已停止继续提交凭据，避免账号锁定。\n"
                "注意：若外网仍未恢复，此邮件可能无法送达。\n"
            ),
        )
