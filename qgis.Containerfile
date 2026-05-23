FROM docker.io/qgis/qgis:latest

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

RUN set -eux; \
    . /etc/os-release; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl; \
    curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.noarmor.gpg" \
        -o /usr/share/keyrings/tailscale-archive-keyring.gpg; \
    curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.tailscale-keyring.list" \
        -o /etc/apt/sources.list.d/tailscale.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends tailscale; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

COPY qgis-entrypoint.sh /usr/local/bin/qgis-entrypoint.sh
RUN chmod +x /usr/local/bin/qgis-entrypoint.sh

ENTRYPOINT ["/usr/local/bin/qgis-entrypoint.sh"]
