"""sandbox-guard: a filtering proxy in front of the sandbox Docker daemon.

The Hermes gateway needs a Docker API to start each profile's sandbox, but a
raw Docker socket is root on the machine that runs the daemon: anything that
took over the gateway could ask for a privileged container, mount the daemon's
disks, or share its namespaces. This proxy is the only Docker socket the
gateway is given. It forwards the handful of calls Hermes makes and refuses
everything else, so the worst a hijacked gateway can start is another
locked-down sandbox.

Design rules, in order of importance:

* Allowlist, not denylist. An endpoint or option that is not named here is
  refused. A new Docker feature is closed until someone opens it.
* One request per connection. Every forwarded request is sent upstream with
  ``Connection: close`` (or as the protocol upgrade it asked for), then bytes
  are copied both ways until either side closes. Nothing a client sends after
  an accepted request is ever parsed by the daemon as a second request.
* Anything this parser does not understand is refused, never passed through.

Stdlib only. Runs as an unprivileged, network-less, read-only container.
"""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import sys
import threading

UPSTREAM = os.environ.get("GUARD_UPSTREAM", "/run/dockerd/docker.sock")
LISTEN = os.environ.get("GUARD_LISTEN", "/run/sandbox/docker.sock")
DATA_ROOT = os.environ.get("GUARD_DATA_ROOT", "/opt/data").rstrip("/")
MAX_HEAD = 64 * 1024
MAX_BODY = 4 * 1024 * 1024

# Linux capabilities Hermes adds back after --cap-drop ALL. None of them lets a
# process leave its container.
ALLOWED_CAPS = {"DAC_OVERRIDE", "CHOWN", "FOWNER", "SETUID", "SETGID"}
ALLOWED_NETWORK_MODES = {"", "default", "bridge", "none"}
ALLOWED_RUNTIMES = {"", "runc", "runsc"}  # runsc = gVisor, if you install it
ALLOWED_SECURITY_OPTS = {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}

_ID = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
_IMAGE = r"[A-Za-z0-9][A-Za-z0-9_.:/@-]*"
_VERSION = re.compile(r"^/v\d+\.\d+(?=/)")

# (method, path regex) -> what to check. "create" and "exec" inspect the JSON
# body; "plain" forwards as is.
ROUTES: list[tuple[str, re.Pattern[str], str]] = [
    ("GET", re.compile(r"^/_ping$"), "plain"),
    ("HEAD", re.compile(r"^/_ping$"), "plain"),
    ("GET", re.compile(r"^/version$"), "plain"),
    ("GET", re.compile(r"^/info$"), "plain"),
    ("GET", re.compile(r"^/events$"), "plain"),
    ("GET", re.compile(r"^/containers/json$"), "plain"),
    ("POST", re.compile(r"^/containers/create$"), "create"),
    ("GET", re.compile(rf"^/containers/{_ID}/(json|logs|top|stats|changes)$"), "plain"),
    ("POST", re.compile(rf"^/containers/{_ID}/(start|stop|kill|restart|wait|resize|attach)$"), "plain"),
    ("POST", re.compile(rf"^/containers/{_ID}/exec$"), "exec"),
    ("GET", re.compile(rf"^/containers/{_ID}/archive$"), "plain"),
    ("HEAD", re.compile(rf"^/containers/{_ID}/archive$"), "plain"),
    ("PUT", re.compile(rf"^/containers/{_ID}/archive$"), "plain"),
    ("DELETE", re.compile(rf"^/containers/{_ID}$"), "plain"),
    ("POST", re.compile(rf"^/exec/{_ID}/(start|resize)$"), "plain"),
    ("GET", re.compile(rf"^/exec/{_ID}/json$"), "plain"),
    ("GET", re.compile(r"^/images/json$"), "plain"),
    ("GET", re.compile(rf"^/images/{_IMAGE}/json$"), "plain"),
    ("POST", re.compile(r"^/images/create$"), "pull"),
]


class Refused(Exception):
    """The request is not allowed; the message is returned to the client."""


def log(msg: str) -> None:
    print(f"sandbox-guard: {msg}", file=sys.stderr, flush=True)


# --- policy -----------------------------------------------------------------


def _truthy(value: object) -> bool:
    return value not in (None, False, 0, "", [], {})


def _host_path_ok(path: object) -> bool:
    """A bind-mount source must be a real path inside the Hermes data volume.

    The data volume is mounted read-only here at the same path, so every
    existing component is checked: a symlink planted in it
    (``/opt/data/x -> /``) is refused, and so is anything this process cannot
    inspect. The check and the daemon's own mount are two separate steps, so
    this narrows that trick rather than making it impossible; see README
    "Security model".
    """
    if not isinstance(path, str) or not path.startswith(DATA_ROOT + "/"):
        return False
    clean = path.rstrip("/")
    if os.path.normpath(clean) != clean:
        return False
    current = DATA_ROOT
    for part in clean[len(DATA_ROOT) + 1:].split("/"):
        current = f"{current}/{part}"
        try:
            if stat.S_ISLNK(os.lstat(current).st_mode):
                return False
        except FileNotFoundError:
            return True  # Docker creates the rest; nothing there to follow
        except OSError:
            return False
    return True


def check_create(body: dict) -> None:
    host = body.get("HostConfig") or {}
    if not isinstance(host, dict):
        raise Refused("HostConfig must be an object")

    # Options that are refused whenever they are set to anything.
    for key in (
        "Privileged", "Devices", "DeviceRequests", "DeviceCgroupRules",
        "CgroupParent", "Sysctls", "PublishAllPorts", "PortBindings", "Links",
        "VolumeDriver", "ContainerIDFile", "CgroupnsMode", "Isolation", "Cgroup",
        "GroupAdd", "ExtraHosts", "Annotations", "StorageOpt", "MaskedPaths", "ReadonlyPaths",
    ):
        value = host.get(key)
        if key == "CgroupnsMode" and value in ("", "private"):
            continue
        if _truthy(value):
            raise Refused(f"HostConfig.{key} is not allowed")

    for key in ("PidMode", "IpcMode", "UTSMode", "UsernsMode"):
        if host.get(key) not in (None, "", "private"):
            raise Refused(f"HostConfig.{key}={host.get(key)!r} is not allowed")

    if host.get("NetworkMode") not in (None, *ALLOWED_NETWORK_MODES):
        raise Refused(f"HostConfig.NetworkMode={host.get('NetworkMode')!r} is not allowed")
    if host.get("Runtime") not in (None, *ALLOWED_RUNTIMES):
        raise Refused(f"HostConfig.Runtime={host.get('Runtime')!r} is not allowed")

    for cap in host.get("CapAdd") or []:
        if str(cap).upper().removeprefix("CAP_") not in ALLOWED_CAPS:
            raise Refused(f"capability {cap!r} is not allowed")
    for opt in host.get("SecurityOpt") or []:
        if opt not in ALLOWED_SECURITY_OPTS:
            raise Refused(f"security option {opt!r} is not allowed")
    oom = host.get("OomScoreAdj")
    if isinstance(oom, int) and oom < 0:
        raise Refused("a negative OomScoreAdj is not allowed")

    # --volumes-from another container only repeats mounts this proxy already
    # approved for that container. Hermes uses it to tidy file ownership.
    for source in host.get("VolumesFrom") or []:
        if not re.fullmatch(rf"{_ID}(:(ro|rw))?", str(source)):
            raise Refused(f"VolumesFrom {source!r} is not allowed")

    for bind in host.get("Binds") or []:
        if not _host_path_ok(str(bind).split(":", 1)[0]):
            raise Refused(f"bind mount {bind!r} is outside {DATA_ROOT}")
    for mount in host.get("Mounts") or []:
        kind = (mount or {}).get("Type")
        if kind == "tmpfs":
            continue
        if kind != "bind" or not _host_path_ok(mount.get("Source")):
            raise Refused(f"mount {mount!r} is not allowed")
        if _truthy((mount.get("BindOptions") or {}).get("Propagation")):
            raise Refused("mount propagation is not allowed")

    networking = (body.get("NetworkingConfig") or {}).get("EndpointsConfig") or {}
    if any(name not in ALLOWED_NETWORK_MODES for name in networking):
        raise Refused("attaching to a named network is not allowed")


def check_exec(body: dict) -> None:
    if _truthy(body.get("Privileged")):
        raise Refused("a privileged exec is not allowed")


def check_pull(query: str) -> None:
    # Pull only: `fromSrc` would import an arbitrary tarball as an image.
    if re.search(r"(^|&)fromSrc=", query):
        raise Refused("image import is not allowed")


# --- HTTP plumbing ----------------------------------------------------------


def read_head(conn: socket.socket) -> tuple[bytes, bytes]:
    """Return (head including the blank line, any bytes read past it)."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        if len(buf) > MAX_HEAD:
            raise Refused("request head too large")
        chunk = conn.recv(8192)
        if not chunk:
            raise ConnectionError("client closed")
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    return head, rest


def parse_head(head: bytes) -> tuple[str, str, str, list[tuple[str, str]]]:
    try:
        lines = head.decode("iso-8859-1").split("\r\n")
        method, target, proto = lines[0].split(" ")
    except ValueError:
        raise Refused("malformed request line") from None
    if proto not in ("HTTP/1.1", "HTTP/1.0") or not target.startswith("/"):
        raise Refused("unsupported request")
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not name or name != name.strip() or line[:1] in " \t":
            raise Refused("malformed header")
        headers.append((name, value.strip()))
    return method, target, proto, headers


def respond(conn: socket.socket, status: str, message: str) -> None:
    body = json.dumps({"message": f"sandbox-guard: {message}"}).encode()
    conn.sendall(
        f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
    )


def pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while chunk := src.recv(65536):
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(conn: socket.socket) -> None:
    upstream = None
    try:
        head, rest = read_head(conn)
        method, target, proto, headers = parse_head(head)
        path, _, query = target.partition("?")
        path = _VERSION.sub("", path)
        if "%" in path or "//" in path or ".." in path:
            raise Refused(f"path {path!r} is not allowed")

        action = next((a for m, rx, a in ROUTES if m == method and rx.match(path)), None)
        if action is None:
            raise Refused(f"{method} {path} is not allowed")

        names = [n.lower() for n, _ in headers]
        if names.count("content-length") > 1 or names.count("transfer-encoding") > 1:
            raise Refused("duplicate framing headers")
        chunked = "transfer-encoding" in names
        if chunked and "content-length" in names:
            raise Refused("conflicting framing headers")

        if action == "pull":
            check_pull(query)
        elif action in ("create", "exec"):
            if chunked:
                raise Refused("this request must carry Content-Length")
            length = int(dict((n.lower(), v) for n, v in headers).get("content-length", "0") or 0)
            if not 0 <= length <= MAX_BODY:
                raise Refused("request body too large")
            while len(rest) < length:
                chunk = conn.recv(65536)
                if not chunk:
                    raise ConnectionError("client closed mid-body")
                rest += chunk
            if len(rest) != length:
                raise Refused("unexpected bytes after the request body")
            try:
                body = json.loads(rest or b"{}")
            except ValueError:
                raise Refused("request body is not JSON") from None
            if not isinstance(body, dict):
                raise Refused("request body must be a JSON object")
            (check_create if action == "create" else check_exec)(body)

        # One request per upstream connection, unless this is a protocol
        # upgrade (docker exec / attach), after which the stream is raw bytes.
        upgrade = any(n.lower() == "upgrade" for n, _ in headers)
        kept = [(n, v) for n, v in headers if n.lower() != "connection"]
        kept.append(("Connection", "Upgrade" if upgrade else "close"))
        out = f"{method} {target} {proto}\r\n" + "".join(f"{n}: {v}\r\n" for n, v in kept) + "\r\n"

        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.connect(UPSTREAM)
        upstream.sendall(out.encode("iso-8859-1") + rest)
        t = threading.Thread(target=pump, args=(conn, upstream), daemon=True)
        t.start()
        pump(upstream, conn)
        t.join(timeout=5)
    except Refused as exc:
        log(f"REFUSED {exc}")
        try:
            respond(conn, "403 Forbidden", str(exc))
        except OSError:
            pass
    except (ConnectionError, OSError, ValueError) as exc:
        if not isinstance(exc, ConnectionError):
            log(f"error: {exc!r}")
    finally:
        for s in (conn, upstream):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass


def main() -> None:
    if os.path.exists(LISTEN) or os.path.islink(LISTEN):
        os.unlink(LISTEN)
    os.umask(0o117)  # socket is rw for owner and group only
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(LISTEN)
    os.chmod(LISTEN, 0o660)
    server.listen(128)
    log(f"listening on {LISTEN}, forwarding allowed calls to {UPSTREAM}")
    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
