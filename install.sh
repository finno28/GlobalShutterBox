#!/bin/bash
# Run on the Pi (Raspberry Pi OS Lite, 64-bit):  sudo bash install.sh
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "Run with sudo"; exit 1; }
cd "$(dirname "$0")"
apt-get update
apt-get install -y python3-opencv v4l-utils python3-gpiozero python3-lgpio
id conveyor &>/dev/null || useradd --system --groups video,gpio --home /var/lib/conveyor-cam conveyor
usermod -aG video,gpio conveyor
install -d -o conveyor -g conveyor /var/lib/conveyor-cam /var/lib/conveyor-cam/images
install -D -m 0755 capture.py /opt/conveyor-cam/capture.py
install -D -m 0755 gallery.py /opt/conveyor-cam/gallery.py
[ -f /etc/default/conveyor-cam ] || install -m 0644 conveyor-cam.default /etc/default/conveyor-cam
install -m 0644 conveyor-cam.service conveyor-gallery.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable conveyor-cam conveyor-gallery
systemctl restart conveyor-cam conveyor-gallery
echo "Installed. Logs: journalctl -u conveyor-cam -f   Web page: http://$(hostname -I | cut -d' ' -f1):8080"
