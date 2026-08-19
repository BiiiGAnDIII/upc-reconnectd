#!/usr/bin/env bash
set -Eeuo pipefail

readonly install_dir="/opt/upc-reconnectd"
readonly config_dir="/etc/upc-reconnectd"
readonly unit_path="/etc/systemd/system/upc-reconnectd.service"

if [[ "${EUID}" -ne 0 ]]; then
    printf 'error: run this updater with sudo\n' >&2
    exit 1
fi

source_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
readonly source_root

for required in \
    "${source_root}/src/upc_reconnectd/core.py" \
    "${source_root}/tests/test_core.py" \
    "${source_root}/deploy/upc-reconnectd.service" \
    "${source_root}/deploy/configure_credentials.py" \
    "${source_root}/deploy/configure_mail.py"
do
    if [[ ! -f "${required}" ]]; then
        printf 'error: incomplete update source; missing %s\n' "${required}" >&2
        exit 1
    fi
done

for target in "${install_dir}" "${config_dir}" "${unit_path}"; do
    if [[ ! -e "${target}" ]]; then
        printf 'error: existing installation is incomplete: %s\n' "${target}" >&2
        exit 1
    fi
done

if systemctl is-active --quiet upc-reconnectd.service; then
    printf 'error: stop upc-reconnectd.service before updating\n' >&2
    exit 1
fi

python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 10))'
PYTHONPATH="${source_root}/src" \
    python3 -m unittest discover -s "${source_root}/tests" -q
systemd-analyze verify "${source_root}/deploy/upc-reconnectd.service"

stage_dir="$(mktemp -d /opt/.upc-reconnectd.update.XXXXXX)"
backup_dir="/opt/.upc-reconnectd.rollback.$$"
unit_backup="$(mktemp /etc/systemd/system/.upc-reconnectd.service.rollback.XXXXXX)"
readonly stage_dir backup_dir unit_backup
update_complete=0

rollback_or_cleanup() {
    if [[ "${update_complete}" -eq 0 ]] && [[ -d "${backup_dir}" ]]; then
        if [[ -d "${install_dir}" ]]; then
            rm -rf -- "${install_dir}"
        fi
        mv -- "${backup_dir}" "${install_dir}"
        if [[ -f "${unit_backup}" ]]; then
            install -o root -g root -m 0644 "${unit_backup}" "${unit_path}"
        fi
        systemctl daemon-reload || true
    fi

    if [[ "${stage_dir}" == /opt/.upc-reconnectd.update.* ]] && \
       [[ -d "${stage_dir}" ]]; then
        rm -rf -- "${stage_dir}"
    fi
    if [[ "${backup_dir}" == /opt/.upc-reconnectd.rollback.* ]] && \
       [[ -d "${backup_dir}" ]]; then
        rm -rf -- "${backup_dir}"
    fi
    if [[ "${unit_backup}" == \
          /etc/systemd/system/.upc-reconnectd.service.rollback.* ]] && \
       [[ -f "${unit_backup}" ]]; then
        rm -f -- "${unit_backup}"
    fi
}
trap rollback_or_cleanup EXIT

cp -a -- \
    "${source_root}/src" \
    "${source_root}/tests" \
    "${source_root}/deploy" \
    "${source_root}/pyproject.toml" \
    "${source_root}/README.md" \
    "${source_root}/LICENSE" \
    "${stage_dir}/"

find "${stage_dir}" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete
find "${stage_dir}" -depth -type d -name '__pycache__' -empty -delete
find "${stage_dir}" -type d -exec chmod 0755 {} +
find "${stage_dir}" -type f -exec chmod 0644 {} +
chmod 0755 \
    "${stage_dir}/deploy/install.sh" \
    "${stage_dir}/deploy/update.sh" \
    "${stage_dir}/deploy/uninstall.sh" \
    "${stage_dir}/deploy/configure_credentials.py" \
    "${stage_dir}/deploy/configure_mail.py"
chown -R root:root "${stage_dir}"

cp -a -- "${unit_path}" "${unit_backup}"
mv -- "${install_dir}" "${backup_dir}"
mv -- "${stage_dir}" "${install_dir}"
install -o root -g root -m 0644 \
    "${install_dir}/deploy/upc-reconnectd.service" \
    "${unit_path}"
systemctl daemon-reload

PYTHONPATH="${install_dir}/src" \
    python3 -m unittest discover -s "${install_dir}/tests" -q
systemd-analyze verify "${unit_path}"

update_complete=1
printf 'updated: %s\n' "${install_dir}"
printf 'credentials were not read or modified\n'
printf 'service remains inactive; enabled state was not changed\n'
