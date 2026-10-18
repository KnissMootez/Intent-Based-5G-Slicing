#!/usr/bin/env bash
# One-time developer setup for WSL2 / Ubuntu. Safe to re-run.
#
#   bash scripts/setup-wsl.sh          # everything (asks for sudo once)
#   bash scripts/setup-wsl.sh system   # apt packages + services only (sudo)
#   bash scripts/setup-wsl.sh user     # user tools + Python envs only (no sudo)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${VENV_DIR:-$HOME/.venvs/5g-slicing}"
RYU_VENV_DIR="${RYU_VENV_DIR:-$HOME/.venvs/5g-slicing-ryu}"
BIN="$HOME/.local/bin"
export PATH="$BIN:$PATH"

step() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }

system_packages() {
  step "apt packages: Mininet, Open vSwitch, measurement tools, Docker"
  sudo apt-get update -qq
  sudo apt-get install -y -qq \
    mininet openvswitch-switch \
    iperf3 iperf iputils-ping iproute2 net-tools ethtool tcpdump socat telnet \
    build-essential git curl unzip jq make

  # Keep an existing Docker install (e.g. docker-ce from Docker's repo, which conflicts with docker.io)
  if ! command -v docker >/dev/null; then
    sudo apt-get install -y -qq docker.io docker-compose-v2 docker-buildx
  fi

  step "services"
  sudo systemctl enable --now openvswitch-switch
  sudo systemctl enable --now docker
  if ! id -nG "$USER" | grep -qw docker; then
    sudo usermod -aG docker "$USER"
    echo "Added $USER to the docker group (takes effect after 'wsl --shutdown')."
  fi
}

user_tools() {
  step "uv (Python package manager)"
  command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh

  step "direnv (auto-activates the venv when you cd into the project)"
  command -v direnv >/dev/null || curl -sfL https://direnv.net/install.sh | bin_path="$BIN" bash

  step "Terraform"
  if ! command -v terraform >/dev/null; then
    tf_ver="$(curl -fsSL https://checkpoint-api.hashicorp.com/v1/check/terraform | python3 -c 'import json,sys; print(json.load(sys.stdin)["current_version"])')"
    tmp="$(mktemp -d)"
    curl -fsSL -o "$tmp/tf.zip" "https://releases.hashicorp.com/terraform/${tf_ver}/terraform_${tf_ver}_linux_amd64.zip"
    python3 -c 'import sys,zipfile; zipfile.ZipFile(sys.argv[1]).extract("terraform", sys.argv[2])' "$tmp/tf.zip" "$BIN"
    chmod +x "$BIN/terraform"
    rm -rf "$tmp"
  fi

  step "Azure CLI"
  command -v az >/dev/null || uv tool install --python 3.12 azure-cli

  step "shell hooks in ~/.bashrc"
  grep -q 'direnv hook bash' ~/.bashrc || echo 'eval "$(direnv hook bash)"' >> ~/.bashrc
}

python_envs() {
  step "main env (Python 3.12): agent, API, Mininet scripts, dev tools -> $VENV_DIR"
  (cd "$ROOT" && UV_PROJECT_ENVIRONMENT="$VENV_DIR" uv sync --python 3.12)

  step "controller env (Python 3.9): Ryu 4.34 is unmaintained and needs an old toolchain -> $RYU_VENV_DIR"
  uv venv "$RYU_VENV_DIR" --python 3.9 --allow-existing -q
  VIRTUAL_ENV="$RYU_VENV_DIR" uv pip install -q \
    --build-constraints "$ROOT/controller/build-constraints.txt" \
    -r "$ROOT/controller/requirements.txt"

  command -v direnv >/dev/null && (cd "$ROOT" && direnv allow)
}

case "${1:-all}" in
  system) system_packages ;;
  user)   user_tools; python_envs ;;
  all)    system_packages; user_tools; python_envs ;;
  *) echo "usage: $0 [all|system|user]"; exit 1 ;;
esac

step "done. Open a new terminal (or run: source ~/.bashrc) and cd into the project."
