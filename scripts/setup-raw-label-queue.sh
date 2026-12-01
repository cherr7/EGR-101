#!/bin/bash
# Create the app-only raw USB queue for the Brother QL label printer (run once on the host Mac, printer
# plugged in by USB, Editor Lite off). The app sends each stack's labels there in Brother's own raster
# format: the QL prints while the data arrives over USB, cut once after the stack's last label.
# Staff never see this queue; the Print dialog keeps showing the normal printer.
set -euo pipefail

uri=$(lpinfo -v 2>/dev/null | awk '$1 == "direct" && $2 ~ /^usb:\/\/Brother\/QL-/ {print $2; exit}')
if [ -z "$uri" ]; then
  echo "No Brother QL found on USB. Plug it in, turn it on, and turn Editor Lite off (green light off)." >&2
  exit 1
fi

# Name it after the printer's USB queue (Brother_QL_810W -> Brother_QL_810W_Raw).
model=$(echo "$uri" | sed -E 's#usb://Brother/(QL-[^?]*).*#\1#')
usb_queue=$(lpstat -v 2>/dev/null | awk -v m="${model}" '
  /^device for / && ($4 ~ /^(ippusb|usb):/) && index($4, m) {sub(":", "", $3); print $3; exit}')
name="${usb_queue:-Brother_${model//-/_}}_Raw"

lpadmin -p "$name" -E -v "$uri" -m raw -D "Brother ${model} (labels, app only)" \
  -o printer-error-policy=retry-job
echo "Created $name -> $uri"
lpstat -v "$name"
