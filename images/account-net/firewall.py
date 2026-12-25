"""The firewall around one account's Hermes (compose.account.yaml, service `net`).

This container holds the account's network, and Hermes and signal-cli run inside that network. So whatever a bot does
goes through these rules: its terminal, its browser, its MCP servers. It reaches the internet and the addresses in ALLOW,
but not the home network, Tailscale, this machine or the other accounts. From outside only the Webapp can be opened.
LAN opens a whole network, the one at home, except for this machine in it, whose addresses are in MACHINE.

Hermes starts once it sees the socket MARK, which exists only while the rules are in place.
"""
import ipaddress
import os
import re
import signal
import socket
import subprocess
import sys
import time

MARK = "hermes-firewall"
WEBAPP_PORT = 9120
# Every address that is not on the internet: home networks, Tailscale (100.64.0.0/10), containers, labs, multicast.
NOT_INTERNET = ("0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, "
                "192.0.2.0/24, 192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24, 203.0.113.0/24, 224.0.0.0/3")
RULES = """
table inet hermes_account
delete table inet hermes_account
table inet hermes_account {{
	set allowed {{
		type ipv4_addr . inet_service
		{allowed}
	}}
	chain output {{
		type filter hook output priority filter; policy accept;
		oifname "lo" accept
		ct state established,related accept
		meta nfproto ipv6 reject with icmpv6 admin-prohibited
		ip daddr . tcp dport @allowed accept
		{names}
		ip daddr {{ {machine} }} reject with icmp admin-prohibited
		{home}
		ip daddr {{ {not_internet} }} reject with icmp admin-prohibited
	}}
	chain input {{
		type filter hook input priority filter; policy drop;
		iifname "lo" accept
		ct state established,related accept
		tcp dport {port} accept
	}}
	chain forward {{
		type filter hook forward priority filter; policy drop;
	}}
}}
"""


def name_servers() -> str:
    """The rule for the servers that Docker asks about names from in here (some versions of it ask from outside)."""
    with open("/etc/resolv.conf", encoding="utf-8") as f:
        said = re.search(r"^# ExtServers: \[(.*)\]", f.read(), re.M)
    if not said:
        return "meta l4proto { tcp, udp } th dport 53 accept"
    servers = [s for s in said[1].split() if re.fullmatch(r"[0-9.]+", s)]
    return f"ip daddr {{ {', '.join(servers)} }} meta l4proto {{ tcp, udp }} th dport 53 accept" if servers else ""


def look_up(name: str) -> list[str]:
    try:
        return sorted({found[4][0] for found in socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM)})
    except (OSError, UnicodeError):  # unknown, or no name at all
        return []


def is_address(text: str) -> bool:
    try:
        return bool(ipaddress.IPv4Address(text))
    except ValueError:
        return False


def networks(text: str) -> str:
    return ", ".join(map(str, ipaddress.collapse_addresses(map(ipaddress.IPv4Network, filter(None, text.split(","))))))


def this_machine() -> str:
    """The addresses under which this container finds the machine that it runs on: those in MACHINE, and its own gateway."""
    with open("/proc/net/route", encoding="utf-8") as f:
        gateways = [socket.inet_ntoa(int(line.split()[2], 16).to_bytes(4, "little")) for line in f if line.split()[1] == "00000000"]
    return ", ".join(sorted({"127.0.0.1", *gateways, *filter(is_address, os.environ.get("MACHINE", "").split(","))}))


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    wanted = {}  # (name or address, port): its addresses
    for entry in re.split(r"[\s,]+", os.environ.get("ALLOW", "").strip()):
        if entry:
            host, _, port = entry.rpartition(":")
            if not host or not re.fullmatch("[0-9]{1,5}", port) or not 0 < int(port) < 65536:
                print(f"firewall: {entry!r} in ALLOW is not ADDRESS:PORT, so it stays closed", flush=True)
            else:
                wanted[host, int(port)] = [host] if is_address(host) else []
    names = [key for key, addresses in wanted.items() if not addresses]
    home = networks(os.environ.get("LAN", ""))
    loaded = mark = None
    while True:
        pairs = sorted({f"{address} . {port}" for (_, port), addresses in wanted.items() for address in addresses})
        if pairs != loaded:
            rules = RULES.format(allowed=f"elements = {{ {', '.join(pairs)} }}" if pairs else "", names=name_servers(),
                                 not_internet=NOT_INTERNET, port=WEBAPP_PORT, machine=this_machine(),
                                 home=f"ip daddr {{ {home} }} accept" if home else "")
            if subprocess.run(["nft", "-f", "-"], input=rules, text=True).returncode == 0:
                loaded = pairs
                print("firewall: on. Open: the internet" + (f", {home}" if home else "")
                      + "".join(f", {pair.replace(' . ', ':')}" for pair in pairs), flush=True)
            elif loaded is None:
                sys.exit("firewall: could not be turned on, so Hermes stays off")
            else:
                print("firewall: a new address could not be added; the rules stay as they were", flush=True)
        if not mark:
            mark = socket.socket(socket.AF_UNIX)
            mark.bind("\0" + MARK)
        else:
            time.sleep(60)
        for key in names:
            wanted[key] = look_up(key[0]) or wanted[key]


if __name__ == "__main__":
    main()
