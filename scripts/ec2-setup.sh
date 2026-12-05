#!/usr/bin/env bash
# Install Docker on a fresh Ubuntu x86 EC2 host; does not start the Telegram bot.
set -euo pipefail
if [[ "$(uname -s)" != Linux || ! -r /etc/os-release ]]; then
    echo 'Run this script on your Ubuntu EC2 instance.' >&2
    exit 1
fi
if [[ $EUID -ne 0 ]]; then
    echo 'Run with sudo: sudo bash scripts/ec2-setup.sh' >&2
    exit 1
fi
source /etc/os-release
if [[ "$ID" != ubuntu || ( "$VERSION_ID" != 24.04 && "$VERSION_ID" != 26.04 ) ]]; then
    echo 'This setup targets Ubuntu Server 24.04 or 26.04 LTS.' >&2
    exit 1
fi
if [[ "$(dpkg --print-architecture)" != amd64 ]]; then
    echo 'Use the 64-bit x86 AMI for this EC2 deployment.' >&2
    exit 1
fi

# Keep existing Docker installations when they already include Compose.
if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
    systemctl enable --now docker
    echo 'Docker and Compose are already installed.'
    exit 0
fi
for package in docker.io docker-compose docker-compose-v2 docker-doc docker-buildx \
    podman-docker containerd runc; do
    if dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q 'install ok installed'; then
        echo "Conflicting package $package found. Follow Docker's Ubuntu install guide before retrying." >&2
        exit 1
    fi
done

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl
install -m 0755 -d /etc/apt/keyrings
curl --fail --silent --show-error --location https://download.docker.com/linux/ubuntu/gpg \
    -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $VERSION_CODENAME
Components: stable
Architectures: amd64
Signed-By: /etc/apt/keyrings/docker.asc
EOF
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable --now docker
docker compose version
echo 'Docker is ready. Continue with docs/ec2.md; run the deployment commands with sudo.'
