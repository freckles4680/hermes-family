# Runs scripts/family.py and scripts/accounts.py for machines without Python
# 3.11+: Python plus the Docker CLI with its Compose and Buildx plugins, copied
# from the official images. Used only by the `family` and `accounts` launchers.
ARG DOCKER_CLI_TAG=29-cli
FROM docker:${DOCKER_CLI_TAG} AS docker

FROM python:3.13-alpine
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins
# Not /tmp: a backup to restore can lie there, and the launcher then mounts this machine's /tmp, read-only.
RUN mkdir -m 1777 /scratch
ENV HOME=/scratch TMPDIR=/scratch PYTHONDONTWRITEBYTECODE=1
WORKDIR /work
ENTRYPOINT ["python3"]
