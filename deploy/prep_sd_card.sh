#!/bin/bash
# Prepare a freshly flashed Raspberry Pi OS Bookworm 2024-11-19 card for a headless first boot:
# hostname heatingpi, user pi, SSH on, Wi-Fi, GB keyboard, Europe/London.
#
# Current Raspberry Pi Imager versions don't apply their customisation settings to this older
# image, so this does by hand what older Imager versions did: write a one-shot firstrun.sh to the
# boot partition and hook it into cmdline.txt. firstrun.sh deletes itself and the hook when done.
#
# Run on the dev machine with the card's boot partition mounted (Git Bash on Windows, where the
# partition shows up as a drive letter; or Linux/macOS with its mount point):
#     bash deploy/prep_sd_card.sh /d
# It asks for the Wi-Fi name and password and the new password for user pi. Nothing is stored
# anywhere except on the card; the pi password is written only as a SHA-512 hash.
set -euo pipefail
BOOT="${1:?Usage: bash deploy/prep_sd_card.sh <boot partition, e.g. /d>}"

[ -f "$BOOT/cmdline.txt" ] && [ -f "$BOOT/issue.txt" ] || { echo "No Pi boot partition found at $BOOT"; exit 1; }
echo "Boot partition: $BOOT  ($(head -1 "$BOOT/issue.txt"))"
command -v openssl >/dev/null || { echo "openssl is needed to hash the password"; exit 1; }

read -rp  "Wi-Fi network name: " SSID
read -rsp "Wi-Fi password: " WIFI_PW; echo
read -rsp "New password for user pi: " PI_PW; echo
read -rsp "Repeat password for pi: " PI_PW2; echo
[ "$PI_PW" = "$PI_PW2" ] || { echo "Passwords don't match - nothing written"; exit 1; }
[ -n "$SSID" ] && [ -n "$WIFI_PW" ] && [ -n "$PI_PW" ] || { echo "Empty value - nothing written"; exit 1; }

HASH=$(printf '%s' "$PI_PW" | openssl passwd -6 -stdin)
printf -v Q_HASH '%q' "$HASH"
printf -v Q_SSID '%q' "$SSID"
printf -v Q_WIFI '%q' "$WIFI_PW"

cat > "$BOOT/firstrun.sh" <<EOF
#!/bin/bash
# One-shot first boot setup; deletes itself and its cmdline.txt hook when done.
set +e
exec >/var/log/firstrun.log 2>&1
IC=/usr/lib/raspberrypi-sys-mods/imager_custom
\$IC set_hostname heatingpi
\$IC enable_ssh
/usr/lib/userconf-pi/userconf pi $Q_HASH
\$IC set_wlan $Q_SSID $Q_WIFI GB
\$IC set_keymap gb
\$IC set_timezone Europe/London
rm -f /boot/firmware/firstrun.sh
sed -i 's| systemd.run.*||g' /boot/firmware/cmdline.txt
exit 0
EOF

# cmdline.txt must stay a single line: strip any old hook / line endings, then append the hook
CMD=$(tr -d '\r\n' < "$BOOT/cmdline.txt" | sed 's| systemd.run.*||')
printf '%s systemd.run=/boot/firmware/firstrun.sh systemd.run_success_action=reboot systemd.unit=kernel-command-line.target\n' "$CMD" > "$BOOT/cmdline.txt"

echo
echo "Done. cmdline.txt is now:"
cat "$BOOT/cmdline.txt"
echo
echo "Eject the card safely, put it in the Pi and power on. It runs the setup, reboots once,"
echo "then joins Wi-Fi. Allow about 3 minutes, then: ssh pi@heatingpi.local"
