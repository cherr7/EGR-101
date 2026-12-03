#!/bin/sh
# Usage: sudo install.sh [--nfc] LIVE_UI_PACKAGE API_ORIGIN DESKTOP_USER LAN_DNS_IPV4 [STATION_ID]
# Add --check first for a read-only preflight, including on the development Mac.
# --nfc also enables the optional PN532 reader in the shared input bridge.
set -eu
check_only=false
with_nfc=false
while [ "$#" -gt 0 ]; do
    case "$1" in
        --check) check_only=true; shift ;;
        --nfc) with_nfc=true; shift ;;
        *) break ;;
    esac
done
if [ "$#" -lt 4 ] || [ "$#" -gt 5 ]; then
    echo "Usage: $0 [--check] [--nfc] LIVE_UI_PACKAGE API_ORIGIN DESKTOP_USER LAN_DNS_IPV4 [STATION_ID]" >&2
    exit 2
fi
ui_source=$1
api_origin=$2
kiosk_user=$3
dns_resolver=$4
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
station_id=$(python3 "$source_dir/validate-package.py" "$ui_source" "$api_origin" "$dns_resolver" "${5:-}")
for name in input-bridge.py nfc_tags.py fabric-scanner-input.service startup.html station-agent.py updater.py \
    station_setup.py fabric-scanner-agent.service render-nginx.py nginx.conf.template; do
    [ -f "$source_dir/$name" ] || { echo "Missing station file: $source_dir/$name" >&2; exit 1; }
done
if [ "$with_nfc" = true ]; then
    for name in nfc-requirements.txt; do
        [ -f "$source_dir/$name" ] || { echo "Missing NFC bridge file: $source_dir/$name" >&2; exit 1; }
    done
fi
if [ -n "${API_FALLBACK:-}" ]; then
    python3 "$source_dir/render-nginx.py" --check-fallback "${API_FALLBACK}" || exit 2
fi
python3 - "$source_dir/input-bridge.py" "$source_dir/nfc_tags.py" "$source_dir/watchdog.py" "$source_dir/station-agent.py" \
    "$source_dir/updater.py" "$source_dir/station_setup.py" "$source_dir/render-nginx.py" <<'PY'
import ast
from pathlib import Path
import sys
for name in sys.argv[1:]:
    ast.parse(Path(name).read_text())
PY
rotation="${DISPLAY_ROTATION:-270}"
[ "$rotation" = none ] || python3 "$source_dir/station_setup.py" autostart "$rotation" >/dev/null || exit 2
if [ "$check_only" = true ]; then
    echo "Live React station package validated for $station_id. No system changes made."
    exit 0
fi
if [ "$(id -u)" -ne 0 ]; then echo "Installation requires root; use --check for read-only preflight." >&2; exit 2; fi
for executable in nginx chromium python3 systemctl getent runuser; do
    command -v "$executable" >/dev/null || { echo "Install prerequisite: $executable" >&2; exit 1; }
done
python3 -c "import evdev, venv" || { echo "Install python3-evdev and python3-venv before provisioning." >&2; exit 1; }
kiosk_home=$(getent passwd "$kiosk_user" | cut -d: -f6)
if [ -z "$kiosk_home" ] || [ ! -d "$kiosk_home" ]; then
    echo "Unknown desktop user: $kiosk_user" >&2
    exit 1
fi
if [ -e /etc/nginx/sites-enabled/conditioning-tracker ]; then
    echo "The older kiosk occupies port 8080. Stop it and disable its nginx site before installing this alternative." >&2
    exit 1
fi
kiosk_group=$(id -gn "$kiosk_user")
kiosk_uid=$(id -u "$kiosk_user")
user_bus="/run/user/$kiosk_uid/bus"
user_systemctl() {
    runuser -u "$kiosk_user" -- env XDG_RUNTIME_DIR="/run/user/$kiosk_uid" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=$user_bus" systemctl --user "$@"
}
# Stop the previous NFC keyboard bridge before installing the shared direct reader.
# Leaving it alive would deliver both virtual keystrokes and direct NFC scans.
if [ -S "$user_bus" ]; then
    for unit in fabric-scanner.target fabric-scanner-nfc.service fabric-scanner-input.service; do
        if [ "$(user_systemctl show "$unit" -p LoadState --value)" != not-found ]; then
            user_systemctl stop "$unit"
        fi
    done
fi
rm -f "$kiosk_home/.config/systemd/user/fabric-scanner.target.wants/fabric-scanner-nfc.service" \
    "$kiosk_home/.config/systemd/user/fabric-scanner-nfc.service"
rm -f /opt/fabric-scanner/bin/nfc-bridge.py
# A dormant legacy environment is harmless; remove it only after stopping its service.
rm -rf /opt/fabric-scanner/nfc-env
# Wi-Fi power saving makes a station drop off the network for seconds at a time; turn it off.
if [ -d /etc/NetworkManager/conf.d ]; then
    printf '[connection]\nwifi.powersave = 2\n' > /etc/NetworkManager/conf.d/fabric-wifi-powersave.conf
    systemctl reload NetworkManager 2>/dev/null || true
fi
command -v iw >/dev/null && iw dev wlan0 set power_save off 2>/dev/null || true
# Keep the system log across reboots, so an unexpected restart (power, crash) can be traced.
if [ ! -d /var/log/journal ]; then
    install -d -m 2755 /var/log/journal
    getent group systemd-journal >/dev/null && chgrp systemd-journal /var/log/journal
    systemctl restart systemd-journald || true
fi
# Each release lives in releases/<version>; ui and bin link through releases/current. The kiosk user
# owns releases/, so the station agent can update itself from the Mac without sudo (updater.py).
release=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["release"])' "$ui_source/station-package.json")
case "$release" in ""|*/*|.*) echo "The station package has no usable release name." >&2; exit 1 ;; esac
releases=/opt/fabric-scanner/releases
install -d -o "$kiosk_user" -g "$kiosk_group" "$releases"
rm -rf "${releases:?}/$release"
install -d "$releases/$release/ui" "$releases/$release/bin"
cp -R "$ui_source/." "$releases/$release/ui/"
rm -f "$releases/$release/ui/station-config.js"
install -m 0755 "$source_dir/browser.sh" "$source_dir/watchdog.py" "$source_dir/input-bridge.py" "$source_dir/nfc_tags.py" \
    "$source_dir/station-agent.py" "$source_dir/updater.py" "$source_dir/station_setup.py" "$releases/$release/bin/"
install -m 0644 "$source_dir/startup.html" "$releases/$release/bin/startup.html"
chown -R "$kiosk_user:$kiosk_group" "$releases/$release"
chmod -R a+rX "$releases/$release"
# A known-good updater outside the release folders. Each kiosk unit runs it (--recover) before starting, so a
# release left with empty files by a power cut is switched back without SSH. The updater refreshes it after
# each confirmed update, so the kiosk user owns it.
install -d -o "$kiosk_user" -g "$kiosk_group" "$releases/.guard"
install -m 0755 -o "$kiosk_user" -g "$kiosk_group" "$source_dir/updater.py" "$releases/.guard/updater.py"
sync
ln -sfn "$release" "$releases/.current.new"
mv -Tf "$releases/.current.new" "$releases/current"
chown -h "$kiosk_user:$kiosk_group" "$releases/current"
rm -f "$releases/update.json"
sync
for name in ui bin; do
    if [ -d "/opt/fabric-scanner/$name" ] && [ ! -L "/opt/fabric-scanner/$name" ]; then rm -rf "/opt/fabric-scanner/$name"; fi
    ln -sfn "releases/current/$name" "/opt/fabric-scanner/$name"
done
python3 - "$station_id" "$api_origin" <<'PY'
from pathlib import Path
import json
import sys
station, api_origin = sys.argv[1], sys.argv[2]
rooms = {"shared-door": ("shared", "Shared conditioning room"),
         "ppe-door": ("ppe", "PPE conditioning room"),
         "footwear-door": ("footwear", "Footwear conditioning room")}
room_id, room_name = rooms.get(station, (station, "Conditioning station " + station))
Path("/opt/fabric-scanner/station-config.js").write_text(
    "window.fabricStationConfig = " + json.dumps({"stationId": station, "stationName": room_name + " door",
                                               "roomId": room_id, "roomName": room_name, "fixed": False, "inputBridge": True, "apiOrigin": api_origin,
                                               "targetWidth": 1280, "targetHeight": 720}) + ";\n")
Path("/opt/fabric-scanner/station.env").write_text(
    "KIOSK_URL=http://127.0.0.1:8080/station.html?station=" + station + "#kiosk\n"
    "STATION_ID=" + station + "\n")
PY
chmod 0644 /opt/fabric-scanner/station-config.js
# API_FALLBACK=http://IP:PORT (optional): the Mac's local-network address, used only while the
# main address (API_ORIGIN, normally its Tailscale name) cannot be reached.
python3 "$source_dir/render-nginx.py" "$source_dir/nginx.conf.template" "$api_origin" "$dns_resolver" "${API_FALLBACK:-}" \
    > /etc/nginx/sites-available/fabric-scanner.new
mv /etc/nginx/sites-available/fabric-scanner.new /etc/nginx/sites-available/fabric-scanner
ln -sf /etc/nginx/sites-available/fabric-scanner /etc/nginx/sites-enabled/fabric-scanner
# The station serves only its own page, on 127.0.0.1:8080. Debian's welcome page would answer on port 80.
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl enable nginx
systemctl restart nginx
install -d -o "$kiosk_user" -g "$kiosk_group" \
    "$kiosk_home/.config/systemd/user" "$kiosk_home/.config/labwc"
for name in fabric-scanner.target fabric-scanner-browser.service fabric-scanner-watchdog.service fabric-scanner-input.service \
    fabric-scanner-agent.service; do
    install -m 0644 -o "$kiosk_user" -g "$kiosk_group" "$source_dir/$name" "$kiosk_home/.config/systemd/user/$name"
done
# apt's python3-evdev is available in this environment without building a wheel.
[ -x /opt/fabric-scanner/input-env/bin/python ] || python3 -m venv --system-site-packages /opt/fabric-scanner/input-env
/opt/fabric-scanner/input-env/bin/python -c "import evdev"
if getent group input >/dev/null; then usermod -aG input "$kiosk_user"; fi
printf 'ENABLE_NFC=%s\n' "$with_nfc" > /opt/fabric-scanner/input.env
# Keep operator-specific stable device path/name overrides on updates.
if [ ! -e /opt/fabric-scanner/scanner.env ]; then
    cat > /opt/fabric-scanner/scanner.env <<'SCANNER'
# Optional exact device selection. Use a stable /dev/input/by-id/...-event-kbd path.
# SCANNER_DEVICE=/dev/input/by-id/usb-EXAMPLE-event-kbd
# SCANNER_MATCH=eyoyo
SCANNER
    chmod 0644 /opt/fabric-scanner/scanner.env
fi
chmod 0644 /opt/fabric-scanner/input.env
if [ "$with_nfc" = true ]; then
    /opt/fabric-scanner/input-env/bin/pip install --quiet -r "$source_dir/nfc-requirements.txt"
    /opt/fabric-scanner/input-env/bin/python -c "import adafruit_pn532"
    for group in spi gpio; do
        if getent group "$group" >/dev/null; then usermod -aG "$group" "$kiosk_user"; fi
    done
fi
# The kiosk user's startup list holds only the screen rotation and the kiosk, written whole each install.
# The Pi's own list (/etc/xdg/labwc/autostart) still starts the desktop and taskbar, so Exit kiosk mode
# lands on a working desktop. Copying that list here would start each of them twice.
# The Touch Display 2 panel is 720 x 1280 portrait; the kiosk is laid out for 1280 x 720. Default 270
# (the lab panels are mounted so 90 is upside down). DISPLAY_ROTATION=90 to flip; none to leave it.
autostart="$kiosk_home/.config/labwc/autostart"
python3 "$source_dir/station_setup.py" autostart "$rotation" > "$autostart.new"
mv "$autostart.new" "$autostart"
chown "$kiosk_user:$kiosk_group" "$autostart"
chmod 0755 "$autostart"
# Nothing else listens on the network: no remote screen or shell through a Raspberry Pi account
# (reach a station over Tailscale instead), and no rpcbind (NFS), which the station doesn't use.
systemctl --global mask rpi-connect.service rpi-connect-wayvnc.service rpi-connect-signin.path >/dev/null 2>&1 || true
if [ -S "$user_bus" ]; then user_systemctl stop rpi-connect.service rpi-connect-wayvnc.service rpi-connect-signin.path 2>/dev/null || true; fi
systemctl disable --now rpcbind.service rpcbind.socket >/dev/null 2>&1 || true
# raspi-config reads the account to autologin from SUDO_USER, so point it at the kiosk user
# rather than whoever ran sudo. For do_blanking and do_spi, nonint 1 means off and 0 means on.
if command -v raspi-config >/dev/null; then
    env SUDO_USER="$kiosk_user" raspi-config nonint do_boot_behaviour B4
    raspi-config nonint do_blanking 1
    if [ "$with_nfc" = true ]; then raspi-config nonint do_spi 0; fi
    echo "Installed. Desktop Autologin is set for $kiosk_user and screen blanking is off."
else
    echo "Installed. raspi-config was not found: enable Desktop Autologin for $kiosk_user, disable screen blanking"
    if [ "$with_nfc" = true ]; then echo "and enable SPI for the NFC hat,"; fi
    echo "then reboot."
fi
echo "The dedicated live page is http://127.0.0.1:8080/station.html?station=$station_id#kiosk."

# Reload the kiosk user's manager, not root's. New group membership needs a reboot.
if [ -S "$user_bus" ]; then
    user_systemctl daemon-reload
    if user_systemctl show-environment | grep -q '^WAYLAND_DISPLAY='; then
        user_systemctl restart fabric-scanner.target
        echo "The running graphical station was restarted with the updated units."
    fi
fi
echo "Reboot to apply input-group membership, autologin, and any SPI changes."
