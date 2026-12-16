#!/usr/bin/env bash
# One-time setup on a fresh Ubuntu 24.04 Azure VM. Run it on the VM:  sudo bash vm-setup.sh <your-ssh-user>
set -euo pipefail
DEPLOY_USER="${1:?usage: sudo bash vm-setup.sh <ssh-user>}"

apt-get update
apt-get install -y docker.io docker-compose-v2
systemctl enable --now docker
usermod -aG docker "$DEPLOY_USER"          # lets the deploy job run docker without sudo

# B1s has 1 GiB of RAM; a 1 GiB swap file keeps a memory spike from killing the bot.
if [ ! -f /swapfile ]; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

mkdir -p /opt/ctmc/data
chown -R 10001:10001 /opt/ctmc/data         # the container's ctmc user
chown "$DEPLOY_USER" /opt/ctmc
touch /opt/ctmc/ctmc.env && chown "$DEPLOY_USER" /opt/ctmc/ctmc.env && chmod 600 /opt/ctmc/ctmc.env
echo "Done. Log out and back in, then fill in /opt/ctmc/ctmc.env (see deploy/AZURE.md)."
