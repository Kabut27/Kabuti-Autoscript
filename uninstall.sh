#!/bin/bash
set -e

if [[ $EUID -ne 0 ]]; then
    echo "Error: Run this uninstaller as root (sudo bash uninstall.sh)."
    exit 1
fi

# Delegate to installed menu --uninstall if available
if [[ -x /usr/local/bin/menu ]]; then
    exec /usr/local/bin/menu --uninstall
fi

echo "====================================================="
echo "  Kabuti Autoscript Standalone Full Uninstaller"
echo "====================================================="
echo "This will remove Kabuti services, binaries, configs,"
echo "cron reboot jobs, Fail2Ban/BBR configs, and optionally"
echo "installed packages (haproxy, nginx, fail2ban, vnstat,"
echo "at, jq, certbot)."
echo

read -r -p "Type 'yes' to continue (or anything else to cancel): " confirm </dev/tty || confirm=""
if [[ "$confirm" != "yes" ]]; then
    echo "Cancelled."
    exit 0
fi

for svc in kabuti-autoscript-limiter kabuti-autoscript-bandwidth kabuti-autoscript-bot kabuti-autoscript-panel kabutiproxy dropbear badvpn udp-custom udpgw dnstt zivpn; do
    systemctl stop "$svc" &>/dev/null || true
    systemctl disable "$svc" &>/dev/null || true
    rm -f "/etc/systemd/system/${svc}.service"
done

rm -f /run/kabuti-dropbear-sessions.map

rm -f /usr/local/bin/kabuti-autoscript-limiter.sh \
      /usr/local/bin/kabuti-autoscript-bandwidth.sh \
      /usr/local/bin/kabuti-autoscript-trial-cleanup.sh \
      /usr/local/bin/kabuti-autoscript-login-info.sh \
      /usr/local/bin/kabuti-autoscript-panel.py \
      /usr/local/bin/kabuti-autoscript-panel.py.bak \
      /usr/local/bin/kabuti-autoscript-bot.py \
      /usr/local/bin/kabuti-autoscript-bot.py.bak \
      /usr/local/bin/kabutiproxy \
      /usr/local/bin/kabutiproxy.bak \
      /usr/local/bin/dnstt-server \
      /usr/local/bin/udpgw \
      /usr/local/bin/zivpn \
      /usr/local/bin/menu \
      /usr/local/bin/menu.bak \
      /etc/ssh/sshd_config.d/kabuti-autoscript.conf \
      /etc/ssh/sshd_config.d/90-kabuti-tuning.conf \
      /etc/fail2ban/jail.d/kabuti-autoscript.local \
      /etc/sysctl.d/99-kabuti-bbr.conf \
      /etc/security/limits.d/99-kabuti-autoscript.conf \
      /etc/bannerssh

rm -rf /etc/kabuti-autoscript /etc/zivpn /root/badvpn-build /root/udp /usr/local/bin/kabuti-autoscript-bandwidth

if command -v crontab &>/dev/null; then
    (crontab -l 2>/dev/null | grep -v "systemctl reboot" | crontab -) 2>/dev/null || true
fi

sysctl --system >/dev/null 2>&1 || true
systemctl daemon-reload

read -r -p "Also purge optional packages (haproxy, nginx, dropbear, fail2ban, vnstat, at, jq, certbot)? (y/n) [n]: " purge_ans </dev/tty || purge_ans="n"
if [[ "$purge_ans" == "y" || "$purge_ans" == "Y" ]]; then
    if command -v apt-get &>/dev/null; then
        apt-get purge -y haproxy nginx nginx-common dropbear dropbear-bin fail2ban vnstat at jq certbot python3-certbot-nginx || true
        apt-get autoremove -y || true
    elif command -v dnf &>/dev/null; then
        dnf remove -y haproxy nginx dropbear fail2ban vnstat at jq certbot python3-certbot-nginx || true
    elif command -v yum &>/dev/null; then
        yum remove -y haproxy nginx dropbear fail2ban vnstat at jq certbot python3-certbot-nginx || true
    fi
fi

if [[ -f /etc/ssh/sshd_config ]]; then
    sed -i.bak -E 's|^[[:space:]]*Banner[[:space:]]+/etc/bannerssh[[:space:]]*$|# Banner /etc/bannerssh|' /etc/ssh/sshd_config 2>/dev/null || true
fi

if sshd -t 2>/dev/null; then
    systemctl reload sshd 2>/dev/null || systemctl reload ssh 2>/dev/null || true
fi

echo "Done. Kabuti Autoscript has been removed."
