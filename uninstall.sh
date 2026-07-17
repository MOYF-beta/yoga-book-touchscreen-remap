#!/usr/bin/env bash
#
# Uninstall the touchscreen-remap daemon.
#
set -euo pipefail

echo "==> Stopping service"
sudo systemctl disable --now touchscreen-remap.service 2>/dev/null || true

echo "==> Removing files"
sudo rm -f /usr/local/bin/touchscreen-remap
sudo rm -f /etc/touchscreen-remap.conf
sudo rm -f /etc/systemd/system/touchscreen-remap.service
sudo rm -f /etc/udev/rules.d/70-touchscreen-remap.rules
sudo rm -f /etc/modules-load.d/uinput.conf

sudo systemctl daemon-reload
sudo udevadm control --reload-rules
sudo udevadm trigger --action=change --subsystem-match=input

echo
echo "Removed. Log out and back in for changes to take effect."
echo "Your dconf touchscreen mappings are left intact; remove manually if desired:"
echo "  dconf reset -f /org/gnome/desktop/peripherals/touchscreens/17ef:6162/"
echo "  dconf reset -f /org/gnome/desktop/peripherals/touchscreens/17ef:6163/"
