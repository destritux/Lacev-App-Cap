#!/usr/bin/env bash
# LACEV-App-Cap: One-click Linux USB-Serial permission setup (invoked via pkexec)
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
    echo "Este script deve ser executado com privilegios administrativos (pkexec/sudo)." >&2
    exit 1
fi

TARGET_USER="${1:-${PKEXEC_UID:-}}"
if [[ "${TARGET_USER}" =~ ^[0-9]+$ ]]; then
    TARGET_USER="$(id -nu "${TARGET_USER}" 2>/dev/null || true)"
fi

if [[ -z "${TARGET_USER}" ]] || ! [[ "${TARGET_USER}" =~ ^[A-Za-z0-9_.-]+$ ]] || ! id "${TARGET_USER}" >/dev/null 2>&1; then
    echo "Usuario invalido: ${TARGET_USER}" >&2
    exit 1
fi

# 1. Add user to standard serial groups (Debian/Ubuntu: dialout; Arch/Fedora: uucp/dialout)
for grp in dialout uucp plugdev; do
    if getent group "${grp}" >/dev/null 2>&1; then
        usermod -aG "${grp}" "${TARGET_USER}" || true
    fi
done

# 2. Install persistent udev rule granting active desktop users immediate USB-serial access
RULE_FILE="/etc/udev/rules.d/99-lacev-serial.rules"
cat > "${RULE_FILE}" <<'EOF'
# LACEV-App-Cap: automatic non-root access to USB-Serial bioelectrical sensors (CH340, CP210x, FTDI, ESP32, Arduino)
SUBSYSTEM=="tty", SUBSYSTEMS=="usb", GROUP="dialout", MODE="0660", TAG+="uaccess"
EOF
chmod 0644 "${RULE_FILE}"

# 3. Reload udev rules and re-trigger currently connected USB serial devices
if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules || true
    udevadm trigger --subsystem-match=tty || true
    udevadm settle --timeout=3 || true
fi

# 4. Ensure immediate read/write ACL for currently connected ports without requiring logout/reboot
if command -v setfacl >/dev/null 2>&1; then
    shopt -s nullglob
    for dev in /dev/ttyUSB* /dev/ttyACM*; do
        setfacl -m "u:${TARGET_USER}:rw" "${dev}" || true
    done
    shopt -u nullglob
fi

echo "Permissoes USB-Serial configuradas com sucesso para ${TARGET_USER}."
