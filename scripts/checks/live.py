# Runs in the gateway as `hermes`, once, HERMES_HOME=/opt/data (scripts/family.py, check_autonomy). Prints one JSON
# line: which messaging apps, Routines and chat timers are really on, for each bot. Changes nothing.
import contextlib, glob, json, logging, os, re, sqlite3, sys, urllib.request
logging.disable(logging.CRITICAL)
result, sys.stdout = sys.stdout, sys.stderr      # Hermes prints its own notices (a broken config.yaml, say)
ROOT = "/opt/data"
HELD = "this copy is not live yet"                                  # as in compose.hold.yaml
SIGN_IN = re.compile(r'"refresh_?token"\s*:\s*"[^"]', re.I)          # this too
INTERNAL = {"api_server", "a2a", "local"}
# Platforms that take a lock file named after their account while they run: (lock name, the setting that holds the account)
LOCKS = {"signal": ("signal-phone", "account"), "telegram": ("telegram-bot-token", None), "discord": ("discord-bot-token", None)}


def load(path, default):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def start_time(pid):
    try:
        return int(open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError, TypeError):
        return None


def signal_answers(url):
    try:                                  # the lock stays when the Signal service dies later, so ask the service too
        return urllib.request.urlopen(f"{str(url).rstrip('/')}/api/v1/check", timeout=5).status == 200
    except (OSError, ValueError):
        return False


def routines(home):
    path = f"{home}/cron/jobs.json"
    if not os.path.exists(path):
        return {"on": 0, "held": 0, "paused": 0}
    try:                                  # a broken file must not look like "no Routines"
        data = json.load(open(path, encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        return {"error": type(e).__name__}
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    jobs = list(jobs.values()) if isinstance(jobs, dict) else jobs
    out = {"on": 0, "held": 0, "paused": 0}
    for j in jobs:
        if j.get("state") == "completed":
            continue
        off = j.get("state") == "paused" or not j.get("enabled", True)
        out["on" if not off else "held" if str(j.get("paused_reason")).startswith(HELD) else "paused"] += 1
    return out


def signed_in(path):
    """The model providers with a web sign-in in this auth.json."""
    auth = load(path, {})
    return {name for part in ("providers", "credential_pool") for name, state in (auth.get(part) or {}).items()
            if SIGN_IN.search(json.dumps(state))}


def set_aside(home):
    """The web sign-ins that compose.hold.yaml keeps from being used here: (model providers, MCP servers)."""
    kept = f"{home}/family-hold"
    models = signed_in(f"{kept}/auth.json") | {provider for provider, file in (
        ("anthropic", ".anthropic_oauth.json"), ("nous", "shared/nous_auth.json")) if os.path.exists(f"{kept}/{file}")}
    return (models - signed_in(f"{home}/auth.json"),        # unless someone signed in again on this copy
            {os.path.basename(p).partition(".")[0] for p in glob.glob(f"{glob.escape(kept)}/mcp-tokens/*.json")})


def timers(home):
    if not os.path.exists(f"{home}/state.db"):
        return {"loops": 0, "heartbeats": 0}
    out = {}
    try:
        with contextlib.closing(sqlite3.connect(f"file:{home}/state.db?mode=ro", uri=True, timeout=5)) as db:
            for name, prefix in (("loops", "loop:"), ("heartbeats", "heartbeat:")):
                rows = [json.loads(v or "{}") for (v,) in db.execute(
                    "SELECT value FROM state_meta WHERE key >= ? AND key < ?", (prefix, prefix[:-1] + ";"))]
                out[name] = sum(r.get("status", "active") == "active" for r in rows)
    except (sqlite3.Error, ValueError) as e:
        out["error"] = type(e).__name__
    return out


state = load(f"{ROOT}/gateway_state.json", {})
pid = state.get("pid")
born = start_time(pid)
alive = born is not None and born == state.get("start_time")       # a restored or old file names a dead process
mine = lambda r: alive and r.get("pid", r.get("writer_pid")) == pid and r.get("start_time", r.get("writer_start_time")) == born
# Hermes already says "running" while the apps of the bots other than the first one are still connecting
coming = alive and (state.get("gateway_state") == "starting"
                    or float(open("/proc/uptime").read().split()[0]) - born / os.sysconf("SC_CLK_TCK") < 60)

from gateway.status import _get_lock_dir, _scope_hash
from agent.runtime_scope import bind_profile_scope
from agent.secret_scope import set_multiplex_active
from gateway.config import load_gateway_config
from gateway.run_platform_reconcile import load_platform_config_strict
from hermes_cli.config import load_config
set_multiplex_active(True)

locks = {os.path.basename(p)[:-5] for p in glob.glob(f"{_get_lock_dir()}/*.lock") if mine(load(p, {}))}
# A deleted bot can leave a folder behind that has none of these, as in Hermes' named_profile_has_identity().
OF_A_BOT = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")
homes = {"default": ROOT, **{os.path.basename(p): p for p in sorted(glob.glob(f"{ROOT}/profiles/*"))
                             if any(os.path.lexists(f"{p}/{f}") for f in OF_A_BOT)}}
seen, bots = set(), {}
hub_models, _ = set_aside(ROOT)
for name, home in homes.items():
    models, servers = set_aside(home)
    bot = bots[name] = {"messaging": {}, "routines": routines(home), "set_aside": sorted(models | servers), **timers(home)}
    if models | hub_models:               # a bot without a sign-in of its own uses the hub's
        try:
            with bind_profile_scope(home):
                provider = (load_config().get("model") or {}).get("provider") or "auto"
        except Exception:
            provider = "auto"
        if provider == "auto":
            provider = next((p for h in (home, ROOT) if (p := load(f"{h}/family-hold/auth.json", {}).get("active_provider"))), "")
        bot["model_set_aside"] = provider in models | hub_models
    published = {k.rpartition(":")[2]: v for k, v in state.get("platforms", {}).items()
                 if (k.rpartition(":")[0] or "default") == name and mine(v)}
    try:
        with bind_profile_scope(home):
            wanted = {p.value: c for p, c in load_gateway_config().platforms.items() if c.enabled}
    except Exception as e:
        wanted, bot["error"] = {}, type(e).__name__
    try:                                  # with a broken config.yaml Hermes also drops our managed settings
        with bind_profile_scope(home):
            load_platform_config_strict()
    except Exception:
        bot["error"] = "config.yaml is broken"
    for p in sorted(({*wanted} | {k for k, v in published.items() if v.get("state") != "disabled"}) - INTERNAL):
        now = published.get(p, {})
        s = now.get("state")
        if p in LOCKS and p in wanted:    # Signal publishes nothing while it is connected; its lock file says it
            scope, key = LOCKS[p]
            account = wanted[p].extra.get(key) if key else wanted[p].token
            lock = f"{scope}-{_scope_hash(str(account))}"
            held = lock in locks
            seen |= {lock} & locks
            if p == "signal" and alive and s not in ("fatal", "disabled"):
                s = ("connected" if held and signal_answers(wanted[p].extra.get("http_url"))
                     else None if coming else "failing")
        waiting = "not running" if not alive else "starting" if coming else "unknown"
        bot["messaging"][p] = s or waiting
        if now.get("error_code"):
            bot["messaging"][p] += f" ({now['error_code']})"
connecting = any(s == "starting" for i in bots.values() for s in i["messaging"].values())
print(json.dumps({"gateway": "not running" if not alive else "starting" if connecting else state.get("gateway_state"),
                  "all_paused": os.path.exists(f"{ROOT}/ESTOP"),     # `hermes pause`: no Routine, timer or chat turn starts
                  "messaging_on": sorted(f"{b}:{p}" for b, i in bots.items() for p in i["messaging"]),
                  "stray_locks": sorted(l.rsplit("-", 1)[0] for l in locks - seen if not l.startswith("host-")),
                  "routines_on": sum(b["routines"].get("on", 0) for b in bots.values()),
                  "timers_on": sum(b.get("loops", 0) + b.get("heartbeats", 0) for b in bots.values()),
                  "bots": bots}), file=result)
