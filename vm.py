#!/usr/bin/env python3
"""A virtual machine of its own for hermes-family, with a firewall around it.

On the machine that will hold it (Debian or Ubuntu), with an account that may use sudo:

    curl -fsSLO https://raw.githubusercontent.com/freckles4680/hermes-family/main/vm.py
    sudo python3 vm.py create

It makes an Ubuntu VM with QEMU/KVM and libvirt that starts and stops with the machine. The VM reaches the internet
and the addresses you allow, such as the model server. It does not reach the rest of your home network, your other
Tailscale machines or the machine it runs on. The rules are on the outside, so nothing in the VM can change them.
Afterwards `sudo hermes-vm` does the rest; without a command it lists what it can do.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

VM, USER = "hermes-family", "hermes"
HOST, GUEST = "10.77.0.1", "10.77.0.2"  # scripts/family.py knows GUEST too
SUBNET = ipaddress.ip_network("10.77.0.0/24")
BRIDGE, MAC = "virbr-hermes", "52:54:00:77:00:02"
VIRT, CPU = "kvm", "host-passthrough"  # the processor as it is: an emulated one can lack what Hermes needs
IMAGES = "https://cloud-images.ubuntu.com/releases/noble/release"  # Ubuntu 24.04 LTS
IMAGE = "ubuntu-24.04-server-cloudimg-amd64.img"
MOVE = "bash <(curl -fsSL https://raw.githubusercontent.com/freckles4680/hermes-family/main/move.sh)"

STATE = Path("/etc/hermes-vm")
ALLOWED = STATE / "allowed"  # one address:port per line; what comes after a # is a note
RULES = STATE / "firewall.nft"
KEY = STATE / "key"
UNIT = Path("/etc/systemd/system/hermes-vm-firewall.service")
FLUSHER = Path("/etc/systemd/system/nftables.service.d/hermes-vm.conf")
HOOK = Path("/etc/libvirt/hooks/qemu.d/hermes-vm")
COMMAND = Path("/usr/local/sbin/hermes-vm")
TRIAL_PORT = 8443  # https for a look at a copy on hold; scripts/family.py knows it too
MODEL, OLD_MACHINE = "the model server", "the old machine, until the move is done"
OLD_PORTS = (22, 9121, *range(9131, 9139))  # its SSH, the family's Webapp, and the Webapps of up to eight separate accounts
PACKAGES = ("qemu-system-x86", "qemu-utils", "libvirt-daemon-system", "libvirt-clients", "virtinst", "dnsmasq-base",
            "genisoimage", "nftables", "iproute2", "openssh-client", "curl")

# Every address that is not on the internet: home networks, Tailscale (100.64.0.0/10), containers, labs, multicast.
NOT_INTERNET = ("0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, "
                "192.0.2.0/24, 192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24, 203.0.113.0/24, 224.0.0.0/3")

# A drop in any table is final, so this holds whatever Docker, libvirt or ufw allow in theirs. The VM may answer who
# opened a connection to it. Only to it: it could fake answers in other people's connections, such as DNS answers to
# this machine. What it opens itself is judged packet by packet, also when it is older than these rules. "original" is
# the address that was asked for, before Docker translates one of its published ports.
FIREWALL = """\
# Written by hermes-vm. To change what the VM may reach: sudo hermes-vm allow|block ADDRESS:PORT
table inet hermes_vm
delete table inet hermes_vm
table inet hermes_vm {{
	set allowed {{
		type ipv4_addr . inet_service
		{elements}
	}}
	chain from_vm {{
		ct direction reply ct original ip daddr {guest} accept
		meta nfproto ipv6 drop
		ip saddr != {guest} drop
		meta l4proto tcp ct original ip daddr . ct original proto-dst @allowed accept
	}}
	chain forward {{
		type filter hook forward priority -10; policy accept;
		iifname "{bridge}" jump from_vm
		iifname "{bridge}" ip daddr {{ {not_internet} }} reject with icmp admin-prohibited
		oifname "{bridge}" ct direction original drop
	}}
	chain input {{
		type filter hook input priority -10; policy accept;
		iifname "{bridge}" udp dport 67 accept
		iifname "{bridge}" jump from_vm
		iifname "{bridge}" ip daddr {host} meta l4proto {{ tcp, udp }} th dport 53 accept
		iifname "{bridge}" reject with icmp admin-prohibited
	}}
}}
"""

# Before the network comes up, so before anything of the VM can run.
SERVICE = """\
[Unit]
Description=Firewall around the hermes-family VM
DefaultDependencies=no
After=local-fs.target
Before=network-pre.target shutdown.target
Wants=network-pre.target
Conflicts=shutdown.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={nft} -f {rules}

[Install]
WantedBy=multi-user.target
"""

# The system's own nftables service clears every rule there is when it starts, stops or reloads (an update of that
# package does it too), so ours come back right behind it.
AFTER_FLUSH = """\
# Written by hermes-vm: this service clears the firewall around the hermes-family VM too, so load that again.
[Service]
ExecStartPost=-{nft} -f {rules}
ExecReload=-{nft} -f {rules}
ExecStopPost=-{nft} -f {rules}
"""

# libvirt tries once to start the VM when the machine starts, so the drive with its disk has to be there by then.
DISK_FIRST = """\
# Written by hermes-vm: the VM's disk may be on a drive that is mounted late, for example by CasaOS.
[Unit]
After={mount} casaos-local-storage-first.service
"""

# libvirt asks this before it starts a VM, and doesn't start it when the answer is no.
START_HOOK = """\
#!/bin/sh
# This VM only starts behind its firewall.
[ "$1 $2" = "{name} prepare" ] || exit 0
{nft} list table inet hermes_vm >/dev/null 2>&1 || {nft} -f {rules}
"""

NETWORK = """\
<network>
  <name>{name}</name>
  <forward mode='nat'/>
  <bridge name='{bridge}' stp='on' delay='0'/>
  <ip address='{host}' netmask='{netmask}'>
    <dhcp><host mac='{mac}' ip='{guest}'/></dhcp>
  </ip>
</network>
"""

FIRST_BOOT = """\
#cloud-config
hostname: {user}
timezone: {timezone}
users:
  - name: {user}
    shell: /bin/bash
    groups: [sudo, docker]
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    lock_passwd: true
    ssh_authorized_keys: ["{key}"]
swap: {{filename: /swap.img, size: 4294967296}}
runcmd:
  - touch /etc/cloud/cloud-init.disabled
"""

# Can run again after a failure, for example when the internet was away for a moment.
SETUP = """
cloud-init status --wait >/dev/null
ready() { sudo docker compose version >/dev/null 2>&1 && sudo docker info >/dev/null 2>&1 && echo setup-done; }
ready && exit
for try in 1 2 3; do
	sudo apt-get -q -o DPkg::Lock::Timeout=600 update && sudo DEBIAN_FRONTEND=noninteractive apt-get -q -y \\
		-o DPkg::Lock::Timeout=600 install docker.io docker-compose-v2 git curl qemu-guest-agent && break
	sleep 10
done >/tmp/setup.log 2>&1
ready || tail -n 12 /tmp/setup.log
"""


def say(line: str = "") -> None:
    print(line, flush=True)


def die(line: str) -> None:
    sys.exit(f"\nerror: {line}")


def run(*command: str, check: bool = True, stdin: str | None = None) -> str:
    """The output of a command, or all it said when it failed and `check` is off. Remarks beside the output of one that
    worked are left out: virsh and tailscale make some, and the output is read by this script."""
    try:
        done = subprocess.run(command, input=stdin, text=True, errors="replace", capture_output=True,
                              env={**os.environ, "LC_ALL": "C"})
    except FileNotFoundError:
        die(f"this needs `{command[0]}`, which is not installed here")
        raise
    said = done.stdout + done.stderr if done.returncode else done.stdout
    if check and done.returncode:
        die(f"`{' '.join(command[:4])}` failed:\n{said.strip()[-1500:]}")
    return said


def works(*command: str) -> bool:
    return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True).returncode == 0


def write(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_name(f".{path.name}.new")
    new.touch(mode=mode)
    new.chmod(mode)
    new.write_text(content)
    new.replace(path)


def vm_state() -> str:
    """"running", "shut off", ..., or "" when there is no VM."""
    return run("virsh", "domstate", VM, check=False).strip() if shutil.which("virsh") and works("virsh", "dominfo", VM) else ""


# --- the firewall ---------------------------------------------------------------


def destination(value: str) -> str:
    """ADDRESS:PORT as the firewall wants it: a name is looked up once, here."""
    host, _, port = re.sub(r"^https?://", "", value.strip()).split("/")[0].rpartition(":")
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"'{value}' is not ADDRESS:PORT, for example 192.168.1.20:8080")
    try:
        ip = socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
    except OSError:
        raise ValueError(f"this machine can't find '{host}'") from None
    if ipaddress.ip_address(ip).is_loopback or ip == HOST:
        raise ValueError(f"{host} is this machine itself: use its address on the home network or its Tailscale address")
    return f"{ip}:{port}"


def allowed() -> dict[str, str]:
    """What the VM may reach besides the internet, each with its note."""
    lines = ALLOWED.read_text().splitlines() if ALLOWED.exists() else []
    pairs = [line.partition("#") for line in lines if line.partition("#")[0].strip()]
    return {address.strip(): note.strip() for address, _, note in pairs}


def load_firewall(entries: dict[str, str]) -> None:
    """Loads the rules in one step (there is no moment without them), then keeps them for the next start."""
    elements = ", ".join(entry.replace(":", " . ") for entry in entries)
    rules = FIREWALL.format(elements=f"elements = {{ {elements} }}" if elements else "", guest=GUEST, host=HOST,
                            bridge=BRIDGE, not_internet=NOT_INTERNET)
    run("nft", "-f", "-", stdin=rules)
    STATE.mkdir(mode=0o700, exist_ok=True)
    write(RULES, rules, 0o600)
    write(ALLOWED, "".join(f"{entry}  # {note}\n" for entry, note in entries.items()), 0o600)


def old_machine(value: str) -> dict[str, str]:
    """What the move needs there: its SSH, to fetch the backup, and its Webapps, to see that Hermes is off."""
    ip = destination(f"{value}:22").rpartition(":")[0] if value else ""
    return {f"{ip}:{port}": OLD_MACHINE for port in OLD_PORTS} if ip else {}


def cmd_allow(args: argparse.Namespace) -> None:
    entries = allowed()
    try:
        if args.old_machine:
            entries = {entry: note for entry, note in entries.items() if note != OLD_MACHINE} | old_machine(args.old_machine)
        if args.address:
            entries[destination(args.address)] = args.note or "added by hand"
    except ValueError as error:
        die(str(error))
    if entries != allowed():
        load_firewall(entries)
    show_allowed()


def cmd_block(args: argparse.Namespace) -> None:
    entries = {entry: note for entry, note in allowed().items() if not (args.old_machine and note == OLD_MACHINE)}
    for address in args.address:
        if entries.pop(address, None) is None:
            show_allowed()
            die(f"{address} is not in this list, so nothing was changed")
    load_firewall(entries)
    show_allowed()


def show_allowed() -> None:
    say("The VM reaches the internet, and besides that only:")
    for entry, note in allowed().items() or {"(nothing)": ""}.items():
        say(f"  {entry:<24}{note}")


# --- making the VM ----------------------------------------------------------------


def ask(question: str, default: str = "") -> str:
    try:
        return input(f"{question}{f' [{default}]' if default else ''}: ").strip() or default
    except EOFError:
        die("there is nobody here to answer: give --model, --old-machine and --yes")
        raise


def answer(given: str | None, question: str, reader, default: str = ""):
    """What was given on the command line, or typed; asked again until `reader` accepts it."""
    while True:
        value = given if given is not None else ask(question, default)
        try:
            return reader(value)
        except ValueError as error:
            if given is not None:
                die(str(error))
            say(f"  {error}")


def network_share(path: Path) -> str:
    """The shared folder that `path` is in, or "". CasaOS opens its shares to the whole home network, as root."""
    lines = "\n".join(config.read_text(errors="replace") for config in Path("/etc/samba").glob("*.conf"))
    return next((shared for shared in re.findall(r"^\s*path\s*=\s*(/.*?)\s*$", lines, re.M) if path.is_relative_to(shared)), "")


def machine() -> tuple[int, int]:
    memory = int(re.search(r"MemTotal: +(\d+)", Path("/proc/meminfo").read_text())[1]) // 1024 ** 2
    return memory + 1, os.cpu_count() or 1


def cmd_create(args: argparse.Namespace) -> None:
    if not shutil.which("apt-get") or run("dpkg", "--print-architecture").strip() != "amd64":
        die("this makes VMs on Debian and Ubuntu, on Intel or AMD processors")
    if not Path("/run/systemd/system").exists():
        die("this needs a system that runs systemd")
    if not Path("/dev/kvm").exists():
        die("this machine doesn't offer virtualization. Turn it on in its BIOS/UEFI (Intel VT-x or AMD-V, often called\n"
            "SVM) and start again. On a rented server it may not be possible.")
    if vm_state():
        say(f"There is a VM called {VM} already. Making sure that it is complete and has this version of the firewall...")
        place(allowed(), Path(disks()[0]).parent)
        finish()
        return
    for route in run("ip", "-4", "route", "show").splitlines():
        net = route.split()[0]
        if re.match(r"[\d.]+(/\d+)?$", net) and SUBNET.overlaps(ipaddress.ip_network(net)) and BRIDGE not in route:
            die(f"this machine already uses {net}, which overlaps with {SUBNET}, the network of the VM")

    if not works("virsh", "net-info", VM) and re.search(r"(0\.0\.0\.0|\*|\[::\]):53\s", run("ss", "-Hlntu")):
        die("a DNS server here (Pi-hole, AdGuard Home?) holds port 53 on every address of this machine, and the VM's network\n"
            "needs it on its own address. Let that server listen on this machine's home address only (in Docker, for example:\n"
            "192.168.1.5:53:53/tcp and 192.168.1.5:53:53/udp), then run this again.")

    # What an earlier VM was allowed stays allowed.
    entries = {entry: note for entry, note in allowed().items() if note not in (MODEL, OLD_MACHINE)}
    if model := answer(args.model, "Model server, as ADDRESS:PORT (from MODEL_BASE_URL; empty if it is on the internet)",
                       lambda value: destination(value) if value else ""):
        entries[model] = MODEL
    entries |= answer(args.old_machine, "Where Hermes runs now: that machine's address, as in BIND_IP in its .env, or else its address on the\n"
                      "home network or Tailscale (also if it is this very machine; empty if it runs nowhere yet)", old_machine)

    images = "/var/lib/libvirt/images"  # comes with libvirt, so it may not exist yet

    def disk_folder(value: str) -> Path:
        path = Path(value).expanduser().absolute()
        if not path.parent.is_dir() and value != images:
            raise ValueError(f"{path.parent} does not exist")
        for part in [path, *path.parents]:
            if part.exists() and not part.stat().st_mode & 0o001:
                raise ValueError(f"{part} is closed to other users, and the VM runs as one (libvirt-qemu). Choose a folder outside it")
        if shared := network_share(path):
            raise ValueError(f"{shared} is a network share: who can open that could read the whole VM. Choose a folder outside it")
        return path
    folder = answer(args.folder or (images if args.yes else None), "Folder for the VM's disk", disk_folder, images)

    total, cpus = machine()
    memory = args.memory or min(16, total // 2)
    if memory < 8 and not args.memory:
        die(f"this machine has {total} GB of memory, and the VM would get {memory} of it. Hermes wants 8 GB; to go on with less\n"
            "or give it more than half: --memory GB")
    parent = next(path for path in [folder, *folder.parents] if path.is_dir())
    free = shutil.disk_usage(parent).free // 10 ** 9
    disk = args.disk or 100
    if free < disk + 5:  # a disk that fills up under a running VM stops it in the middle of whatever it does
        die(f"{parent} has {free} GB free, and the VM's disk can grow to {disk} GB. Choose another folder with --folder, or a\n"
            "smaller disk with --disk GB (60 or more is comfortable)")
    say(f"""
  Ubuntu 24.04 VM "{VM}": {memory} GB of memory, {args.cpus or cpus} CPUs, a disk in {folder} that can grow to {disk} GB
  It reaches the internet, and besides that {('only ' + ', '.join(entries)) if entries else 'nothing'}
  Installed on this machine from its own package source: QEMU/KVM and libvirt""")
    if not args.yes and ask("Make it?", "y").lower() not in ("y", "yes"):
        die("nothing was changed")

    say("installing QEMU/KVM and libvirt...")
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    run("apt-get", "update", check=False)
    run("apt-get", "install", "-y", "--no-install-recommends", *PACKAGES)

    say("firewall...")
    place(entries, folder)
    settle_libvirt()

    say("network...")
    if not works("virsh", "net-info", VM):
        xml = STATE / "network.xml"
        write(xml, NETWORK.format(name=VM, bridge=BRIDGE, host=HOST, netmask=SUBNET.netmask, mac=MAC, guest=GUEST))
        run("virsh", "net-define", str(xml))
    run("virsh", "net-autostart", VM)
    if "Active:         yes" not in run("virsh", "net-info", VM):
        run("virsh", "net-start", VM)

    folder.mkdir(mode=0o711, exist_ok=True)
    image = folder / f"{VM}.qcow2"
    if image.exists():
        die(f"{image} exists already. If it is left over from an earlier try: sudo rm {image}")
    try:
        download(image)
        image.chmod(0o600)  # all chats and keys will be in it; libvirt gives it to the user that runs the VM
        run("qemu-img", "resize", str(image), f"{disk}G")
        say("starting the VM...")
        install(image, memory, args.cpus or cpus)
    finally:
        if not vm_state():  # so that this can simply be run again
            image.unlink(missing_ok=True)
    finish()


def disks() -> list[str]:
    return re.findall(r"^ *file +disk +\S+ +(/.+)$", run("virsh", "domblklist", "--details", VM), re.M)


def place(entries: dict[str, str], folder: Path) -> None:
    """The firewall, now and at every start, and this script as a command."""
    load_firewall(entries)
    nft = shutil.which("nft") or "/usr/sbin/nft"
    write(UNIT, SERVICE.format(nft=nft, rules=RULES))
    write(FLUSHER, AFTER_FLUSH.format(nft=nft, rules=RULES))
    drive = run("findmnt", "-n", "-o", "TARGET", "-T", str(next(p for p in [folder, *folder.parents] if p.is_dir()))).strip()
    mount = run("systemd-escape", "--path", "--suffix=mount", drive or "/").strip()
    for daemon in "libvirtd", "virtqemud":
        write(Path(f"/etc/systemd/system/{daemon}.service.d/hermes-vm.conf"), DISK_FIRST.format(mount=mount))
    write(HOOK, START_HOOK.format(name=VM, nft=nft, rules=RULES), 0o755)
    if Path(__file__).resolve() != COMMAND:
        write(COMMAND, Path(__file__).read_text(), 0o755)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", UNIT.name)


def finish() -> None:
    give_up = "To give this VM up and make a new one from a backup: sudo hermes-vm delete"
    if (state := vm_state()) != "running" and not works("virsh", action := "resume" if state == "paused" else "start", VM):
        die(f"the VM doesn't start: {run('virsh', action, VM, check=False).strip()}\n"
            f"Is the drive with its disk there ({', '.join(disks())})? Only if that is lost for good: sudo hermes-vm delete, and make a\n"
            "new one from a backup")
    # virt-install's first start has it that a `reboot` in the VM switches it off.
    run("virsh", "set-lifecycle-action", VM, "reboot", "restart", "--live")
    say("waiting for it to start and to install Docker (a few minutes)...")
    deadline = time.time() + 900
    while (said := inside(SETUP, timeout=3600)) is None:
        if time.time() > deadline:
            die(f"the VM doesn't answer. What it shows on its screen: sudo virsh console {VM} (leave with Ctrl+])\n{give_up}")
        time.sleep(5)
    if "setup-done" not in said:
        die(f"the VM runs, but could not install Docker. It said:\n\n{said.strip()}\n\n"
            "`sudo hermes-vm create` tries that again.")
    say()
    ok = check()
    say(f"\n{'The VM is ready.' if ok else 'The VM runs, with the problems above.'} `sudo hermes-vm check` shows this list again, and "
        "`sudo hermes-vm` all\nit can do.")


def install(image: Path, memory: int, cpus: int) -> None:
    if not KEY.exists():
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "hermes-vm", "-f", str(KEY))
    (STATE / "known_hosts").unlink(missing_ok=True)
    zone = os.path.realpath("/etc/localtime").partition("/zoneinfo/")[2] or "Etc/UTC"
    first = STATE / "first-boot.yaml"
    write(first, FIRST_BOOT.format(user=USER, timezone=zone, key=Path(f"{KEY}.pub").read_text().strip()), 0o600)
    known = run("virt-install", "--osinfo", "list")
    system = next((name for name in ("ubuntu24.04", "ubuntu22.04", "ubuntu20.04") if name in known), "linux2020")
    run("virt-install", "--name", VM, "--osinfo", system, "--virt-type", VIRT, "--import", "--memory", str(memory * 1024),
        "--vcpus", str(cpus), "--cpu", CPU,
        "--disk", f"path={image},format=qcow2,bus=virtio,discard=unmap", "--network", f"network={VM},model=virtio,mac={MAC}",
        "--cloud-init", f"user-data={first}", "--events", "on_crash=restart", "--graphics", "none", "--autostart",
        "--noautoconsole")


def settle_libvirt() -> None:
    """libvirt reads its start hooks when it starts. And beside a Docker that uses iptables, libvirt has to use that too:
    Docker drops what it doesn't know, and only rules in the same table can make an exception."""
    config = Path("/etc/libvirt/network.conf")
    if config.exists() and "firewall_backend" in config.read_text() and not re.search(r"^firewall_backend", config.read_text(), re.M):
        with config.open("a") as file:
            file.write('\n# hermes-vm: works beside Docker, whose own rules are in iptables\nfirewall_backend = "iptables"\n')
    for unit in ("libvirtd", "virtqemud", "virtnetworkd"):
        run("systemctl", "try-restart", unit, check=False)


def download(image: Path) -> None:
    """Ubuntu's own image, checked against Ubuntu's own list."""
    say("downloading Ubuntu (600 MB)...")
    wanted = re.search(rf"^([0-9a-f]{{64}}) \*?{re.escape(IMAGE)}$", fetch(f"{IMAGES}/SHA256SUMS").read().decode(), re.M)
    if not wanted:
        die(f"{IMAGES}/SHA256SUMS doesn't list {IMAGE}")
    partial, seen = image.with_suffix(".partial"), hashlib.sha256()
    with fetch(f"{IMAGES}/{IMAGE}") as source, partial.open("wb") as target:
        while block := source.read(1 << 20):
            seen.update(block)
            target.write(block)
    if seen.hexdigest() != wanted[1]:
        partial.unlink()
        die("the download is damaged. Run this again.")
    partial.replace(image)


def fetch(url: str):
    try:
        return urllib.request.urlopen(url, timeout=60)
    except OSError as error:
        die(f"can't download {url}: {error}")
        raise


# --- inside the VM ------------------------------------------------------------------


def ssh(*options: str) -> list[str]:
    return ["ssh", "-i", str(KEY), "-o", "IdentitiesOnly=yes", "-o", f"UserKnownHostsFile={STATE}/known_hosts",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR", *options, f"{USER}@{GUEST}"]


def inside(script: str, *arguments: str, timeout: int = 60) -> str | None:
    """The output of a bash script in the VM, or None when the VM can't be reached. What comes from there may be meant
    to do harm here, so it is cut off at some length and has nothing in it that a terminal would obey."""
    limited = ["bash", "-c", 'set -o pipefail; timeout --foreground "$0" "$@" 2>/dev/null | head -c 200000', str(timeout)]
    done = subprocess.run([*limited, *ssh("-o", "BatchMode=yes"), "bash -s --", *(f"'{a}'" for a in arguments)], input=script,
                          text=True, errors="replace", stdout=subprocess.PIPE)
    return None if done.returncode in (124, 255) else "".join(c for c in done.stdout if c.isprintable() or c in "\n\t")


def enter(command: str = "") -> None:
    """A terminal in the VM, or one command there, in a login shell as if it was typed there."""
    # When the output goes to a file, no terminal there either: it would change line ends.
    terminal = sys.stdin.isatty() and sys.stdout.isatty()
    os.execvp("ssh", [*ssh(*(["-t"] if terminal else [])), *([f"bash -lc {shlex.quote(command)}"] if command else [])])


def cmd_login(args: argparse.Namespace) -> None:
    enter(" ".join(args.command))


BACKUP = r"hermes-(family|accounts(-[a-z0-9-]+)?)-\d{8}-\d{6}\.tar"  # what family.py and accounts.py call their files


def cmd_move(args: argparse.Namespace) -> None:
    if not args.file:
        if old := [entry.removesuffix(":22") for entry, note in allowed().items() if note == OLD_MACHINE and entry.endswith(":22")]:
            say(f"The VM can reach the old machine at {old[0]}, so give that address when it asks. If you log in there with a key\n"
                "instead of a password, copy a backup to this machine yourself: sudo hermes-vm move FILE\n")
        enter(MOVE)
    file = Path(args.file).expanduser()
    if not re.fullmatch(BACKUP, file.name) or not file.is_file():
        die(f"{file} is not a file that `./family backup` or `./accounts backup` made (hermes-family-DATE-TIME.tar)")
    say(f"copying {file.name} into the VM...")
    with file.open("rb") as source:
        if subprocess.run([*ssh(), f"umask 077; cat > {file.name}"], stdin=source).returncode:
            die("could not copy it")
    enter(f"{MOVE} --from ~/{file.name}")


def what_runs() -> tuple[dict[str, str], dict[str, str]]:
    """The folder of `family`, one Hermes for all, and of `accounts`, one for each: first of what is live in the VM, then of
    everything in there, such as a trial copy on hold. What is on comes first."""
    found = inside("""
        list() { docker ps $1 --filter "label=$2" --format "$3"'|{{.Label "com.docker.compose.project.working_dir"}}|{{.Label "com.docker.compose.service"}}|{{.Label "com.docker.compose.project.config_files"}}' | grep "|gateway|"; }
        both() { list "$1" com.docker.compose.project=hermes-family family; list "$1" hermes.setup accounts; }
        both "" | grep -v compose.hold; echo --; both ""; both -a""")
    if found is None:
        die("the VM does not answer: sudo hermes-vm check")

    def folders(lines: str) -> dict[str, str]:
        rows = [line.split("|") for line in lines.splitlines() if "|" in line]
        return {"accounts" if row[0] == "accounts" else "family": row[1] for row in reversed(rows) if row[1]}

    live = folders(found.partition("--\n")[0])
    every = folders(found)
    return live, {**live, **every} or {"family": f"/home/{USER}/hermes-family"}


def cmd_hermes(args: argparse.Namespace) -> None:
    _, every = what_runs()
    folder = every.get(args.command_name) or next(iter(every.values()))
    enter(f"cd {shlex.quote(folder)} && ./{args.command_name} {shlex.join(args.command)}")


def cmd_backup(args: argparse.Namespace) -> None:
    """A backup made in the VM and brought out. The name comes from the VM, so it must be a new one here."""
    target = Path(args.folder).expanduser().absolute()
    if not target.is_dir():
        die(f"{target} is not a folder")
    if shared := network_share(target):
        say(f"Careful: {shared} is a network share, and the backup holds every key and password. Better use a folder outside it.\n")
    live, every = what_runs()
    for kind, home in (live or every).items():
        bring_backup(kind, home, target, args.final)


def bring_backup(kind: str, home: str, target: Path, final: bool) -> None:
    folder, make = shlex.quote(f"{home}/backups"), f"cd {shlex.quote(home)} && ./{kind} backup{' --final' if final else ''}"
    newest = f"cd {folder} && ls -t hermes-{kind}-*.tar 2>/dev/null | head -n 1"
    before = inside(newest)
    if subprocess.run([*ssh(*(["-t"] if sys.stdin.isatty() else [])), f"bash -lc {shlex.quote(make)}"]).returncode:
        die("the backup in the VM did not work")
    name = (inside(newest) or "").strip()
    copy = target / name
    if not re.fullmatch(BACKUP, name) or name == (before or "").strip():
        die("the new backup can't be found in the VM")
    if copy.exists():
        die(f"{copy} exists already, and is not replaced")
    partial, digest = copy.with_suffix(".partial"), hashlib.sha256()
    say(f"\ncopying it to {copy}...")
    source = subprocess.Popen([*ssh(), f"cat {folder}/{name}"], stdout=subprocess.PIPE)
    try:
        with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
            while block := source.stdout.read(1 << 20):
                digest.update(block)
                out.write(block)
                if shutil.disk_usage(target).free < 10 ** 9:
                    die(f"the drive with {target} is nearly full. The backup itself is in the VM, in {home}/backups")
            out.flush()
            os.fsync(out.fileno())  # on the drive, before the one in the VM goes
        if digest.hexdigest() not in (inside(f"sha256sum < {folder}/{name}", timeout=600) or ""):
            die(f"the copy was cut off. The backup itself is in the VM, in {home}/backups")
        partial.replace(copy)
    except OSError as error:
        die(f"could not write {copy}: {error}")
    finally:
        source.kill()
        partial.unlink(missing_ok=True)
    if "SUDO_UID" in os.environ:
        try:
            os.chown(copy, int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))
        except OSError:  # a drive formatted for Windows has no owners
            pass
    inside(f"rm -f {folder}/{name}")
    say("Saved here, and removed from the VM. It holds every key and password, and is not encrypted.")


# --- the checklist -------------------------------------------------------------------


def row(kind: str, line: str, *steps: str) -> bool:
    say(f"{'[' + kind + ']':<8}{line}")
    for step in steps:
        say(f"          {step}")
    return kind != "fail"


def opens(ip: str, port: int) -> bool:
    try:
        socket.create_connection((ip, port), timeout=1.5).close()
        return True
    except OSError:
        return False


def should_be_blocked() -> dict[str, list[str]]:
    """Addresses that this machine can open, so that no answer in the VM means the firewall and not an empty port."""
    ours = re.findall(r"^\d+: (\S+) +inet ([\d.]+)", run("ip", "-4", "-o", "addr"), re.M)
    ours = [HOST, *(ip for name, ip in ours if not re.match(r"lo$|docker|br-|veth|virbr", name))]
    ports = sorted({int(port) for port in re.findall(r":(\d+) ", run("ss", "-Htln"))} - {53})
    routers = re.findall(r"^default via ([\d.]+)", run("ip", "-4", "route"), re.M)
    found = {}
    for what, places, tried in ("this machine", ours, ports), ("the router", routers, (80, 443, 53, 22)):
        first = (next((f"{ip}:{port}" for port in tried if f"{ip}:{port}" not in allowed() and opens(ip, port)), None)
                 for ip in dict.fromkeys(places))
        found[what] = [address for address in first if address]
    return found


PROBE = """
try() { timeout 15 bash -c 'exec 3<>"/dev/tcp/${0%:*}/${0##*:}"' "$1" 2>/dev/null && echo "$1 open" || echo "$1 closed"; }
for address; do try "$address" & done
{ curl -sS -m 30 -o /dev/null https://github.com 2>/dev/null && echo "internet open" || echo "internet closed"; } &
wait
port=$(docker ps --filter label=com.docker.compose.project=hermes-family --format '{{.Ports}}' | sed -nE 's/.*:([0-9]+)->9121.*/\\1/p' | head -n 1)
echo "port ${port:=9121}"
docker ps --filter label=com.docker.compose.project=hermes-family --filter label=com.docker.compose.service=gateway \\
	--format '{{.Label "com.docker.compose.project.config_files"}}|{{.Label "com.docker.compose.project.working_dir"}}' |
	while IFS='|' read -r files dir; do case $files in *compose.hold*)
		grep -q '"final": true' "$dir/restored.json" && echo "hold final" || echo "hold trial" ;; esac; done
docker ps --filter label=hermes.setup --format '{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.project.config_files"}}|{{.Label "com.docker.compose.project.working_dir"}}' |
	while IFS='|' read -r project files dir; do
		name=${project#hermes-} hold=live answers=no
		at=$(docker ps --filter "label=com.docker.compose.project=$project" --format '{{.Ports}}' | sed -nE 's/.*:([0-9]+)->9120.*/\\1/p' | head -n 1)
		case $files in *compose.hold*) hold=trial; ! grep -q '"final": true' "$dir/state/$name.json" || hold=final ;; esac
		! curl -s -m 8 "http://GUEST:$at/api/health" | grep -q '"ok":true' || answers=yes
		echo "account $name ${at:-0} $hold $answers"
	done
if [ -n "$(docker ps -aq --filter label=com.docker.compose.project=hermes-family)" ]; then echo "installed yes family"
elif [ -n "$(docker ps -aq --filter label=hermes.setup)" ]; then echo "installed yes accounts"
elif grep -q '"final_backup": "' ~/hermes-family/state/*.json 2>/dev/null; then echo "installed off accounts"
elif grep -q '"final_backup"' ~/hermes-family/restored.json 2>/dev/null; then echo "installed off family"; fi
echo "id $(curl -s -m 8 "http://GUEST:$port/_family/id" | tr -dc '0-9a-f' | head -c 32)"
""".replace("GUEST", GUEST)


def check() -> bool:
    if not (state := vm_state()):
        die("there is no VM yet: sudo python3 vm.py create")
    good = [row("ok", "The VM runs") if state == "running" else
            row("fail", "The VM is paused. Usually the disk it is on is full (df -h)", f"Make room, then: sudo virsh resume {VM}")
            if state == "paused" else row("fail", f"The VM is {state}", f"sudo virsh start {VM}")]
    if "Autostart:      enable" not in run("virsh", "dominfo", VM):
        good.append(row("fail", "The VM does not start with this machine", f"sudo virsh autostart {VM}"))
    if not works("nft", "list", "table", "inet", "hermes_vm"):
        good.append(row("fail", "The firewall around the VM is not loaded", f"sudo systemctl restart {UNIT.stem}"))
    elif not works("systemctl", "is-enabled", UNIT.name):
        good.append(row("fail", "The firewall does not come back after a reboot", f"sudo systemctl enable {UNIT.stem}"))
    if state != "running":
        return False
    entries, blocked = allowed(), should_be_blocked()
    said = inside(PROBE, *entries, *sum(blocked.values(), []))
    if said is None:
        return row("fail", f"The VM does not answer at {GUEST}", f"sudo virsh console {VM}   (leave with Ctrl+])")
    seen = dict(line.split(" ", 1) for line in said.splitlines() if " " in line)
    live = re.fullmatch(r"[0-9a-f]{32}", seen.get("id", "")) and re.fullmatch(r"\d{1,5}", seen.get("port", ""))
    accounts = re.findall(r"^account ([a-z][a-z0-9-]{0,30}) (\d{1,5}) (live|trial|final) (yes|no)$", said, re.M)
    moved = live and seen.get("hold") != "trial" or any(hold != "trial" for _, _, hold, _ in accounts)
    good.append(row("ok", "The VM reaches the internet") if seen.get("internet") == "open" else
                row("fail", "The VM does not reach the internet"))
    old = [entry for entry, note in entries.items() if note == OLD_MACHINE]
    pages = [entry for entry in old if not entry.endswith(":22")]  # one of them is enough: the family's, or that of any account
    silent = [entry for entry in old if seen.get(entry) != "open" and (entry not in pages or not any(seen.get(page) == "open" for page in pages))]
    if silent and not moved:  # off after the move, but needed for it
        row("you", f"The VM gets no answer from the old machine at {', '.join(entry for entry in silent if entry not in pages[1:])}"
            + (" (or 9131 and up, with separate accounts)" if {*pages} & {*silent} else "") + ", and the move needs that",
            "Is Hermes on there, and is that the address it listens on? Another one: sudo hermes-vm allow --old-machine ADDRESS",
            "A firewall there has to let in " + (f"the VM too ({GUEST} if it is this same machine)" if any(
                opens(*split(entry)) for entry in silent) else "this machine"))
    for entry, note in entries.items():
        if seen.get(entry) == "open":
            row("ok", f"The VM reaches {entry} ({note})")
        elif entry not in old:
            good.append(row("fail", f"The VM gets no answer from {entry} ({note})",
                            "This machine does, so it may only accept some machines." if opens(*split(entry)) else
                            "This machine doesn't either: is it on, and is that still its address?"))
    leaks = [f"{address} ({what})" for what, tried in blocked.items() for address in tried if seen.get(address) != "closed"]
    if leaks:
        good.append(row("fail", f"The VM reaches what it should not: {', '.join(leaks)}", f"sudo systemctl restart {UNIT.stem}"))
    elif any(blocked.values()):
        row("ok", "Blocked for the VM: " + ", ".join(f"{what} ({', '.join(tried)})" for what, tried in blocked.items() if tried))
    else:
        row("skip", "Nothing here answers that the VM should not reach, so blocking could not be tried")
    at = lambda port: f"http://{GUEST}:{port}"
    spare = seen.get("hold") and any(hold == "live" for _, _, hold, _ in accounts)
    if live:
        row("ok", f"Hermes answers in the VM: {at(seen['port'])} from this machine")
        if spare:
            row("held", "That is a copy of the shared family. The accounts are live and don't need it. How to switch it off:", "sudo hermes-vm family status")
        elif hold := seen.get("hold"):
            on_hold("family", hold, at(seen["port"]))
        else:
            good.append(check_https(at(seen["port"]), "/_family/id", seen["id"]))
    for name, port, _, answers in accounts:
        good.append(row("ok", f"{name}: Hermes answers in the VM: {at(port)} from this machine") if answers == "yes" else
                    row("fail", f"{name}: Hermes doesn't answer. After a start it takes some minutes. If it stays like this:",
                        f"sudo hermes-vm accounts apply {name}"))
    if waiting := [(name, hold, at(port)) for name, port, hold, _ in accounts if hold != "live"]:
        on_hold("accounts", *waiting[0][1:], "" if len(waiting) == len(accounts) else ", ".join(name for name, *_ in waiting) + ": ")
    good += [check_https(at(port), "/api/health", '"ok":true', name) for name, port, hold, answers in accounts
             if hold == "live" and answers == "yes"]
    if live or accounts:
        if old and moved and not (waiting or live and seen.get("hold") and not spare):
            row("you", "The move is done, so the VM doesn't need the old machine any more:", "sudo hermes-vm block --old-machine")
    elif known := re.fullmatch(r"(yes|off) (family|accounts)", seen.get("installed", "")):
        if known[1] == "off":
            row("you", "Hermes in the VM is off since `backup --final`, and stays off. To use it here again:", f"sudo hermes-vm {known[2]} go-live")
            return all(good)
        good.append(row("fail", "Hermes is in the VM but doesn't answer. After a start it takes some minutes. If it stays like this:",
                        f"sudo hermes-vm {known[2]} apply"))
    else:
        row("you", "Hermes is not in the VM yet", "sudo hermes-vm move")
    return all(good)


def on_hold(kind: str, hold: str, webapp: str, who: str = "") -> None:
    row("held", f"{who}It is a trial copy. When it looks right:  sudo hermes-vm move  again, with `f` for the final backup.\n"
        f"        (The old machine is gone for good? Then right now:  sudo hermes-vm {kind} go-live)"
        if hold == "trial" else f"{who}It has the final backup, and is still on hold. To turn it on:  sudo hermes-vm {kind} go-live",
        "The family's https address moves after that. To look at the copy until then:" if kind == "family" else
        "The https addresses come after that. To look at one of the accounts until then (the number at the end says which):",
        *([too_old()] if too_old() else []), f"sudo tailscale serve --bg --https={TRIAL_PORT} {webapp}",
        f"and open https://<this machine's Tailscale name>:{TRIAL_PORT}. When you are done: sudo tailscale serve --https={TRIAL_PORT} off")


def split(entry: str) -> tuple[str, int]:
    ip, _, port = entry.rpartition(":")
    return ip, int(port)


def too_old() -> str:
    """Tailscale before 1.92 only leads to the machine it runs on itself."""
    version = re.match(r"(\d+)\.(\d+)", run("tailscale", "version", check=False)) if shutil.which("tailscale") else None
    return f"first `sudo tailscale update` (it is {version[0]} here, and this needs 1.92)" if version and (
        int(version[1]), int(version[2])) < (1, 92) else ""


def check_https(target: str, page: str, expected: str, account: str = "") -> bool:
    """Whether Tailscale on this machine leads an https address to a Webapp in the VM, one of whose pages says `expected`."""
    whose, there = (f"{account}: ", f"{account}'s account") if account else ("", "the VM")
    if not shutil.which("tailscale"):
        return row("you", f"{whose}For an https address, install Tailscale on this machine (not in the VM)", "https://tailscale.com/download/linux")
    try:
        config = json.loads(run("tailscale", "serve", "status", "--json", check=False))
    except ValueError:
        config = {}
    before = []  # what leads to the Hermes that ran here until now
    for service, part in [("", config), *(config.get("Services") or {}).items()]:
        for address, web in (part.get("Web") or {}).items():
            leads_to = str(((web.get("Handlers") or {}).get("/") or {}).get("Proxy", "")).rstrip("/")
            url, port = f"https://{address.removesuffix(':443')}", address.rpartition(":")[2]
            if leads_to != target:
                if leads_to.endswith(target[target.rindex(":"):]):
                    before.append((url, f"sudo tailscale serve {f'--service={service}' if service else '--bg'} --https={port} {target}"))
            elif port != str(TRIAL_PORT):
                if expected in run("bash", "-c", 'curl -s -m 10 "$0" | head -c 1000', url + page, check=False):
                    return row("ok", f"{whose}{url} leads to Hermes in the VM")
                return row("you", f"{whose}{url} is set up here, but gives no answer from this machine",
                           "Approve it at https://login.tailscale.com/admin/services, or try it on a phone.")
    if advice := too_old():
        return row("you", f"No https address leads to {there} yet. For that, {advice}")
    if before:
        return row("you", f"{whose}{before[0][0]} still leads to the Hermes that ran on this machine. To lead it to the VM:", before[0][1])
    if account:  # the steps that `./accounts check` prints outside a VM
        page = "https://login.tailscale.com/admin/services"
        return row("you", f"No https address leads to {there} yet. The live Screen needs one, and so do a phone's microphone and notifications:",
                   f"1. In {page}: Advertise > Define a Service, name hermes-{account}, port 443",
                   f"2. sudo tailscale serve --service=svc:hermes-{account} --https=443 {target}",
                   f"3. In {page} open hermes-{account} and approve this machine")
    return row("you", "No https address leads to the VM yet. The live Screens need one, and so do a phone's microphone and notifications",
               "For the address the family has used until now, this prints every step:  sudo hermes-vm family check",
               f"For one under this machine's own name:  sudo tailscale serve --bg --https=443 {target}")


def cmd_check(_: argparse.Namespace) -> None:
    sys.exit(0 if check() else 1)


def cmd_delete(_: argparse.Namespace) -> None:
    if not vm_state():
        die("there is no VM")
    say(f"This deletes the VM with everything in it: chats, files, keys, and the backups that are only there.\n  {', '.join(disks())}")
    if ask("Type 'delete it' to continue") != "delete it":
        die("cancelled, nothing was changed")
    files = disks()
    if vm_state() != "shut off":
        run("virsh", "destroy", VM)
    run("virsh", "undefine", VM, "--nvram", "--remove-all-storage")
    for file in files:  # libvirt leaves those that it doesn't manage
        Path(file).unlink(missing_ok=True)
    say("Deleted. The firewall and QEMU/KVM are still here, for a new `create`.")


def main() -> None:
    parser = argparse.ArgumentParser(prog="hermes-vm", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command_name", required=True, metavar="COMMAND")

    def command(name: str, function, about: str) -> argparse.ArgumentParser:
        added = commands.add_parser(name, help=about, description=about)
        added.set_defaults(function=function)
        return added
    create = command("create", cmd_create, "make the VM and the firewall around it")
    create.add_argument("--model", metavar="ADDRESS:PORT", help="the model server, or '' for one on the internet")
    create.add_argument("--old-machine", metavar="ADDRESS", help="where Hermes runs now, or '' for none")
    create.add_argument("--folder", help="where the VM's disk goes")
    create.add_argument("--memory", type=int, metavar="GB", help="default: half of this machine's, 16 at most")
    create.add_argument("--cpus", type=int, help="default: all of them, shared with this machine")
    create.add_argument("--disk", type=int, metavar="GB", help="how far its disk can grow (default 100)")
    create.add_argument("--yes", action="store_true", help="don't ask whether to go on")
    command("check", cmd_check, "whether the VM, its firewall and Hermes's address work")
    move = command("move", cmd_move, "move Hermes into the VM; with FILE: from a backup on this machine")
    move.add_argument("file", nargs="?", metavar="FILE")
    for name, about in ("family", ""), ("accounts", ", when everybody has a Hermes of their own"):
        command(name, cmd_hermes, f"run ./{name} in the VM, for example: hermes-vm {name} go-live{about}").add_argument(
            "command", nargs=argparse.REMAINDER)
    backup = command("backup", cmd_backup, "make a backup in the VM and copy it to this machine")
    backup.add_argument("folder", nargs="?", default=".", metavar="FOLDER")
    backup.add_argument("--final", action="store_true", help="and keep Hermes in the VM off from then on, to go back to another machine")
    login = command("login", cmd_login, "a terminal in the VM, or run one command there")
    login.add_argument("command", nargs=argparse.REMAINDER)
    allow = command("allow", cmd_allow, "let the VM reach one more ADDRESS:PORT; without one: show the list")
    allow.add_argument("address", nargs="?", metavar="ADDRESS:PORT")
    allow.add_argument("note", nargs="?", help="what it is, for the list")
    allow.add_argument("--old-machine", metavar="ADDRESS", help="correct where Hermes runs until it is moved")
    block = command("block", cmd_block, "take an address off that list")
    block.add_argument("address", nargs="*", metavar="ADDRESS:PORT")
    block.add_argument("--old-machine", action="store_true", help="everything that the move needed there")
    command("delete", cmd_delete, "delete the VM and everything in it")
    args = parser.parse_args(sys.argv[1:] or ["--help"])
    os.environ["PATH"] = os.environ.get("PATH", "/usr/bin:/bin") + ":/usr/sbin:/sbin"  # cron leaves these out
    if os.geteuid():
        die(f"this changes the machine, so run it with sudo: sudo {'hermes-vm' if COMMAND.exists() else 'python3 vm.py'} {' '.join(sys.argv[1:])}")
    args.function(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nstopped")
