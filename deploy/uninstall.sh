#!/usr/bin/env bash
set -Eeuo pipefail

readonly install_dir="/opt/upc-reconnectd"
readonly config_dir="/etc/upc-reconnectd"
readonly unit_path="/etc/systemd/system/upc-reconnectd.service"
readonly dropin_dir="/etc/systemd/system/upc-reconnectd.service.d"

remove_credentials=0
if [[ "${#}" -gt 1 ]]; then
    printf 'usage: %s [--remove-credentials]\n' "${0}" >&2
    exit 2
fi
if [[ "${#}" -eq 1 ]]; then
    if [[ "${1}" != "--remove-credentials" ]]; then
        printf 'usage: %s [--remove-credentials]\n' "${0}" >&2
        exit 2
    fi
    remove_credentials=1
fi

if [[ "${EUID}" -ne 0 ]]; then
    printf 'error: run this uninstaller with sudo\n' >&2
    exit 1
fi

systemctl disable --now upc-reconnectd.service >/dev/null 2>&1 || true
rm -f -- "${unit_path}"
rm -rf -- "${dropin_dir}"
rm -rf -- "${install_dir}"
systemctl daemon-reload

if [[ "${remove_credentials}" -eq 1 ]]; then
    rm -rf -- "${config_dir}"
    printf 'removed program, service, and credentials\n'
else
    printf 'removed program and service; preserved %s\n' "${config_dir}"
fi
