#!/usr/bin/env bash
# AI generate (OpenAI Reading/Listening+TTS) default gunicorn timeout=30s da
# worker o‘lib nginx "Internal Server Error" qaytaradi.
# Serverda bir marta: bash deploy/apply_ai_timeouts.sh
set -euo pipefail

sudo tee /etc/systemd/system/gunicorn.service >/dev/null <<EOF
[Unit]
Description=gunicorn daemon
Requires=gunicorn.socket
After=network.target

[Service]
User=root
Group=www-data
WorkingDirectory=/home/ielts/ielts-sistem
ExecStart=/home/ielts/ielts-sistem/venv/bin/gunicorn --env DJANGO_SETTINGS_MODULE=config.settings_prod --access-logfile - --error-logfile /home/ielts/ielts-sistem/logs/gunicorn-error.log --capture-output --timeout 600 --graceful-timeout 60 --workers 3 --bind unix:/run/gunicorn.sock config.wsgi:application

[Install]
WantedBy=multi-user.target
EOF

sudo python3 - <<'PY'
from pathlib import Path
p = Path('/etc/nginx/sites-available/ielts')
text = p.read_text()
if 'proxy_read_timeout' in text:
    print('nginx already has proxy_read_timeout')
else:
    old = """    location / {
        include proxy_params;
        proxy_pass http://unix:/run/gunicorn.sock;
    }"""
    new = """    location / {
        include proxy_params;
        proxy_pass http://unix:/run/gunicorn.sock;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
        proxy_connect_timeout 60s;
    }"""
    if old not in text:
        raise SystemExit('nginx location block not found — qo‘lda tuzating')
    p.write_text(text.replace(old, new))
    print('nginx patched')
PY

mkdir -p /home/ielts/ielts-sistem/logs
sudo nginx -t
sudo systemctl daemon-reload
sudo systemctl restart gunicorn
sudo systemctl reload nginx
echo "OK: gunicorn timeout=600, nginx proxy_read_timeout=600"
systemctl is-active gunicorn
