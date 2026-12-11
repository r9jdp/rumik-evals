#!/usr/bin/env bash
# EC2 user data: base packages for the live harness VM (Ubuntu 24.04). Runs once as root at first boot.
set -euxo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y git curl rsync unzip jq build-essential python3-venv \
  xvfb x11vnc fluxbox novnc websockify \
  fonts-noto-core fonts-noto-ui-core fonts-noto-color-emoji fonts-indic
# uv and Claude Code for the ubuntu user
sudo -u ubuntu bash -lc 'curl -LsSf https://astral.sh/uv/install.sh | sh'
sudo -u ubuntu bash -lc 'curl -fsSL https://claude.ai/install.sh | bash' || true
# a virtual display with a browser-viewable desktop, reachable only through an SSH tunnel (localhost:6080)
cat > /etc/systemd/system/xvfb.service <<'UNIT'
[Unit]
Description=Xvfb :1
[Service]
User=ubuntu
ExecStart=/usr/bin/Xvfb :1 -screen 0 1600x1000x24
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/desktop.service <<'UNIT'
[Unit]
Description=fluxbox + x11vnc + noVNC on localhost
After=xvfb.service
[Service]
User=ubuntu
Environment=DISPLAY=:1
ExecStart=/bin/bash -c 'fluxbox & x11vnc -display :1 -localhost -forever -nopw -quiet & exec websockify --web=/usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900'
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now xvfb.service desktop.service
touch /var/tmp/bootstrap-done
