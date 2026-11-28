#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose up --build -d
echo 'DevPilot: http://127.0.0.1:5103'
