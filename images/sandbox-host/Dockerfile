# The private Docker daemon that runs every profile's sandbox container.
# Official docker-in-docker image plus one script: an egress firewall.
ARG DIND_TAG=29-dind
FROM docker:${DIND_TAG}
COPY --chmod=0755 entrypoint.sh /usr/local/bin/family-sandbox-host
ENTRYPOINT ["/usr/local/bin/family-sandbox-host"]
