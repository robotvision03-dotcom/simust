#!/bin/bash
# Fix my.simust.com when local :8000 works but public HTTPS hangs.
# Run on the VPS as root:
#   sudo bash /opt/simust/deploy/recover-public.sh
set -euo pipefail

APP_DIR="${SIMUST_APP_DIR:-/opt/simust}"

echo "==> Service status"
systemctl is-active simust caddy || true
ss -tlnp | grep -E ':80|:443|:8000' || true

echo "==> Local app (must be fast)"
curl -sS -m 5 http://127.0.0.1:8000/lab-link || echo "LOCAL_APP_FAIL"
echo

echo "==> Pull latest + install Caddyfile/unit"
cd "$APP_DIR"
git fetch origin
git checkout main
git pull --ff-only origin main
cp "$APP_DIR/deploy/simust.service" /etc/systemd/system/simust.service
cp "$APP_DIR/deploy/Caddyfile" /etc/caddy/Caddyfile
systemctl daemon-reload

echo "==> Hard restart simust"
systemctl stop simust || true
sleep 1
fuser -k 8000/tcp 2>/dev/null || true
pkill -9 -f '/opt/simust/.venv/bin/python /opt/simust/app.py' 2>/dev/null || true
systemctl start simust
sleep 2
curl -sS -m 5 http://127.0.0.1:8000/lab-link || echo "LOCAL_APP_FAIL_AFTER_RESTART"
echo

echo "==> Hard restart caddy"
systemctl stop caddy || true
sleep 1
fuser -k 80/tcp 443/tcp 2>/dev/null || true
pkill -9 -f '/usr/bin/caddy' 2>/dev/null || true
systemctl start caddy
sleep 3

echo "==> PMTU / MSS clamp (fixes HTTPS hang after TCP+TLS when HTTP redirect works)"
# Blocked ICMP breaks path-MTU; large TLS records then black-hole on some client networks.
if command -v ufw >/dev/null 2>&1; then
  ufw allow proto icmp 2>/dev/null || true
fi
# Idempotent clamp on SYN packets so TCP payload stays under common tunnel MTUs.
if command -v iptables >/dev/null 2>&1; then
  iptables -t mangle -C POSTROUTING -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null \
    || iptables -t mangle -A POSTROUTING -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu
  iptables -t mangle -C POSTROUTING -p tcp --tcp-flags SYN,RST SYN -o eth0 -j TCPMSS --set-mss 1200 2>/dev/null \
    || iptables -t mangle -A POSTROUTING -p tcp --tcp-flags SYN,RST SYN -o eth0 -j TCPMSS --set-mss 1200
fi

echo "==> Proxy via loopback (avoids public-IP hairpin false negatives)"
curl -sS -m 8 -H "Host: my.simust.com" http://127.0.0.1/lab-link || echo "HTTP80_PROXY_FAIL"
echo
curl -sS -m 10 -k --resolve my.simust.com:443:127.0.0.1 \
  -o /dev/null -w "https_loopback:%{http_code} t:%{time_total}\n" \
  https://my.simust.com/operator || echo "HTTPS443_PROXY_FAIL"

echo "==> Public hostname (may fail on-box due to hairpin; phone/PC is the real test)"
curl -sS -m 8 -o /dev/null -w "public:%{http_code} t:%{time_total}\n" \
  https://my.simust.com/operator || true

echo "==> TLS cert present?"
ls -la /var/lib/caddy/caddy/certificates/acme-v02.api.letsencrypt.org-directory/my.simust.com/ 2>/dev/null \
  || ls -la /var/lib/caddy/certificates/ 2>/dev/null \
  || echo "NO_CERT_DIR"

echo "==> Recent caddy/simust logs"
journalctl -u caddy -n 30 --no-pager || true
journalctl -u simust -n 20 --no-pager || true
free -h
echo "==> Done. From your PC: curl -sS -m 10 https://my.simust.com/lab-link"
echo "    Then restart lab app.py so remote operator heartbeat resumes."
