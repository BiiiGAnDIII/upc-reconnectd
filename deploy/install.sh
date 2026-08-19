#!/usr/bin/env bash
set -Eeuo pipefail

readonly install_dir="/opt/upc-reconnectd"
readonly config_dir="/etc/upc-reconnectd"
readonly unit_path="/etc/systemd/system/upc-reconnectd.service"

if [[ "${EUID}" -ne 0 ]]; then
    printf 'error: run this installer with sudo\n' >&2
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
        printf 'error: incomplete source tree; missing %s\n' "${required}" >&2
        exit 1
    fi
done

for target in "${install_dir}" "${config_dir}" "${unit_path}"; do
    if [[ -e "${target}" ]]; then
        printf 'error: refusing to overwrite existing path: %s\n' "${target}" >&2
        exit 1
    fi
done

python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 10))'
PYTHONPATH="${source_root}/src" \
    python3 -m unittest discover -s "${source_root}/tests" -q
systemd-analyze verify "${source_root}/deploy/upc-reconnectd.service"

stage_dir="$(mktemp -d /opt/.upc-reconnectd.install.XXXXXX)"
readonly stage_dir

cleanup_stage() {
    if [[ "${stage_dir}" == /opt/.upc-reconnectd.install.* ]] && \
       [[ -d "${stage_dir}" ]]; then
        rm -rf -- "${stage_dir}"
    fi
}
trap cleanup_stage EXIT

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

mv -- "${stage_dir}" "${install_dir}"
install -d -o root -g root -m 0700 "${config_dir}"
install -o root -g root -m 0600 \
    "${install_dir}/deploy/account.json.example" \
    "${config_dir}/account.json.example"
install -o root -g root -m 0644 \
    "${install_dir}/deploy/upc-reconnectd.service" \
    "${unit_path}"

systemctl daemon-reload

if systemctl is-enabled --quiet upc-reconnectd.service 2>/dev/null; then
    printf 'error: newly installed service was unexpectedly enabled\n' >&2
    exit 1
fi
if systemctl is-active --quiet upc-reconnectd.service; then
    printf 'error: newly installed service was unexpectedly started\n' >&2
    exit 1
fi

printf 'installed: %s\n' "${install_dir}"
printf 'credentials directory: %s (no real credential created)\n' "${config_dir}"
printf 'service: installed, disabled, inactive\n'
printf 'next: sudo python3 %s/deploy/configure_credentials.py\n' "${install_dir}"
