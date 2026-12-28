#!/usr/bin/env bash
set -euo pipefail

# Domaines externes utilisés par le collecteur.
# Si un proxy HTTP(S) est configuré dans l'environnement (HTTP_PROXY / HTTPS_PROXY),
# ces domaines doivent être accessibles à travers lui.
EXTERNAL_DOMAINS=(
    "api.trainnomade.fr"
)

# Transmet le proxy système aux conteneurs Docker et affiche les domaines autorisés.
configure_proxy() {
    local proxy="${HTTP_PROXY:-${http_proxy:-${HTTPS_PROXY:-${https_proxy:-}}}}"
    if [[ -z "$proxy" ]]; then
        return
    fi

    echo "Proxy détecté : $proxy"
    echo "Domaines externes autorisés :"
    for domain in "${EXTERNAL_DOMAINS[@]}"; do
        echo "  - $domain"
    done

    # Exporter pour que docker compose les transmette aux conteneurs
    export HTTP_PROXY="${HTTP_PROXY:-${http_proxy:-}}"
    export HTTPS_PROXY="${HTTPS_PROXY:-${https_proxy:-}}"
    # Services internes : contournement du proxy
    export NO_PROXY="${NO_PROXY:-}${NO_PROXY:+,}localhost,127.0.0.1,postgres,metabase,webapp"
    echo "NO_PROXY=$NO_PROXY"
    echo ""
}

cleanup() {
    echo ""
    echo "Arrêt en cours..."
    docker compose down
}

trap cleanup EXIT

configure_proxy
docker compose up
