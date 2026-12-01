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

# macOS no longer creates "raw" queues (lpadmin -m raw is refused). A queue with this minimal PPD works:
# the app submits with `lp -o raw`, which skips every filter, so the bytes reach the printer untouched.
ppd=$(mktemp -t ql-labels).ppd
cat > "$ppd" <<PPD
*PPD-Adobe: "4.3"
*FormatVersion: "4.3"
*FileVersion: "1.0"
*LanguageVersion: English
*LanguageEncoding: ISOLatin1
*PCFileName: "QLRAW.PPD"
*Manufacturer: "Brother"
*Product: "(${model})"
*ModelName: "Brother ${model} labels (app only)"
*ShortNickName: "${model} labels (app only)"
*NickName: "Brother ${model} labels (app only)"
*PSVersion: "(3010.000) 0"
*LanguageLevel: "3"
*ColorDevice: False
*DefaultColorSpace: Gray
*FileSystem: False
*Throughput: "1"
*cupsVersion: 2.2
*cupsFilter2: "application/vnd.cups-raw application/octet-stream 0 -"
*OpenUI *PageSize: PickOne
*DefaultPageSize: DK1209
*PageSize DK1209: ""
*CloseUI: *PageSize
*DefaultImageableArea: DK1209
*ImageableArea DK1209: "0 0 176 82"
*DefaultPaperDimension: DK1209
*PaperDimension DK1209: "176 82"
PPD
lpadmin -p "$name" -E -v "$uri" -P "$ppd" -D "Brother ${model} (labels, app only)" \
  -o printer-error-policy=retry-job 2>&1 | grep -v "Printer drivers are deprecated" || true
rm -f "$ppd"
echo "Created $name -> $uri"
lpstat -v "$name"
