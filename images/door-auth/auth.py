"""Sign-in for the family doors: a login page and a signed session cookie.

Caddy asks GET /verify for every request (forward_auth). A valid cookie gets
200 and the member's name in X-Family-User; anything else is sent to the
sign-in page. Members and their password hashes come from /etc/family/users.json,
written by `family apply`. No dependencies beyond the standard library.

It also answers the Webapp's /api/ui-preferences for signed-in members. Hermes
keeps those preferences (theme, classic or new look, "show all profiles", ...)
in one store shared by every browser; here each member gets their own, so one
person's choices don't change what the others see when they sign in.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

USERS_FILE = os.environ.get("USERS_FILE", "/etc/family/users.json")
PREFS_DIR = os.environ.get("PREFS_DIR", "/var/lib/family-prefs")
STACK_ID = os.environ.get("STACK_ID", "")   # tells this family's stack from a copy on another machine
ON_HOLD = bool(os.environ.get("ON_HOLD"))   # a copy that is not live (compose.hold.yaml)
LISTEN = ("127.0.0.1", int(os.environ.get("AUTH_PORT", "9100")))
COOKIE = "family_session"
MAX_FAILURES, LOCK_SECONDS = 8, 300      # per login name, then a pause

_lock = threading.Lock()
_cache: dict = {"mtime": None, "data": {"users": {}, "secret": "", "days": 30}}
_failures: dict[str, list[float]] = {}


def config() -> dict:
    try:
        mtime = os.stat(USERS_FILE).st_mtime_ns
    except OSError:
        return _cache["data"]
    with _lock:
        if mtime != _cache["mtime"]:
            try:
                with open(USERS_FILE, encoding="utf-8") as f:
                    _cache.update(mtime=mtime, data=json.load(f))
            except (OSError, ValueError):
                pass
        return _cache["data"]


def check_password(stored: str, password: str) -> bool:
    try:
        scheme, rounds, salt, digest = stored.split("$")
        if scheme != "pbkdf2-sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(rounds))
        return hmac.compare_digest(got, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


def _key(cfg: dict, user: str) -> bytes:
    # Bound to the member's password hash: changing a password ends their sessions.
    return hmac.new(cfg["secret"].encode(), f"{user}\0{cfg['users'][user]}".encode(), hashlib.sha256).digest()


def make_session(cfg: dict, user: str) -> tuple[str, int]:
    lifetime = int(cfg.get("days", 30)) * 86400
    body = f"{user}|{int(time.time()) + lifetime}|{secrets.token_urlsafe(8)}"
    sig = hmac.new(_key(cfg, user), body.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(body.encode()).decode() + "." + sig, lifetime


def session_user(cfg: dict, cookie_header: str | None) -> str | None:
    try:
        token = SimpleCookie(cookie_header or "")[COOKIE].value
        raw, sig = token.rsplit(".", 1)
        body = base64.urlsafe_b64decode(raw.encode()).decode()
        user, expires, _ = body.split("|")
        if user not in cfg["users"] or int(expires) < time.time():
            return None
        good = hmac.new(_key(cfg, user), body.encode(), hashlib.sha256).hexdigest()
        return user if hmac.compare_digest(sig, good) else None
    except Exception:
        return None


def locked(user: str) -> bool:
    now = time.time()
    with _lock:
        recent = [t for t in _failures.get(user, []) if now - t < LOCK_SECONDS]
        _failures[user] = recent
        return len(recent) >= MAX_FAILURES


def note_failure(user: str) -> None:
    with _lock:
        if len(_failures) > 10000:
            _failures.clear()
        _failures.setdefault(user, []).append(time.time())


# --- per-member Webapp preferences -------------------------------------------
# The same document Hermes serves at /api/ui-preferences (hermes_cli/ui_preferences.py):
# {"exists", "revision", "values", "generation"}; PATCH {"values": {key: str|null}, "seed": bool}.
PREF_PREFIXES = ("hermes.desktop.", "hermes-desktop-", "hermes-onboarding-")
# A member starts in their own profile (classic look, not the every-profile view).
# The redesigned look of Hermes 1.0 always lists every bot's chats; each member
# can switch to it for themselves in Settings.
PREF_DEFAULTS = {"hermes.desktop.showAllProfiles": "false", "hermes.desktop.agentShell.v1": "false"}
MAX_PREF_KEYS, MAX_PREF_VALUE, MAX_PREF_TOTAL = 512, 256 * 1024, 2 * 1024 * 1024


def _prefs_path(user: str) -> str:
    return os.path.join(PREFS_DIR, hashlib.sha256(user.encode()).hexdigest()[:32] + ".json")


def read_prefs(user: str) -> dict:
    """The member's store, created with the defaults on first use (so a browser's first
    contact, which only adds keys the store lacks, can't bring back a shared choice)."""
    path = _prefs_path(user)
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        values = {k: v for k, v in doc.get("values", {}).items() if isinstance(v, str)}
        return {"exists": True, "revision": int(doc.get("revision", 1)), "values": values,
                "generation": str(doc.get("generation") or "family")}
    except (OSError, ValueError, AttributeError):
        return write_prefs(user, {"revision": 0, "values": dict(PREF_DEFAULTS), "generation": secrets.token_hex(8)})


def write_prefs(user: str, doc: dict) -> dict:
    doc = {"exists": True, "revision": doc["revision"] + 1, "values": doc["values"], "generation": doc["generation"]}
    os.makedirs(PREFS_DIR, exist_ok=True)
    tmp = _prefs_path(user) + f".{secrets.token_hex(4)}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump({"version": 1, **{k: doc[k] for k in ("generation", "revision", "values")}}, f)
    os.replace(tmp, _prefs_path(user))
    return doc


def patch_prefs(user: str, body: dict) -> dict:
    changes = body.get("values") or {}
    if not isinstance(changes, dict):
        raise ValueError("values must be an object")
    for key, value in changes.items():
        if not (isinstance(key, str) and key.startswith(PREF_PREFIXES) and len(key) <= 256):
            raise ValueError(f"unsupported key {key!r}")
        if value is not None and (not isinstance(value, str) or len(value) > MAX_PREF_VALUE):
            raise ValueError(f"unsupported value for {key}")
    with _lock:
        doc = read_prefs(user)
        values = dict(doc["values"])
        for key, value in changes.items():
            if body.get("seed"):        # first contact: only fill what the store lacks
                if value is not None and key not in values:
                    values[key] = value
            elif value is None:
                values.pop(key, None)
            else:
                values[key] = value
        if values == doc["values"]:
            return doc
        if len(values) > MAX_PREF_KEYS or sum(len(k) + len(v) for k, v in values.items()) > MAX_PREF_TOTAL:
            raise ValueError("preferences store is full")
        return write_prefs(user, {**doc, "values": values})


def safe_next(target: str | None) -> str:
    target = target or "/"
    if not target.startswith("/") or target.startswith("//") or "\\" in target or target.startswith("/_family/"):
        return "/"
    return target


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>Sign in</title>
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;font:16px system-ui,sans-serif;background:#111;color:#eee}
form{width:min(22rem,86vw);display:grid;gap:.9rem}
h1{font-size:1.3rem;margin:0 0 .3rem}
label{display:grid;gap:.3rem;font-size:.9rem}
input{font:inherit;padding:.7rem .8rem;border-radius:.6rem;border:1px solid #555;background:#1c1c1c;color:inherit}
button{font:inherit;padding:.75rem;border:0;border-radius:.6rem;background:#4a6cf7;color:#fff;font-weight:600}
p{margin:0;color:#f88;font-size:.9rem;min-height:1.2em}
.hold{color:inherit;background:#5a430c;border-radius:.6rem;padding:.7rem .8rem;line-height:1.4}
@media (prefers-color-scheme:light){body{background:#f6f6f6;color:#111}input{background:#fff;border-color:#bbb}.hold{background:#ffe9b0}}
</style></head><body>
<form method="post" action="/_family/login">
<h1>Sign in</h1>
%(notice)s<p role="alert">%(error)s</p>
<label>Name<input name="username" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck="false" required autofocus value="%(username)s"></label>
<label>Password<input name="password" type="password" autocomplete="current-password" required></label>
<input type="hidden" name="next" value="%(next)s">
<input type="hidden" name="secure" id="secure" value="">
<button>Sign in</button>
</form>
<script>document.getElementById("secure").value = location.protocol === "https:" ? "1" : "";</script>
</body></html>"""


HOLD_NOTICE = """<p class="hold">This copy of Hermes is not live yet. Anything you write here may be deleted.</p>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "family-door"

    def log_message(self, *_):
        pass

    def reply(self, status: int, body: str = "", headers: dict | None = None, content_type: str = "text/plain; charset=utf-8"):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def page(self, status: int, error: str = "", username: str = "", target: str = "/"):
        self.reply(status, PAGE % {"error": html.escape(error), "username": html.escape(username, quote=True),
                                   "notice": HOLD_NOTICE if ON_HOLD else "",
                                   "next": html.escape(target, quote=True)}, content_type="text/html; charset=utf-8")

    def prefs(self, method: str):
        user = session_user(config(), self.headers.get("Cookie"))
        if not user:
            return self.reply(401, '{"detail": "sign in first"}', content_type="application/json")
        try:
            if method == "GET":
                with _lock:
                    doc = read_prefs(user)
            else:
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_PREF_TOTAL + 65536:
                    raise ValueError("request too large")
                doc = patch_prefs(user, json.loads(self.rfile.read(length) or b"{}"))
        except ValueError as exc:
            return self.reply(400, json.dumps({"detail": str(exc)}), content_type="application/json")
        except OSError:
            return self.reply(503, '{"detail": "preferences store unavailable"}', content_type="application/json")
        self.reply(200, json.dumps(doc), content_type="application/json")

    def do_PATCH(self):
        if urlsplit(self.path).path == "/api/ui-preferences":
            return self.prefs("PATCH")
        self.reply(404, "not found")

    def do_GET(self):
        cfg, url = config(), urlsplit(self.path)
        if url.path == "/api/ui-preferences":
            return self.prefs("GET")
        if url.path == "/verify":
            user = session_user(cfg, self.headers.get("Cookie"))
            if user:
                return self.reply(200, headers={"X-Family-User": user})
            wanted = self.headers.get("X-Forwarded-Uri", "/")
            page_load = (self.headers.get("X-Forwarded-Method", "GET") == "GET"
                         and "text/html" in self.headers.get("Accept", "")
                         and self.headers.get("Upgrade", "").lower() != "websocket")
            if page_load:
                return self.reply(302, headers={"Location": "/_family/login?next=" + quote(safe_next(wanted), safe="")})
            return self.reply(401, "Sign in at /_family/login")
        if url.path == "/_family/login":
            target = safe_next(parse_qs(url.query).get("next", ["/"])[0])
            if session_user(cfg, self.headers.get("Cookie")):
                return self.reply(303, headers={"Location": target})
            return self.page(200, target=target)
        if url.path == "/_family/id" and STACK_ID:
            return self.reply(200, STACK_ID)
        if url.path == "/_family/logout":
            return self.reply(303, headers={"Location": "/_family/login",
                                            "Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"})
        self.reply(404, "not found")

    def do_POST(self):
        cfg = config()
        if urlsplit(self.path).path != "/_family/login":
            return self.reply(404, "not found")
        length = min(int(self.headers.get("Content-Length") or 0), 8192)
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        field = lambda name: form.get(name, [""])[0]
        user, target = field("username").strip().lower(), safe_next(field("next"))
        if locked(user):
            return self.page(429, "Too many attempts. Try again in a few minutes.", user, target)
        stored = cfg["users"].get(user)
        # Hash even for an unknown name, so a wrong name and a wrong password take the same time.
        ok = check_password(stored or cfg.get("dummy", ""), field("password")) and stored is not None
        if not ok:
            note_failure(user)
            time.sleep(0.5)
            return self.page(401, "That name and password do not match.", user, target)
        token, lifetime = make_session(cfg, user)
        cookie = f"{COOKIE}={token}; Path=/; Max-Age={lifetime}; HttpOnly; SameSite=Lax"
        if field("secure"):
            cookie += "; Secure"
        self.reply(303, headers={"Location": target, "Set-Cookie": cookie})


if __name__ == "__main__":
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer(LISTEN, Handler).serve_forever()
