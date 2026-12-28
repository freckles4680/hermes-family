# Runs in the gateway as `hermes`, once (scripts/family.py, check_doors). Prints one JSON line: whether each member can
# sign in and lands on their own bot, and whether the bots accept each other's messages.
import http.client, json, sys, time
from urllib.parse import urlencode

ASK = json.load(sys.stdin)            # passwords and tokens arrive here, never in argv, and are never printed
DOOR, A2A = 9121, ASK["a2a_port"]     # inside the container; WEBAPP_PORT only changes the one outside
UNTIL = time.monotonic() + ASK["wait"]
APPLY = "run ./family apply"


class Bad(Exception):
    pass


def call(port, method, path, headers=None, body=None, down=""):
    # (status, headers, body). While something is still starting (nothing listens, 502, 503) it asks again, until UNTIL.
    while True:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            r = conn.getresponse()
            got = r.status, r.headers, r.read()
        except (OSError, http.client.HTTPException) as exc:
            got = None
            why = "no answer in 15 s" if isinstance(exc, TimeoutError) else (getattr(exc, "strerror", None) or type(exc).__name__)
        finally:
            conn.close()
        if got and got[0] not in (502, 503):
            return got
        if time.monotonic() >= UNTIL:
            if got:
                return got
            raise Bad(f"{down} (port {port}: {why})")
        time.sleep(1)


def as_json(body):
    try:
        doc = json.loads(body)
        return doc if isinstance(doc, dict) else {}
    except ValueError:
        return {}


def door(method, path, headers=None, body=None):
    return call(DOOR, method, path, headers, body, "the family Webapp door is not answering: see `docker compose logs door`")


def door_guarded():
    status, _, body = door("GET", "/_family/login")
    if status in (502, 503):
        raise Bad("the door is up but its sign-in page is not: see `docker compose logs door-auth`")
    if status != 200:
        raise Bad(f"the sign-in page answered HTTP {status}")
    status, _, body = door("GET", "/api/profiles")
    if status != 401 or b"/_family/login" not in body:
        raise Bad(f"the door did not ask for a sign-in (HTTP {status} without a cookie)")
    return "asks for a sign-in"


def sign_in(member):
    name, password = member["name"], member.get("password")
    if not password:
        raise Bad(f"no password in .env: {APPLY}")
    status, headers, _ = door("POST", "/_family/login", {"Content-Type": "application/x-www-form-urlencoded"},
                              urlencode({"username": name, "password": password}))
    cookie = (headers.get("Set-Cookie") or "").split(";")[0]
    if status == 401:
        raise Bad(f"the door refuses the name and password in .env: {APPLY}")
    if status == 429:
        raise Bad("too many failed sign-ins for this name: try again in 5 minutes")
    if status in (502, 503):
        raise Bad("the door is up but its sign-in page is not: see `docker compose logs door-auth`")
    if status != 303 or not cookie.startswith("family_session="):
        raise Bad(f"signing in answered HTTP {status} without a session")
    status, headers, _ = door("GET", "/", {"Cookie": cookie, "Accept": "text/html"})
    if status != 302 or headers.get("Location") != f"/?profile={name}":
        raise Bad(f"signed in, but does not land on their own bot (HTTP {status}, to {headers.get('Location') or 'nowhere'})")
    status, _, body = door("GET", "/api/profiles", {"Cookie": cookie})
    if status in (502, 503):
        raise Bad("signed in, but the Hermes Webapp behind the door is not answering: see `docker compose logs gateway`")
    if status == 401 and b"/_family/login" not in body:
        raise Bad(f"signed in, but the Hermes Webapp does not accept the door's own token (WEBAPP_DOOR_TOKEN): {APPLY}")
    if status != 200:
        raise Bad(f"signed in, but the Hermes Webapp answered HTTP {status}")
    if name not in [p.get("name") for p in as_json(body).get("profiles") or []]:
        raise Bad(f"signed in, but the Hermes Webapp has no bot called {name}: {APPLY}")
    return "signs in and lands on their own bot"


def reach(target, sender):
    # No message is sent: `tasks/get` asks about a task that does not exist, which needs a good token but starts nothing.
    name, token = target["name"], sender.get("token")
    if not token:
        raise Bad(f"no BOT_TOKEN for {sender['name']} in .env: {APPLY}")
    base = "" if name == "hub" else "/" + name
    profile = target["profile"]
    down = "the bots' message listener is not answering: see `docker compose logs gateway`"
    refused = f"refuses {sender['name']}'s token: {APPLY}"

    def ask(bearer):
        return call(A2A, "POST", base + "/", {"Content-Type": "application/json", "Authorization": "Bearer " + bearer},
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "family-check"}}), down)

    # An unknown bot's POST would quietly go to the hub; only this page says whose address it is (404 for nobody's).
    status, _, body = call(A2A, "GET", base + "/health", {"Authorization": "Bearer " + token}, None, down)
    if status == 404:
        raise Bad(f"the listener is up but does not know this bot: {APPLY}")
    if status != 200:
        raise Bad(f"the listener answered HTTP {status}")
    served = as_json(body).get("served_agents")
    if served is None:
        raise Bad(refused)
    if not any(a.get("profile") == profile and a.get("slug") == (name if base else "default") for a in served):
        raise Bad(f"the listener sends this bot's messages to another profile: {APPLY}")
    status, _, body = ask(token)
    if status == 401:
        raise Bad(refused)
    if status == 403:
        raise Bad(f"does not trust {sender['name']} (A2A_TRUSTED_PEERS)")
    if status == 429:
        raise Bad("too many messages in the last minute: try again")
    if status != 200 or (as_json(body).get("error") or {}).get("code") != -32001:      # -32001: no such task
        raise Bad(f"unexpected answer (HTTP {status})")
    if ask("not-a-real-token")[0] != 401:
        raise Bad("accepts a wrong token")
    return f"takes messages from {sender['name']}"


def too_new(bots):
    # Made in the Webapp since the last `apply`: the listener doesn't know them yet, nor their tokens.
    hub = next(b["token"] for b in bots if b["name"] == "hub")
    try:
        body = call(A2A, "GET", "/health", {"Authorization": f"Bearer {hub}"}, None, "")[2]
        served = [a.get("profile") for a in as_json(body).get("served_agents") or []]
    except Bad:
        served = []
    return [b["name"] for b in bots if served and b["extra"] and b["profile"] not in served]


def attempt(check, *args):
    try:
        return {"ok": True, "say": check(*args)}
    except Bad as exc:
        return {"ok": False, "say": str(exc)}
    except Exception as exc:          # the type only: a message could quote a secret
        return {"ok": False, "say": f"the check itself failed ({type(exc).__name__})"}


new = too_new(ASK["bots"])
bots = [b for b in ASK["bots"] if b["name"] not in new]
out = {"door": attempt(door_guarded), "members": {}, "bots": {}, "new": new}
for m in ASK["members"]:
    out["members"][m["name"]] = attempt(sign_in, m) if out["door"]["ok"] else dict(out["door"])
for i, bot in enumerate(bots):        # each bot is reached with the next one's token, so every token is used once
    out["bots"][bot["name"]] = attempt(reach, bot, bots[(i + 1) % len(bots)])
print(json.dumps(out))
