#!/bin/bash
# Paste on the VPS as root. Restores my.simust.com when local :8000 or Caddy is wedged.
set -uo pipefail
cd /opt/simust
git pull --ff-only origin main || true
cp deploy/Caddyfile /etc/caddy/Caddyfile
cp deploy/simust.service /etc/systemd/system/simust.service
systemctl daemon-reload

# PMTU: allow ICMP + clamp MSS (common after network suspension)
ufw allow proto icmp 2>/dev/null || true
iptables -t mangle -C POSTROUTING -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null \
  || iptables -t mangle -A POSTROUTING -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu
iptables -t mangle -C POSTROUTING -p tcp --tcp-flags SYN,RST SYN -o eth0 -j TCPMSS --set-mss 1200 2>/dev/null \
  || iptables -t mangle -A POSTROUTING -p tcp --tcp-flags SYN,RST SYN -o eth0 -j TCPMSS --set-mss 1200

echo "==> Killing wedged simust/caddy"
systemctl stop simust caddy || true
sleep 1
fuser -k 8000/tcp 80/tcp 443/tcp 2>/dev/null || true
pkill -9 -f '/opt/simust/app.py' 2>/dev/null || true
pkill -9 -f '/usr/bin/caddy' 2>/dev/null || true
sleep 1

echo "==> Starting simust (wait for listen)"
systemctl start simust
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  if curl -sS -m 2 http://127.0.0.1:8000/lab-link >/tmp/simust-lab-link.json 2>/dev/null; then
    echo "simust ready after ${i}s"
    break
  fi
  sleep 1
done
systemctl start caddy
sleep 2

echo "==== SYSTEMCTL ===="
systemctl is-active simust caddy || true
systemctl --no-pager --full status simust | head -n 25 || true
echo "==== LOCAL APP ===="
curl -sS -m 5 http://127.0.0.1:8000/lab-link || echo LOCAL_APP_FAIL
echo
echo "==== CADDY HTTP80 ===="
curl -sS -m 5 -H "Host: my.simust.com" -o /dev/null -w "%{http_code} %{time_total}\n" http://127.0.0.1/lab-link || echo HTTP80_FAIL
echo "==== CADDY HTTPS LOOPBACK ===="
curl -sS -m 10 -k --resolve my.simust.com:443:127.0.0.1 -o /dev/null -w "%{http_code} size=%{size_download} t=%{time_total}\n" https://my.simust.com/lab-link || echo HTTPS_LOOPBACK_FAIL
curl -sS -m 20 -k --resolve my.simust.com:443:127.0.0.1 -o /dev/null -w "operator %{http_code} size=%{size_download} t=%{time_total}\n" https://my.simust.com/operator || echo OPERATOR_LOOPBACK_FAIL
echo "==== LISTENERS ===="
ss -tlnp | grep -E ':80|:443|:8000' || true
echo "==== SIMUST LOG ===="
journalctl -u simust -n 40 --no-pager || true
echo "==== CADDY LOG ===="
journalctl -u caddy -n 20 --no-pager || true
echo "==== MEM ===="
free -h
echo
echo "simust.com (marketing) is separate from my.simust.com (this VPS)."
echo "If LOCAL_APP_FAIL: app is wedged — paste simust log. Then: sudo reboot"
