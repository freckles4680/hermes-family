# signal-cli for Hermes's Signal channel: one daemon, any number of accounts,
# reached by the gateway on loopback.
#
# This is signal-cli's Java build. Its native build is smaller but needs a CPU
# with x86-64-v3 (AVX2), which many home servers and NAS boxes lack ("CPU ISA
# level is lower than required").
#
# To move to a newer signal-cli, set SIGNAL_CLI_VERSION and SIGNAL_CLI_SHA256
# in .env, then run `./family update`. The checksum is the sha256 of
# signal-cli-<version>.tar.gz; check the release's .asc signature
# (key FA10826A74907F9EC6BBB7FC2BA2CD21B5B09570) before trusting a new one.
# signal-cli 0.14 needs Java 25.
ARG SIGNAL_CLI_VERSION=0.14.11
ARG SIGNAL_CLI_SHA256=8653c5eb2b6ca7ba7561a198142b5534b7aa082460e4080afa2968948d969c77

FROM eclipse-temurin:25-jre AS fetch
ARG SIGNAL_CLI_VERSION
ARG SIGNAL_CLI_SHA256
# Docker refuses the download if its checksum differs.
ADD --checksum=sha256:${SIGNAL_CLI_SHA256} \
    https://github.com/AsamK/signal-cli/releases/download/v${SIGNAL_CLI_VERSION}/signal-cli-${SIGNAL_CLI_VERSION}.tar.gz \
    /tmp/signal-cli.tgz
RUN mkdir /opt/signal-cli && tar -xzf /tmp/signal-cli.tgz -C /opt/signal-cli --strip-components=1

FROM eclipse-temurin:25-jre
COPY --from=fetch /opt/signal-cli /opt/signal-cli
RUN mkdir -p /var/lib/signal-cli \
 && chown 10000:10000 /var/lib/signal-cli \
 && chmod 700 /var/lib/signal-cli

# The same uid as Hermes's `hermes` user, so outgoing attachments the gateway
# saved under /opt/data are readable here.
USER 10000:10000
ENTRYPOINT ["/opt/signal-cli/bin/signal-cli", "--config", "/var/lib/signal-cli"]
# on-connection: messages are only taken from Signal's servers while the
# gateway is listening, so nothing is lost while it restarts.
CMD ["daemon", "--http", "127.0.0.1:8085", "--receive-mode", "on-connection"]
