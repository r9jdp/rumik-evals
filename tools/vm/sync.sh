#!/usr/bin/env bash
# Copy this checkout to the VM (no git push needed) and install deps there.
#   tools/vm/sync.sh <vm-ip>
set -euo pipefail
IP=${1:?usage: sync.sh <vm-ip>}
KEY=${KEY:-~/.ssh/rumik-evals.pem}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
rsync -az --delete -e "ssh -i $KEY -o BatchMode=yes" \
  --exclude .venv --exclude runs --exclude .claude --exclude __pycache__ --exclude .pytest_cache \
  "$ROOT/" "ubuntu@$IP:~/rumik/"
ssh -i "$KEY" -o BatchMode=yes "ubuntu@$IP" \
  'cd ~/rumik && ~/.local/bin/uv sync -q --extra workspace $( [ -n "$(grep -s "^browser" pyproject.toml)" ] && echo --extra browser ) && ~/.local/bin/uv run pytest -q 2>&1 | tail -1'
