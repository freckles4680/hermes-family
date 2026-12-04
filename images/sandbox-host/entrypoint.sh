#!/bin/sh
# Starts dockerd on a private Unix socket (no TCP listener) and keeps sandbox
# containers off private networks: they get the internet, but not your LAN,
# your router, the Docker host, or each other.
set -eu

SOCKET=/run/dockerd/docker.sock

firewall() {
	# DOCKER-USER is the chain Docker reserves for operator rules; it sees every
	# packet forwarded to or from a sandbox. Wait for dockerd to create it.
	until iptables -nL DOCKER-USER >/dev/null 2>&1; do sleep 1; done
	iptables -F DOCKER-USER
	if [ "${SANDBOX_ALLOW_LAN:-0}" != "1" ]; then
		for net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10; do
			iptables -A DOCKER-USER -d "$net" -m conntrack --ctstate NEW -j DROP
		done
		ip6tables -nL DOCKER-USER >/dev/null 2>&1 && {
			ip6tables -F DOCKER-USER
			for net in fc00::/7 fe80::/10; do
				ip6tables -A DOCKER-USER -d "$net" -m conntrack --ctstate NEW -j DROP
			done
			ip6tables -A DOCKER-USER -j RETURN
		}
		echo "family-sandbox-host: sandboxes are blocked from private networks"
	else
		echo "family-sandbox-host: SANDBOX_ALLOW_LAN=1, sandboxes may reach private networks"
	fi
	iptables -A DOCKER-USER -j RETURN
}
firewall &

# --icc=false: sandboxes on the default bridge cannot talk to one another.
exec dockerd-entrypoint.sh dockerd --host="unix://$SOCKET" --icc=false "$@"
