#!/usr/bin/env python3
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import tempfile
from pathlib import Path

TARGET = Path("/etc/upc-reconnectd/account.json")
ALLOWED_SERVICES = {"default", "unicom", "cmcc", "ctcc", "local"}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="在本机终端安全创建 UPC Reconnectd 凭据",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="明确替换已经存在的凭据文件",
    )
    return parser


def _read_nonempty(prompt: str) -> str:
    value = input(prompt)
    if not value or value.strip() != value or "\n" in value or "\r" in value:
        raise ValueError("账号不能为空或包含首尾空白")
    return value


def _read_password() -> str:
    first = getpass.getpass("UPC 密码（不会显示）: ")
    second = getpass.getpass("再次输入密码: ")
    if not first:
        raise ValueError("密码不能为空")
    if first != second:
        raise ValueError("两次密码输入不一致")
    if "\n" in first or "\r" in first:
        raise ValueError("密码不能包含换行")
    return first


def _read_service() -> str:
    value = input("服务 [default/unicom/cmcc/ctcc/local]（默认 default）: ").strip()
    service = value or "default"
    if service not in ALLOWED_SERVICES:
        raise ValueError("服务名称不在允许列表中")
    return service


def _atomic_write(payload: dict[str, str], *, replace: bool) -> None:
    parent = TARGET.parent
    if not parent.is_dir():
        raise RuntimeError(f"凭据目录不存在: {parent}")
    if TARGET.exists() and not replace:
        raise FileExistsError(f"凭据已经存在: {TARGET}；如需明确替换，请添加 --replace")

    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=".account.json.",
        dir=parent,
        text=True,
    )
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(file_descriptor, 0o600)
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, TARGET)
        os.chmod(TARGET, 0o600)
        os.chown(TARGET, 0, 0)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if os.geteuid() != 0:
        print("error: 请使用 sudo 运行此配置器", file=sys.stderr)
        return 1

    try:
        username = _read_nonempty("UPC 账号: ")
        password = _read_password()
        service = _read_service()
        _atomic_write(
            {
                "username": username,
                "password": password,
                "service": service,
            },
            replace=args.replace,
        )
    except (EOFError, KeyboardInterrupt):
        print("\n已取消，未写入凭据", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"凭据已安全写入 {TARGET}，权限为 0600")
    print("服务尚未自动启用或启动")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
