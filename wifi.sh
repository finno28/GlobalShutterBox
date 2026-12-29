#!/bin/bash
# Add a WiFi network. Higher priority wins when several are in range.
#   sudo bash wifi.sh "SiteWifi"     "password" 20
#   sudo bash wifi.sh "Finns iPhone" "password" 10
set -euo pipefail
SSID=${1:?usage: wifi.sh SSID PASSWORD [PRIORITY]}; PASS=${2:?}; PRIO=${3:-10}
nmcli connection delete "$SSID" 2>/dev/null || true
nmcli connection add type wifi con-name "$SSID" ssid "$SSID" \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PASS" \
  connection.autoconnect yes connection.autoconnect-priority "$PRIO" \
  connection.autoconnect-retries 0
nmcli -f NAME,AUTOCONNECT-PRIORITY connection show
