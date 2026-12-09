# signal-cli for Hermes's Signal channel: one daemon, any number of accounts,
# reached by the gateway on loopback. Uses the native build (no Java).
#
# To move to a newer signal-cli, set SIGNAL_CLI_VERSION and SIGNAL_CLI_SHA256
# in .env, then run `./family update`. The checksum is the sha256 of
# signal-cli-<version>-Linux-native.tar.gz; check the release's .asc signature
# (key FA10826A74907F9EC6BBB7FC2BA2CD21B5B09570) before trusting a new one.
ARG SIGNAL_CLI_VERSION=0.14.11
ARG SIGNAL_CLI_SHA256=ec27e647a24fc308fa538bdedc5e47bb3029d4736993f3a067e5ffa3b834310a

FROM debian:trixie-slim AS fetch
ARG SIGNAL_CLI_VERSION
ARG SIGNAL_CLI_SHA256
# Docker refuses the download if its checksum differs.
ADD --checksum=sha256:${SIGNAL_CLI_SHA256} \
    https://github.com/AsamK/signal-cli/releases/download/v${SIGNAL_CLI_VERSION}/signal-cli-${SIGNAL_CLI_VERSION}-Linux-native.tar.gz \
    /tmp/signal-cli.tgz
RUN tar -xzf /tmp/signal-cli.tgz -C /usr/local/bin signal-cli

FROM debian:trixie-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /var/lib/signal-cli \
 && chown 10000:10000 /var/lib/signal-cli \
 && chmod 700 /var/lib/signal-cli
COPY --from=fetch /usr/local/bin/signal-cli /usr/local/bin/signal-cli

# The same uid as Hermes's `hermes` user, so outgoing attachments the gateway
# saved under /opt/data are readable here.
USER 10000:10000
ENTRYPOINT ["signal-cli", "--config", "/var/lib/signal-cli"]
# on-connection: messages are only taken from Signal's servers while the
# gateway is listening, so nothing is lost while it restarts.
CMD ["daemon", "--http", "127.0.0.1:8085", "--receive-mode", "on-connection"]
