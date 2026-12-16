#!/bin/bash
# Paste into the VM's "Custom data" box when creating it. Runs once, as root, on first boot.
# Same steps as vm-setup.sh, with the admin user fixed to "ctmc".
set -euo pipefail
DEPLOY_USER=ctmc

apt-get update
apt-get install -y docker.io docker-compose-v2
systemctl enable --now docker
usermod -aG docker "$DEPLOY_USER"

if [ ! -f /swapfile ]; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

mkdir -p /opt/ctmc/data
chown -R 10001:10001 /opt/ctmc/data
chown "$DEPLOY_USER" /opt/ctmc
