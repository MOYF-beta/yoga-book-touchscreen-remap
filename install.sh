#!/usr/bin/env bash
#
# Install the touchscreen-remap uinput daemon.
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_SRC="${SCRIPT_DIR}/systemd/touchscreen-remap.service"
RULE_SRC="${SCRIPT_DIR}/udev/70-touchscreen-remap.rules"
MODULE_SRC="${SCRIPT_DIR}/modules-load/uinput.conf"
CONF_SRC="${SCRIPT_DIR}/touchscreen-remap.conf.example"
DEST_SCRIPT="/usr/local/bin/touchscreen-remap"
DEST_CONF="/etc/touchscreen-remap.conf"

echo "==> Building touchscreen-remap"
make -C "${SCRIPT_DIR}"

echo "==> Installing binary to ${DEST_SCRIPT}"
sudo install -D -m755 "${SCRIPT_DIR}/touchscreen-remap" "${DEST_SCRIPT}"

echo "==> Installing config file to ${DEST_CONF}"
sudo install -D -m644 "${CONF_SRC}" "${DEST_CONF}"

echo "==> Installing systemd unit"
sudo install -D -m644 "${SERVICE_SRC}" /etc/systemd/system/touchscreen-remap.service

echo "==> Installing udev rule"
sudo install -D -m644 "${RULE_SRC}" /etc/udev/rules.d/70-touchscreen-remap.rules

echo "==> Ensuring uinput module loads on boot"
sudo install -D -m644 "${MODULE_SRC}" /etc/modules-load.d/uinput.conf

echo "==> Reloading udev rules"
sudo udevadm control --reload-rules
sudo udevadm trigger --action=change --subsystem-match=input

echo "==> Enabling and starting touchscreen-remap.service"
sudo systemctl daemon-reload
sudo systemctl enable --now touchscreen-remap.service

echo
echo "=== Next steps ==="
echo
echo "1) Write dconf mappings for the VIRTUAL devices (vendor=17ef):"
echo
echo "   dconf write /org/gnome/desktop/peripherals/touchscreens/17ef:6162/output \\"
echo "     \"['SDC', '0x4167', '0x00000000']\"   # Top    -> eDP-1"
echo "   dconf write /org/gnome/desktop/peripherals/touchscreens/17ef:6163/output \\"
echo "     \"['SDC', '0x4182', '0x00000000']\"   # Bottom -> eDP-2"
echo
echo "   Adjust vendor:product and monitor IDs to match your hardware."
echo "   (Run: \$ ./scripts/show-monitors.sh)"
echo
echo "2) Log out and back in (or reboot) for gnome-shell to pick up the"
echo "   virtual devices cleanly."
echo
echo "3) Verify with:  journalctl -u touchscreen-remap -f"
echo "                  ./src/touch-diagnostic.py --monitor 0"
echo
