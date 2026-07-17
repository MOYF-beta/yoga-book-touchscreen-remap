#!/usr/bin/env bash
#
# Print monitor connector names and EDID vendor/model IDs for dconf mapping.
# The "output" key in gsettings uses ['<vendor>', '<product>', '0x00000000'].
#
set -euo pipefail

gdbus call --session \
  --dest org.gnome.Mutter.DisplayConfig \
  --object-path /org/gnome/Mutter/DisplayConfig \
  --method org.gnome.Mutter.DisplayConfig.GetCurrentState 2>/dev/null \
| tr ',' '\n' \
| grep -oE "'eDP-[0-9]'" \
| sort -u \
| while read -r connector; do
    echo "$connector"
  done

echo
echo "Full monitor details (vendor, product, connector):"
gdbus call --session \
  --dest org.gnome.Mutter.DisplayConfig \
  --object-path /org/gnome/Mutter/DisplayConfig \
  --method org.gnome.Mutter.DisplayConfig.GetCurrentState 2>/dev/null \
| grep -oP "'(SDC|BOE|AUO|CSO|CMN|[0-9A-Fa-f]{4})'|'eDP-[0-9]'|'0x[0-9A-Fa-f]+'" \
| head -20

echo
echo "Alternatively use: xrandr --listmonitors  (X11) or"
echo "  gdbus call --session --dest org.gnome.Mutter.DisplayConfig \\"
echo "    --object-path /org/gnome/Mutter/DisplayConfig \\"
echo "    --method org.gnome.Mutter.DisplayConfig.GetCurrentState"
