# Runs in an account's container as `hermes` (scripts/accounts.py, check_borders). stdin: {"name", "password": the account's
# login, "closed": ["ADDRESS:PORT", ...], the places that its firewall must keep it away from ("machine" is the machine this
# container runs on), "open": [...], those that were opened for it}. Prints one JSON line: {"sign_in": "ok" or what is wrong,
# "reached": [closed places it got through to], "silent": [open ones that don't answer]}.
import errno, json, socket, struct, sys, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor

want = json.load(sys.stdin)


def ask(path, data=None, cookie=""):
    request = urllib.request.Request("http://127.0.0.1:9120" + path, json.dumps(data).encode() if data else None,
                                     {"Content-Type": "application/json", "Cookie": cookie})
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            return answer.status, json.load(answer), "; ".join(c.partition(";")[0] for c in answer.headers.get_all("Set-Cookie") or [])
    except urllib.error.HTTPError as e:
        return e.code, {}, ""


def sign_in():
    if (code := ask("/api/config")[0]) != 401:
        return f"the Webapp opens without a password (it answered {code})"
    login = {"provider": "basic", "username": want["name"]}
    codes = [ask("/auth/password-login", {**login, "password": "not-" + want["password"]})[0]]
    code, _, cookie = ask("/auth/password-login", {**login, "password": want["password"]})
    if 429 in (*codes, code):
        return "too many sign-ins in a short time; run this again in a minute"
    if codes != [401]:
        return f"a wrong password was not refused (it answered {codes[0]})"
    if code != 200 or ask("/api/config", cookie=cookie)[0] != 200:
        return f"the password in .env does not work (it answered {code}). Was it changed there? Then it counts after `apply`"
    return "ok"


def machine():
    with open("/proc/net/route") as f:
        gateway = next(line.split()[2] for line in f if line.split()[1] == "00000000")
    return socket.inet_ntoa(struct.pack("<L", int(gateway, 16)))


def reached(place):
    """The firewall refuses at once. A connection, a refusal by whoever is there and also silence mean: it let this out."""
    host, _, port = place.rpartition(":")
    began = time.monotonic()
    try:
        socket.create_connection((machine() if host == "machine" else host, int(port)), timeout=4).close()
    except OSError as e:
        return e.errno not in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EPERM, errno.EACCES) or time.monotonic() - began > 2
    return True


def answers(place):
    host, _, port = place.rpartition(":")
    try:
        socket.create_connection((host, int(port)), timeout=5).close()
        return True
    except (OSError, UnicodeError):
        return False


with ThreadPoolExecutor(16) as pool:
    open_ones = [place for place, open_ in zip(want["closed"], pool.map(reached, want["closed"])) if open_]
    silent = [place for place, there in zip(want["open"], pool.map(answers, want["open"])) if not there]
try:
    signed_in = sign_in()
except (OSError, ValueError) as e:
    signed_in = f"the Webapp gives no answer ({e})"
print(json.dumps({"sign_in": signed_in, "reached": open_ones, "silent": silent}))
