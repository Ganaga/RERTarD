#!/usr/bin/env bash
set -euo pipefail

cleanup() {
    echo ""
    echo "Arrêt en cours..."
    docker compose down
}

trap cleanup EXIT

docker compose up
