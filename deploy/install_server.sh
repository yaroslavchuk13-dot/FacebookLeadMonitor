#!/usr/bin/env bash
# One-time preparation of a fresh Ubuntu 24.04 server (run as root):
#   bash deploy/install_server.sh
# Installs Docker, adds 2 GB swap, enables the firewall (only SSH open).
set -euo pipefail

echo "== System updates"
apt-get update
apt-get -y upgrade

echo "== Docker"
apt-get install -y docker.io docker-compose-v2 git nano
systemctl enable --now docker

echo "== Swap 2 GB (safety net if Chromium needs more memory)"
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "== Firewall: only SSH from outside"
apt-get install -y ufw
ufw allow OpenSSH
ufw --force enable

echo "== Automatic security updates"
apt-get install -y unattended-upgrades
dpkg-reconfigure -f noninteractive unattended-upgrades

echo "Done. Next: cp .env.example .env && nano .env"
