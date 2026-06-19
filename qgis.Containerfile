FROM docker.io/qgis/qgis:latest

ENV DEBIAN_FRONTEND=noninteractive \
    PV_DACH_QGIS_OUTPUT_DIR=/data/qgis_output
ARG WEBHOOK_VERSION=2.8.3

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
    case "$(dpkg --print-architecture)" in \
      amd64) webhook_arch=amd64 ;; \
      arm64) webhook_arch=arm64 ;; \
      armhf) webhook_arch=arm ;; \
      i386) webhook_arch=386 ;; \
      *) echo "Unsupported webhook architecture" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/adnanh/webhook/releases/download/${WEBHOOK_VERSION}/webhook-linux-${webhook_arch}.tar.gz" \
        | tar -xz --strip-components=1 -C /usr/local/bin "webhook-linux-${webhook_arch}/webhook"; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

COPY qgis-entrypoint.sh /usr/local/bin/qgis-entrypoint.sh
COPY qgis-webhook-start.sh /usr/local/bin/pv-dach-qgis-webhook-start
COPY qgis-webhook-runner.py /usr/local/libexec/pv-dach-qgis-webhook-runner
COPY qgis-hooks.json.tmpl /etc/pv-dach/qgis-hooks.json.tmpl
RUN chmod +x \
      /usr/local/bin/qgis-entrypoint.sh \
      /usr/local/bin/pv-dach-qgis-webhook-start \
      /usr/local/libexec/pv-dach-qgis-webhook-runner

EXPOSE 9000

ENTRYPOINT ["/usr/local/bin/qgis-entrypoint.sh"]
CMD []
