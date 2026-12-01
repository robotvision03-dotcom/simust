#!/bin/bash
# Paste on the VPS as root. Fixes HTTPS hangs (HTTP redirect works, HTTPS stalls).
set -euo pipefail
cd /opt/simust
git pull --ff-only origin main
cp deploy/Caddyfile /etc/caddy/Caddyfile
cp deploy/simust.service /etc/systemd/system/simust.service
systemctl daemon-reload

# PMTU: allow ICMP + clamp MSS (common after network suspension)
ufw allow proto icmp 2>/dev/null || true
iptables -t mangle -C POSTROUTING -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null \
  || iptables -t mangle -A POSTROUTING -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu
iptables -t mangle -C POSTROUTING -p tcp --tcp-flags SYN,RST SYN -o eth0 -j TCPMSS --set-mss 1200 2>/dev/null \
  || iptables -t mangle -A POSTROUTING -p tcp --tcp-flags SYN,RST SYN -o eth0 -j TCPMSS --set-mss 1200

systemctl stop simust caddy || true
fuser -k 8000/tcp 80/tcp 443/tcp 2>/dev/null || true
pkill -9 -f '/opt/simust/app.py' 2>/dev/null || true
pkill -9 -f '/usr/bin/caddy' 2>/dev/null || true
systemctl start simust
sleep 2
systemctl start caddy
sleep 2

echo "==== LOCAL APP ===="
curl -sS -m 3 http://127.0.0.1:8000/lab-link; echo
echo "==== CADDY HTTP80 ===="
curl -sS -m 5 -H "Host: my.simust.com" -o /dev/null -w "%{http_code} %{time_total}\n" http://127.0.0.1/lab-link || true
echo "==== CADDY HTTPS LOOPBACK ===="
curl -sS -m 10 -k --resolve my.simust.com:443:127.0.0.1 -o /dev/null -w "%{http_code} size=%{size_download} t=%{time_total}\n" https://my.simust.com/lab-link || true
curl -sS -m 15 -k --resolve my.simust.com:443:127.0.0.1 -o /dev/null -w "operator %{http_code} size=%{size_download} t=%{time_total}\n" https://my.simust.com/operator || true
echo "==== LISTENERS ===="
ss -tlnp | grep -E ':80|:443|:8000' || true
echo "==== CADDY PROTOCOLS (expect h1 h2 only) ===="
journalctl -u caddy -n 15 --no-pager | tail -n 15
echo "==== MEM ===="
free -h
echo
echo "If HTTPS loopback is OK but phones still hang: sudo reboot"
echo "Banner says System restart required — reboot is overdue."
