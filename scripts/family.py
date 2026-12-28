#!/usr/bin/env python3
r"""Build and maintain the hermes-family deployment from family.toml.

    ./family init       ask who is in the family; write family.toml and .env
    ./family apply      start the stack and (re)apply family.toml
    ./family status     show services, profiles and addresses
    ./family logins     print every login and password
    ./family update     pull newer official images, then apply
                        (--sandboxes: also move every bot's sandbox onto the new sandbox image)
    ./family context    re-pin MODEL_CONTEXT_LENGTH for every profile (quick)
    ./family backup     save everything to one file in backups/
                        (--final: the last backup before moving; leaves this machine stopped)
    ./family restore F  bring a backup back, here or on a new machine (move.sh does it all in one go)
    ./family check      go through every moving part and say what works
    ./family go-live    turn Signal and Routines on after a move

Start it through the launchers (`./family`, or `.\family.ps1` in PowerShell):
they find a Python 3.11+ on this machine or run this file in a container.
Standard library only; needs Docker with the Compose plugin.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import getpass
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import signal as signals
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

try:
    import tomllib
except ModuleNotFoundError:  # Python older than 3.11
    sys.exit("This script needs Python 3.11 or newer. Run it through the launcher instead, which\n"
             "uses a container when this machine's Python is too old:\n"
             "    ./family init          (Linux, macOS)\n"
             "    .\\family.ps1 init      (Windows PowerShell)")
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
FAMILY_FILE = ROOT / "family.toml"
SANDBOX_IMAGE = "nousresearch/hermes-sandbox:desktop"
CHROME = ROOT / "scripts" / "chrome"  # Google Chrome for the bots' Screens
PASTE = ROOT / "scripts" / "webapp" / "paste-into-screen.js"
NEW_BOTS = ROOT / "scripts" / "new_bots.py"  # bots that people make in the Webapp
A2A_PORT = 9900
FIRST_DASHBOARD_PORT = 9201
CMD = os.environ.get("FAMILY_CMD", "python scripts/family.py")  # how the user started us, for hints
# After move.sh they are in another folder. (Not on Windows: PowerShell 5 has no `&&`.)
CD = "" if os.name == "nt" or str(ROOT) == "/work" else f"cd {shlex.quote(str(ROOT))} && "
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
RESERVED = {"default", "hub", "admin", "hermes"}
# scripts/accounts.py uses the functions below for one account at a time. It puts here what that account has instead of
# the values in .env: its Compose project and files, its port, its password... Empty for the family's own stack.
ACCOUNT: dict[str, str] = {}
PROGRAM = "family"  # or "accounts"
# With these, each build of an unchanged image gets a new ID, and `apply` would replace sandbox-host every time.
os.environ.setdefault("BUILDX_NO_DEFAULT_ATTESTATIONS", "1")


# --- small helpers ----------------------------------------------------------


def plain(msg: str) -> str:
    """Without what a terminal obeys: names that a bot or a stranger chose get printed as well. (chunks() starts with a \\r.)"""
    return re.sub(r"(?!\A\r|\r\n)[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]", "?", msg)


def say(msg: str, end: str = "\n") -> None:
    try:
        print(plain(msg), end=end, flush=True)
    except OSError:
        pass  # the terminal went away (a dropped SSH connection); the work goes on


def die(msg: str) -> None:
    sys.exit(f"error: {plain(msg)}")


def docker(*args: str, stdin: bytes | None = None, check: bool = True, quiet: bool = True,
           timeout: int | None = None, answers: bool = False) -> subprocess.CompletedProcess:
    """`answers`: this normally prints something and may run twice. On a very busy machine Docker now and then
    loses all that a command inside a container printed, though it finished well; then it is asked once more."""
    # Without input the command gets none, not the terminal: Compose would offer to delete a volume there.
    given = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    try:
        proc = subprocess.run(
            ["docker", *args], cwd=ROOT, timeout=timeout, start_new_session=uninterrupted.on, **given,
            env={**os.environ, **ACCOUNT},
            stdout=subprocess.PIPE if quiet else None, stderr=subprocess.STDOUT if quiet else None,
        )
    except subprocess.TimeoutExpired:
        proc = subprocess.CompletedProcess(args, 124, b"timed out", b"")
    if answers and proc.returncode == 0 and not proc.stdout:
        return docker(*args, stdin=stdin, check=check, timeout=timeout)
    if check and proc.returncode != 0:
        out = (proc.stdout or b"").decode(errors="replace").strip()
        command = " ".join("<script>" if "\n" in arg else arg for arg in args)
        die(without_secrets(f"`docker {command}` failed:\n{out}{in_plain_words(out)}"))
    return proc


def in_plain_words(problem: str) -> str:
    """What to do about two errors that Docker buries among its other output."""
    found = re.search(r"([\d.]+|\[[\da-f:]+\]):(\d+)\b.*?(cannot assign requested address|already allocated|already in use)", problem)
    if not found:
        return ""
    address, port, reason = found.groups()
    return "\n\n" + (f"{address} is not an address of this machine now. Correct BIND_IP in .env, then run this again."
                      if reason.startswith("cannot") else
                      f"Port {port} is taken on this machine. Stop what uses it or choose another one in .env, then run this again.")


def without_secrets(message: str) -> str:
    """Error texts get pasted when asking for help, so no key or password from .env may be in them."""
    for key, value in read_env().items():
        if len(value) > 5 and re.search("PASSWORD|SECRET|TOKEN|KEY", key):
            message = message.replace(value, "***")
    return message


def compose(*args: str, **options) -> subprocess.CompletedProcess:
    return docker("compose", *args, **options)


class uninterrupted:
    """`with uninterrupted():` Ctrl-C waits until things have been put back."""
    on = False

    def __enter__(self) -> None:
        self.before, uninterrupted.on = signals.signal(signals.SIGINT, signals.SIG_IGN), True

    def __exit__(self, *_) -> None:
        signals.signal(signals.SIGINT, self.before)
        uninterrupted.on = False


def text(proc: subprocess.CompletedProcess) -> str:
    return (proc.stdout or b"").decode(errors="replace")


def hermes(profile: str, *args: str, check: bool = True) -> str:
    """Run `hermes` inside the gateway as its unprivileged user."""
    scope = [] if profile == "default" else ["-p", profile]
    return text(compose("exec", "-T", "gateway", "hermes", *scope, *args, check=check))


def write_in_gateway(path: str, content: str, *, as_root: bool = False) -> None:
    """`as_root`: files that Hermes itself may read but not change (logins, the doors' routes)."""
    user, lock = ("0", f' && chmod 644 "{path}"') if as_root else ("hermes", "")
    compose("exec", "-T", "-u", user, "gateway", "sh", "-c", f'cat > "{path}"{lock}', stdin=content.encode())


def bot_label(profile: str) -> str:
    return ACCOUNT.get("ACCOUNT", "hub") if profile == "default" else profile


def by_hand(command: str) -> str:
    """A Compose command as the user has to type it."""
    return f"{CMD} compose {ACCOUNT['ACCOUNT']} {command}" if ACCOUNT else f"docker compose {command}"


def env_key(prefix: str, name: str) -> str:
    return f"{prefix}_{name.upper().replace('-', '_')}"


ENV_LINE = re.compile(r"\s*(?:export\s+)?([A-Za-z_][\w.-]*)\s*[=:](.*)")  # what Compose accepts as well


def lines_of(content: str) -> list[str]:
    """The lines of a .env as Compose sees them. For splitlines() a line also ends at ten other characters, and with one of
    those in a value, a bot could add settings of its own."""
    return content.replace("\r\n", "\n").removesuffix("\n").split("\n") if content else []


def env_lines() -> list[str]:
    return lines_of(ENV_FILE.read_text(encoding="utf-8")) if ENV_FILE.exists() else []


def parse_env(lines: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in lines:
        if found := ENV_LINE.match(line):
            value = found[2].strip()
            quoted = re.match(r"""(["'])(.*?)\1""", value)
            values[found[1]] = quoted[2] if quoted else re.split(r"\s#", value)[0].strip()
    return values


def read_env() -> dict[str, str]:
    return {**parse_env(env_lines()), **ACCOUNT}


def write_private(path: Path, content: str) -> None:
    """Replace a file in one step, so it is never half-written. A new one is readable by its owner only."""
    path = path.resolve()
    new = path.with_name(path.name + ".new")
    new.unlink(missing_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as f:
        f.write(content.encode())
        f.flush()
        os.fsync(f.fileno())
    own_like_folder(new)
    os.replace(new, path)


def own_like_folder(path: Path) -> None:
    """Under sudo, a new file still belongs to whoever owns this folder."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        os.chown(path, ROOT.stat().st_uid, ROOT.stat().st_gid)


def one_line(values: dict[str, str | None]) -> None:
    for key, value in values.items():
        if value and value.splitlines() != [value]:
            die(f"the value for {key} has a line break in it, so it can't go into .env")


def append_env(new: dict[str, str], header: str | None = None) -> None:
    one_line(new)
    write_private(ENV_FILE, "\n".join([*env_lines(), *([f"\n# {header}"] if header else []),
                                       *[f"{k}={v}" for k, v in new.items()]]) + "\n")


def set_env(values: dict[str, str | None]) -> None:
    """Set keys in .env where they are now, or at the end; None removes a key."""
    one_line(values)
    left, lines = dict(values), []
    for line in env_lines():
        key = found[1] if (found := ENV_LINE.match(line)) else None
        if key not in values:
            lines.append(line)
        elif left.get(key) is not None:  # a key that is there twice keeps its first place
            lines.append(f"{key}={left.pop(key)}")
    lines += [f"{k}={v}" for k, v in left.items() if v is not None]
    if lines != env_lines():
        write_private(ENV_FILE, "\n".join(lines) + "\n")


DATA_DIR_FILE = "compose.data-dir.yaml"  # all data in one folder, DATA_DIR
HOLD_FILE = "compose.hold.yaml"          # a copy that must not use Signal or run Routines yet
OVERRIDE_FILES = ("compose.override.yaml", "compose.override.yml",
                  "docker-compose.override.yaml", "docker-compose.override.yml")


def compose_files(env: dict[str, str]) -> list[str]:
    """The compose files in use: COMPOSE_FILE from .env, or what Compose loads without it."""
    separator = env.get("COMPOSE_PATH_SEPARATOR") or (";" if os.name == "nt" else ":")
    files = [f.strip() for f in env.get("COMPOSE_FILE", "").split(separator) if f.strip()]
    return files or ["compose.yaml", *[f for f in OVERRIDE_FILES if (ROOT / f).exists()][:1]]


def use_compose_files(files: list[str]) -> None:
    if files == compose_files({}):
        set_env({"COMPOSE_PATH_SEPARATOR": None, "COMPOSE_FILE": None})
    else:  # a comma means the same on every system; Compose's own default differs on Windows
        set_env({"COMPOSE_PATH_SEPARATOR": ",", "COMPOSE_FILE": ",".join(files)})


def held(env: dict[str, str]) -> bool:
    """Whether this copy is kept quiet: no Signal, no other messaging apps, no Routines."""
    return HOLD_FILE in compose_files(env)


BIND_NOTE = """
# Optional: the IP address of this machine that BOTH the family door and the
# admin Webapp listen on, e.g. BIND_IP=192.168.1.50. Left empty, the family
# door listens on every address and the admin Webapp only on this machine.
BIND_IP=
"""

MODEL_NOTE = """
# Optional: one model for the hub and every member, applied by `apply`.
# For a custom (OpenAI-compatible) endpoint fill in all three. Left empty,
# each profile keeps whatever `hermes model` set for it.
MODEL_BASE_URL=
MODEL_NAME=
MODEL_API_KEY=
"""

CONTEXT_NOTE = """
# Optional: pin the context window (in tokens) of the model each profile
# uses, whether set above or inside Hermes. Hermes guesses it from a built-in
# table when it can't tell, and can guess low (any "qwen..." model counts as
# 131072). `auto` asks the model's server during `apply` (vLLM reports its
# --max-model-len); a number is used as given. Re-run `apply` after switching
# a profile to another model so that model is pinned too.
MODEL_CONTEXT_LENGTH=
"""


def ensure_bind_line() -> None:
    for key, note in (("BIND_IP", BIND_NOTE), ("MODEL_BASE_URL", MODEL_NOTE), ("MODEL_CONTEXT_LENGTH", CONTEXT_NOTE)):
        if ENV_FILE.exists() and key not in read_env():
            write_private(ENV_FILE, "\n".join(env_lines()) + "\n" + note)


def addresses(env: dict[str, str]) -> tuple[str, str, str]:
    """(family door URL, family Webapp URL, admin Webapp URL) as the .env binds them."""
    shared = env.get("BIND_IP", "")
    door = env.get("FAMILY_BIND") or shared
    admin = env.get("ADMIN_BIND") or shared
    door_host = door if door and door != "0.0.0.0" else "<this machine>"
    admin_host = admin if admin and admin != "0.0.0.0" else ("<this machine>" if admin else "localhost")
    return (f"http://{door_host}:{env.get('FAMILY_PORT', '8080')}",
            f"http://{door_host}:{env.get('WEBAPP_PORT', '9121')}",
            f"http://{admin_host}:{env.get('ADMIN_PORT', '9120')}")


def load_family(require_members: bool = True) -> dict:
    if not FAMILY_FILE.exists():
        die(f"{FAMILY_FILE} not found")
    family = tomllib.loads(FAMILY_FILE.read_text(encoding="utf-8"))
    members = family.get("member") or []
    names = [m.get("name", "") for m in members]
    for name in names:
        if not NAME_RE.match(name) or name in RESERVED:
            die(f"member name {name!r} must be lowercase letters, digits or hyphens, and not one of {sorted(RESERVED)}")
    if len(set(names)) != len(names):
        die("member names must be unique")
    if require_members and not members:
        die(f"family.toml has no members yet. Run: {CMD} init")
    family["member"] = members
    family["more"] = []  # bots without a sign-in, made in the Webapp: find_more()
    family.setdefault("defaults", {})
    family.setdefault("hub", {})
    return family


# --- the init questions -----------------------------------------------------

PASSWORD_RE = re.compile(r"^[A-Za-z0-9._~!@%^*+=:,/?-]{8,}$")
MEMBERS_NOTE = """# One block per person, written by the `init` command (you can also
# edit by hand). `name` is both the profile name and the login name at the
# family door. Optional per member: soul = \"\"\"...\"\"\" replaces the default
# SOUL.md (the bot's personality and rules). With ./accounts also: messages_from =
# ["wife", ...] says who else may write to this bot over Signal ([]: nobody).
"""


def ask(question: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    return input(f"{question}{hint}: ").strip() or default


def ask_yes(question: str, default: bool) -> bool:
    answer = input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not answer else answer.startswith("y")


def ask_password(who: str) -> str | None:
    """A chosen password, or None to have one generated."""
    while True:
        first = getpass.getpass(f"  Password for {who} (leave blank to generate one): ")
        if not first:
            return None
        if not PASSWORD_RE.match(first):
            say("    Use at least 8 characters: letters, digits and . _ ~ ! @ % ^ * + = : , / ? -")
            continue
        if getpass.getpass("  Repeat it: ") == first:
            return first
        say("    The two entries differ; try again.")


def toml_member(member: dict) -> str:
    block = "[[member]]\n" + "".join(
        f"{key} = {json.dumps(member[key], ensure_ascii=False)}\n"
        for key in ("name", "title", "description") if member.get(key))
    if "messages_from" in member:  # for ./accounts: who else may write to this bot
        block += f"messages_from = {json.dumps(member['messages_from'], ensure_ascii=False)}\n"
    if member.get("soul"):
        soul = member["soul"].strip().replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
        block += f'soul = """\n{soul}\n"""\n'
    return block


def write_members(members: list[dict]) -> None:
    """Rewrite the member blocks, keeping everything above them (defaults, hub) as it is."""
    current = FAMILY_FILE.read_text(encoding="utf-8")
    head = current.split("[[member]]", 1)[0]
    head = head.split("# One block per person", 1)[0].rstrip() + "\n\n"
    FAMILY_FILE.write_text(head + MEMBERS_NOTE + "\n" + "\n".join(toml_member(m) for m in members),
                           encoding="utf-8", newline="\n")


def prompt_family() -> dict[str, str]:
    """Ask who is in the family and write family.toml. Returns chosen passwords as .env entries."""
    family = load_family(require_members=False)
    members: list[dict] = family["member"]
    passwords: dict[str, str] = {}

    say("\nWho is in the family? Each person gets " + ("their own bot, sandbox and login." if PROGRAM == "family" else
        "an account: a Hermes of their own, with its own login."))
    if members:
        say("Currently in family.toml: " + ", ".join(m["name"] for m in members))
        if not ask_yes("Keep these and add more?", True):
            members = []
    while True:
        say("")
        name = ask(f"Login name for person {len(members) + 1} (blank to finish)").lower()
        if not name:
            if members:
                break
            say("  Add at least one person.")
            continue
        if not NAME_RE.match(name) or name in RESERVED:
            say(f"  Use lowercase letters, digits or hyphens, starting with a letter; not one of {sorted(RESERVED)}.")
            continue
        if any(m["name"] == name for m in members):
            say(f"  {name} is already in the family.")
            continue
        title = ask("  Bot title", f"{name.capitalize()}'s assistant")
        description = ask("  What should this bot help with? (other bots read this to decide who to ask)",
                          f"{name.capitalize()}'s personal assistant.")
        members.append({"name": name, "title": title, "description": description})
        if password := ask_password(name):
            passwords[env_key("LOGIN_PASSWORD", name)] = password

    write_members(members)
    say(f"\nwrote {len(members)} member(s) to {FAMILY_FILE.name}: " + ", ".join(m["name"] for m in members))
    return passwords


# --- commands ---------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> None:
    interactive = sys.stdin.isatty() and not getattr(args, "no_prompt", False)
    chosen = prompt_family() if interactive else {}
    if interactive and ask_yes("Choose your own admin password? (otherwise one is generated)", False):
        if password := ask_password("admin"):
            chosen["ADMIN_PASSWORD"] = password
    if not ENV_FILE.exists():
        write_private(ENV_FILE, "# Generated by scripts/family.py. Keep this file private; never commit it.\n")
    env = read_env()
    generated = {k: v for k, v in {
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD": secrets.token_urlsafe(18),
        "ADMIN_SESSION_SECRET": secrets.token_hex(32),
    }.items() if k not in env and k not in chosen}
    if chosen or generated:
        set_env({**generated, **chosen})
        say(f"wrote {', '.join([*generated, *chosen])} to {ENV_FILE.name}")
    ensure_member_secrets(load_family())
    ensure_bind_line()
    say(f"ready. See every login with: {CMD} logins\nNext: {CMD} apply")
    if PROGRAM == "family":
        say("One more bot for somebody, without a sign-in of its own? They make it in the Webapp themselves: + in the list of bots.")


def ensure_member_secrets(family: dict) -> dict[str, str]:
    env = read_env()
    new: dict[str, str] = {}
    for name in ["hub", *[m["name"] for m in family["member"]]]:
        if name != "hub" and env_key("LOGIN_PASSWORD", name) not in env:
            new[env_key("LOGIN_PASSWORD", name)] = secrets.token_urlsafe(12)
        if env_key("BOT_TOKEN", name) not in env:
            new[env_key("BOT_TOKEN", name)] = secrets.token_urlsafe(32)
    if "WEBAPP_DOOR_TOKEN" not in env:
        new["WEBAPP_DOOR_TOKEN"] = secrets.token_urlsafe(32)
    if "STACK_ID" not in env:  # tells this stack from the one it was copied from; not a secret
        new["STACK_ID"] = secrets.token_hex(16)
    if "DOOR_SESSION_SECRET" not in env:
        new["DOOR_SESSION_SECRET"] = secrets.token_urlsafe(32)
    ports = {"FAMILY_PORT": env.get("FAMILY_PORT") or "8080", "WEBAPP_PORT": env.get("WEBAPP_PORT") or "9121",
             "ADMIN_PORT": env.get("ADMIN_PORT") or "9120"}
    for a, b in (("FAMILY_PORT", "WEBAPP_PORT"), ("FAMILY_PORT", "ADMIN_PORT"), ("WEBAPP_PORT", "ADMIN_PORT")):
        if ports[a] == ports[b]:
            die(f"{a} and {b} are both port {ports[a]} in .env. The family door (default 8080), the family "
                "Webapp (default 9121) and the admin Webapp (default 9120) each need their own port.")
    if new:
        append_env(new)
        say(f"generated {len(new)} new secret(s) in {ENV_FILE.name}")
    return read_env()


def approvals(defaults: dict) -> dict[str, str]:
    """Hermes's settings for a risky command: who approves it, and what happens when nobody is there to ask."""
    mode, alone = defaults.get("approvals", "smart"), defaults.get("approvals_unattended", "deny")
    if mode not in ("smart", "manual", "off", ""):
        die('approvals in family.toml must be "smart", "manual", "off" or ""')
    if alone not in ("deny", "approve"):
        die('approvals_unattended in family.toml must be "deny" or "approve"')
    wanted = {"mode": mode} if mode else {}
    if mode or "approvals_unattended" in defaults:
        wanted |= {"cron_mode": alone, "unattended_mode": alone}
    return wanted


def approval_settings(defaults: dict) -> list[tuple[str, str]]:
    """The same as config keys. What family.toml has no line about stays as somebody set it in Hermes, except the mode."""
    keep = () if "approvals_unattended" in defaults else ("cron_mode", "unattended_mode")
    judge = [("auxiliary.approval.model", str(defaults["approvals_model"]))] if "approvals_model" in defaults else []
    return [(f"approvals.{key}", value) for key, value in approvals(defaults).items() if key not in keep] + judge


def unattended_setup(defaults: dict, refused: str) -> str:
    """For a bot's setup text: what Hermes refuses when nobody is there to ask."""
    if defaults.get("approvals") == "off" or defaults.get("approvals_unattended") == "approve":
        return ""
    return f"""
- In a Routine, and in a turn that Hermes starts by itself (when a background job is done, say), nobody can approve anything.
  So unless the settings allow it, Hermes refuses {refused}.
  Plan Routines without that. If something was refused, say so in your report: nobody notices otherwise."""


def profile_settings(defaults: dict) -> list[tuple[str, str]]:
    # terminal.backend (docker) and bot_desktop.placement (terminal) are not
    # set here: compose.yaml locks them for every profile through Hermes's
    # managed scope, so a bot's terminal, files, code, screen and browser
    # always run in its own sandbox container, never in the gateway.
    return [
        ("terminal.docker_image", SANDBOX_IMAGE),
        ("terminal.container_memory", str(defaults.get("sandbox_memory_mb", 4096))),
        ("terminal.container_cpu", str(defaults.get("sandbox_cpus", 2))),
        ("bot_desktop.geometry", str(defaults.get("screen_geometry", "1440x900"))),
        ("browser.headed", "true" if defaults.get("headed_browser", True) else "false"),
        # How long a bot waits for an answer to a question it asks; 0 = forever.
        ("agent.clarify_timeout", str(defaults.get("clarify_timeout_seconds", 0))),
        # Whether chats show the model's reasoning ("thinking") at all.
        ("display.show_reasoning", "true" if defaults.get("show_reasoning", False) else "false"),
        *approval_settings(defaults),
    ]


def model_settings(env: dict[str, str]) -> list[tuple[str, str]]:
    """The shared model from .env (MODEL_*), as Hermes config keys. Empty when unset."""
    base_url, model, key = (env.get(k, "") for k in ("MODEL_BASE_URL", "MODEL_NAME", "MODEL_API_KEY"))
    out = []
    if base_url:
        # An OpenAI-compatible endpoint. The URL goes in before the key: Hermes
        # ties a saved key to the endpoint it is for.
        out += [("model.provider", env.get("MODEL_PROVIDER") or "custom"), ("model.base_url", base_url)]
    elif env.get("MODEL_PROVIDER"):
        out.append(("model.provider", env["MODEL_PROVIDER"]))
    if model:
        out.append(("model.default", model))
    if key:
        # Hermes keeps the key in the profile's own .env inside the data
        # volume and stores only a reference to it in config.yaml.
        out.append(("model.api_key", key))
    return out


# Runs inside the gateway as the profile (HERMES_HOME), with Hermes's own
# config and credential resolution, so it works whether the model was set by
# the MODEL_* lines in .env or inside Hermes (`hermes model`, the Webapp).
# argv: "probe" -> the profile's model, provider and, if its server lists it,
# the model's context window (vLLM: max_model_len in /models); "check" -> the
# context window Hermes now resolves for that model. The API key is used for
# the request only and never printed.
PROFILE_MODEL = r"""
import json, os, sys, urllib.request
from hermes_cli.env_loader import load_hermes_dotenv
load_hermes_dotenv(hermes_home=os.environ["HERMES_HOME"])
from hermes_cli.config import load_config
cfg = load_config() or {}
m = cfg.get("model") or {}
model, provider, base = m.get("default") or m.get("model") or "", m.get("provider") or "", m.get("base_url") or ""
out = {"model": model, "provider": provider}
if sys.argv[1] == "probe" and model:
    now = ((cfg.get("model_overrides") or {}).get(provider) or {}).get(model) or {}
    out["set"] = now.get("context_window") if isinstance(now, dict) else None
    try:
        from hermes_cli.runtime_provider import resolve_runtime_provider
        rt = resolve_runtime_provider(target_model=model)
        base, key = rt.get("base_url") or base, rt.get("api_key") or ""
        headers = {"Authorization": "Bearer " + key} if key else {}
        out["url"] = base.rstrip("/") + "/models"
        req = urllib.request.Request(out["url"], headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            body = json.load(r)
        items = body.get("data", []) if isinstance(body, dict) else []
        out["listed"] = [str(i.get("id")) for i in items if isinstance(i, dict)][:8]
        want = model.lower()
        for item in items:
            names = {str(item.get(k, "")).lower() for k in ("id", "root", "name")}
            if want in names or any(n.rsplit("/", 1)[-1] == want for n in names if n):
                out["fields"] = sorted(item)
                n = (item.get("max_model_len") or item.get("context_length") or item.get("context_window")
                     or item.get("max_context_length") or (item.get("meta") or {}).get("n_ctx_train"))
                out["server"] = int(n) if n else None
                break
    except Exception as e:
        out["server_error"] = (type(e).__name__ + ": " + str(e))[:160]
if sys.argv[1] == "check" and model:
    from agent.model_metadata import get_model_context_length
    cl = m.get("context_length")
    out["resolved"] = get_model_context_length(model, base_url=base, provider=provider,
                                               config_context_length=int(cl) if cl else None,
                                               custom_providers=cfg.get("custom_providers"))
print(json.dumps(out))
"""


# Runs like PROFILE_MODEL. Hermes hands a model its screenshots only if it knows that the model reads pictures, and it can't
# know that about a model on your own server. Then it has them described in words, which don't say where to click.
# argv: "known" -> whether the model is shown its screenshots, and if not, whether that is still open or somebody's choice;
# "ask" -> shows the model two numbers, in the way Hermes hands over a screenshot, and then the most that Hermes ever sends
# at once: if the server refuses that many pictures, a long chat breaks for good, and if so many bytes, it stops in the middle.
MODEL_EYES = r"""
import base64, io, json, os, random, re, sys, urllib.error, urllib.request
from hermes_cli.env_loader import load_hermes_dotenv
load_hermes_dotenv(hermes_home=os.environ["HERMES_HOME"])
from hermes_cli.config import load_config
from hermes_cli.runtime_provider import resolve_runtime_provider
cfg = load_config() or {}
m = cfg.get("model") or {}
model = m.get("default") or m.get("model") or ""
rt = resolve_runtime_provider(target_model=model) if model else {}
provider = rt.get("provider") or ""  # a server that was saved under a name is just "custom" in a chat
out = {"model": model, "provider": provider}
if rt.get("api_mode") == "chat_completions":
    out["url"] = str(rt.get("base_url") or "").rstrip("/") + "/chat/completions"

def picture(number, padding=0):
    from PIL import Image, ImageDraw, ImageFont, PngImagePlugin
    image, png, info = Image.new("RGB", (320, 160), "white"), io.BytesIO(), PngImagePlugin.PngInfo()
    ImageDraw.Draw(image).text((40, 30), number, fill="black", font=ImageFont.load_default(96))
    if padding:
        info.add(b"paDd", bytes(padding))  # as many bytes as a real screenshot, but no more to look at
    image.save(png, "PNG", pnginfo=info)
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png.getvalue()).decode()}}

def ask(chat, **more):
    headers = {"Content-Type": "application/json", **({"Authorization": "Bearer " + rt["api_key"]} if rt.get("api_key") else {})}
    body = json.dumps({"model": model, "messages": chat, **more}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(out["url"], body, headers), timeout=120) as r:
            reply = json.load(r)["choices"][0]["message"]
        return " ".join(str(reply.get(k) or "") for k in ("content", "reasoning_content", "reasoning"))
    except urllib.error.HTTPError as e:
        said = " ".join(e.read().decode("utf-8", "replace").split())
        if message := re.search(r'"message": ?"(.+?)(?<!\\)"', said):
            said = message[1]
        elif not said or "<" in said:
            said = f"{e.code} {e.reason}"
        raise ValueError(f'its server said "{said[:200]}"')

def look():
    tool = {"name": "screenshot", "description": "Take a screenshot", "parameters": {"type": "object", "properties": {}}}
    for chance in range(2):  # a digit can be misread
        numbers = [str(n) for n in random.sample(range(1000, 10000), 2)]
        chat = [{"role": "user", "content": "Take two screenshots. Then answer with the number in each of them, nothing else."}]
        for i, number in enumerate(numbers):
            call = {"id": f"call_{i}", "type": "function", "function": {"name": "screenshot", "arguments": "{}"}}
            chat += [{"role": "assistant", "content": "", "tool_calls": [call]},
                     {"role": "tool", "tool_call_id": call["id"], "content": [{"type": "text", "text": "Screenshot:"}, picture(number)]}]
        said = ask(chat, tools=[{"type": "function", "function": tool}])
        if all(n in said.replace(",", "") for n in numbers):
            break
    else:
        raise ValueError(f'it was shown {" and ".join(numbers)} and said "{" ".join(said.split())[:80]}"')
    from agent.image_eviction_policy import OUTBOUND_IMAGE_BUDGET_BYTES as size, OUTBOUND_IMAGE_HARD_LIMIT as most
    many = [picture("0", size * 3 // 4 // most)] * most  # base64 makes 4 bytes of 3
    try:
        ask([{"role": "user", "content": [{"type": "text", "text": "Say OK."}, *many]}], max_tokens=1)
    except Exception as e:
        hint = ". With vLLM, --limit-mm-per-prompt sets that" if "image(s)" in str(e) else ""
        raise ValueError(f"it reads them, but not all that a long chat can hold ({most} pictures, {size // 10**6} MB): {e}{hint}")

if sys.argv[1] == "known":
    from agent.image_routing import _lookup_supports_vision, decide_image_input_mode
    from tools.vision_tools import _native_tool_result_images
    out["shown"] = _native_tool_result_images(provider, model, cfg)
    if_it_could = decide_image_input_mode(provider, model, {**cfg, "model": {**m, "supports_vision": True}})
    out["open"] = bool(out.get("url")) and if_it_could == "native" and _lookup_supports_vision(provider, model, cfg) is None
else:
    try:
        look()
        out["sees"] = True
    except Exception as e:
        out["why"] = str(e) if type(e) is ValueError else (type(e).__name__ + ": " + str(e))[:200]
print(json.dumps(out))
"""


def profile_model(name: str, mode: str, script: str = PROFILE_MODEL) -> dict:
    home = "/opt/data" if name == "default" else f"/opt/data/profiles/{name}"
    r = compose("exec", "-T", "-u", "hermes", "-e", f"HERMES_HOME={home}", "-w", "/opt/hermes", "gateway",
                "/opt/hermes/.venv/bin/python", "-c", script, mode, check=False, answers=True)
    for line in reversed(text(r).strip().splitlines()):
        if line.startswith("{"):
            return json.loads(line)
    lines = text(r).strip().splitlines()
    return {"error": lines[-1] if lines else f"exit code {r.returncode}"}


def context_length_wanted(env: dict[str, str]) -> str:
    """MODEL_CONTEXT_LENGTH, checked before apply changes anything: "", "auto" or a number."""
    wanted = env.get("MODEL_CONTEXT_LENGTH", "").strip().lower()
    if wanted and wanted != "auto" and not (wanted.isdigit() and int(wanted) > 0):
        die(f"MODEL_CONTEXT_LENGTH in .env must be a whole number of tokens or `auto`, not {wanted!r}")
    return wanted


def set_model_override(name: str, provider: str, model: str, key: str, value: str) -> None:
    """Per model, so a bot that is switched to another model doesn't take this along."""
    escaped = model.replace(".", "\\.")
    hermes(name, "config", "set", f"model_overrides.{provider}.{escaped}.{key}", value)


def configure_context_length(name: str, env: dict[str, str]) -> None:
    """Pins the context window of the model this profile uses."""
    wanted = context_length_wanted(env)
    if not wanted:
        return
    label = bot_label(name)
    info = profile_model(name, "probe")
    model, provider, server = info.get("model"), info.get("provider"), info.get("server")
    if info.get("error"):
        say(f"  {label}: warning: could not read this profile's model, so MODEL_CONTEXT_LENGTH was "
            f"skipped ({info['error']})")
        return
    if not (model and provider):
        say(f"  {label}: no model set up yet, so MODEL_CONTEXT_LENGTH was skipped")
        return
    if wanted == "auto":
        if not server:
            url = info.get("url", "the model server")
            if info.get("server_error"):
                why = f"could not read {url} ({info['server_error']})"
            elif info.get("fields"):
                why = (f"{url} lists {model} but without its context window (it gives: "
                       f"{', '.join(info['fields'])}); a proxy in front of vLLM often drops it")
            else:
                listed = ", ".join(info.get("listed") or []) or "nothing"
                why = f"{url} does not list {model}; it lists: {listed}"
            say(f"  {label}: warning: MODEL_CONTEXT_LENGTH=auto did not work: {why}. "
                f"Leaving Hermes's own guess; put the number of tokens in .env instead of `auto`.")
            return
        tokens = server
    else:
        tokens = int(wanted)
        if server and tokens > server:
            say(f"  {label}: warning: MODEL_CONTEXT_LENGTH={tokens} is more than the {server} the server "
                f"reports for {model}; long chats may fail until Hermes learns the real limit")
    if info.get("set") != tokens:
        set_model_override(name, provider, model, "context_window", str(tokens))
    resolved = profile_model(name, "check").get("resolved")
    if resolved == tokens:
        say(f"  {label}: context window for {model} set to {tokens:,} tokens")
    else:
        say(f"  {label}: warning: set {model}'s context window to {tokens:,}, but Hermes still resolves "
            f"{resolved}; check `hermes config get model_overrides` for this profile")


eyes: dict[tuple, dict] = {}  # what each model said, because bots mostly share one


def configure_eyes(name: str) -> None:
    """Tells Hermes that this bot's model reads pictures, if it does and Hermes doesn't know. What somebody has set stays."""
    info = profile_model(name, "known", MODEL_EYES)
    if not info.get("open"):
        return
    which = provider, model, _ = info["provider"], info["model"], info["url"]
    first = which not in eyes
    if first:
        eyes[which] = profile_model(name, "ask", MODEL_EYES)
    if eyes[which].get("sees"):
        set_model_override(name, provider, model, "supports_vision", "true")
        say(f"  {bot_label(name)}: {model} reads pictures, so from now on it sees its Screen")
    elif first:
        why = without_secrets(eyes[which].get("why") or eyes[which].get("error") or "no answer")
        say(f"  {bot_label(name)}: {model} was asked to read pictures: {why}. So it only gets a description of its Screen, and "
            "can hardly click there outside the browser. The next apply asks again")


# Adds `ui_meta: {hermes-bots: {}}` to profile.yaml unless it is already there.
MARK_BOT_MODE = r"""
import pathlib, re, sys
path = pathlib.Path(sys.argv[1]) / "profile.yaml"
text = path.read_text() if path.exists() else ""
if "hermes-bots" not in text:
    if re.search(r"^ui_meta:\s*(\{\s*\})?\s*$", text, re.M):
        text = re.sub(r"^ui_meta:\s*(\{\s*\})?\s*$", "ui_meta:\n  hermes-bots: {}", text, count=1, flags=re.M)
    elif re.search(r"^ui_meta:", text, re.M):
        sys.exit("profile.yaml has a ui_meta block in a form this script will not edit; add `hermes-bots: {}` to it by hand")
    else:
        text = text.rstrip("\n") + ("\n" if text.strip() else "") + "ui_meta:\n  hermes-bots: {}\n"
    path.write_text(text)
"""


# Keeps the family-wide instructions in a marked block at the END of a
# profile's SOUL.md (the start of every bot's system prompt). Only that block
# is ever written: the rest of the file stays byte-for-byte as it is. The block
# is updated in place when present and appended when missing; empty text
# removes it. Before the first change, the original file is copied to
# SOUL.md.before-family-instructions. A profile without a SOUL.md is left
# alone (creating one would replace Hermes's default identity), and damaged
# markers stop the script instead of guessing. The text arrives on stdin.
SET_INSTRUCTIONS = r"""
import pathlib, sys
path = pathlib.Path(sys.argv[1]) / "SOUL.md"
if not path.exists():
    sys.exit("no SOUL.md")
# The block's markers; the second pair is its earlier name, replaced in place.
MARKERS = [("<!-- family setup: written by `family apply` (family.toml, scripts/family.py); change it there -->",
            "<!-- end of family setup -->"),
           ("<!-- family instructions: written by `family apply` from family.toml; edit them there -->",
            "<!-- end of family instructions -->")]
wanted = sys.stdin.read().strip()
old = path.read_text()
found = [(s, e) for s, e in MARKERS if s in old or e in old]
if len(found) > 1 or any(old.count(s) != 1 or old.count(e) != 1 for s, e in found):
    sys.exit("SOUL.md has damaged family-setup markers; fix them by hand")
block = (MARKERS[0][0] + "\n" + wanted + "\n" + MARKERS[0][1]) if wanted else ""
if found:
    start, end = found[0]
    i = old.find(start)
    j = old.find(end, i)
    if j < 0:
        sys.exit("SOUL.md has damaged family-setup markers; fix them by hand")
    j += len(end)
    if block:
        new = old[:i] + block + old[j:]
    else:
        if old[j:j + 1] == "\n":
            j += 1
        if old[i - 2:i] == "\n\n":
            i -= 1  # the blank line written before the block
        new = old[:i] + old[j:]
elif block:
    sep = "" if not old else ("\n" if old.endswith("\n") else "\n\n")
    new = old + sep + block + "\n"
else:
    new = old
if new != old:
    backup = path.with_name("SOUL.md.before-family-instructions")
    if not backup.exists():
        backup.write_text(old)
    path.write_text(new)
    print("changed")
"""


def time_zone(defaults: dict) -> str:
    """The one in family.toml, or else this machine's, because containers are on UTC. (This may run in one itself: then the
    launcher passes on where this machine keeps it.)"""
    place = os.environ.get("FAMILY_LOCALTIME") or os.path.realpath("/etc/localtime")
    zone = str(defaults.get("time_zone") or place.partition("/zoneinfo/")[2] or "Etc/UTC")
    return zone if re.fullmatch(r"[\w+/-]+", zone) else die("time_zone in family.toml must be a name such as America/Chicago")


def chrome_files(defaults: dict) -> dict[str, str]:
    """What gets Google Chrome for a bot's Screen and starts it there, by file name."""
    files = {name: (CHROME / name).read_text(encoding="utf-8") for name in ("get-google-chrome", "google-chrome", "policy.json")}
    return files | {"google-chrome": files["google-chrome"].replace("@TIME_ZONE@", time_zone(defaults))}


def chrome_setup(defaults: dict, command: str) -> str:
    """For a bot's setup text: which browser it uses on its Screen, and how it gets it."""
    return "" if not defaults.get("headed_browser", True) else f"""\
On your Screen, always use the real Google Chrome, never "Chrome for Testing" or Chromium. Hermes itself
only comes with Chrome for Testing. So each time you start on something that needs your browser, also when
a subagent will do it, first run this in your terminal, with a timeout of 600 seconds:

    {command}

The first time it downloads Google Chrome, later it only takes a moment. Your browser tool and the Browser
icon on the Screen then start it. If it fails, say so; don't go on with another browser.

To websites it has to look like a person's browser. So only use your browser tool, never Playwright,
Selenium or flags such as --enable-automation or --headless, which tell every website that it is
automated. And since your tool opens hidden tabs, start with new_tab(), activate_tab(current_tab()) and
wait(1), and only then goto_url(...). The website, and whoever watches your Screen, then gets a normal
window.
"""


# A bot sees its skills folder in its sandbox (read-only, as /root/.hermes/skills), also in one that is running already.
CHROME_COMMAND = "bash /root/.hermes/skills/google-chrome/get-google-chrome"
SET_CHROME = r"""
import json, os, pathlib, sys
os.umask(0o022)
folder = pathlib.Path(sys.argv[1], "skills", "google-chrome")
folder.mkdir(parents=True, exist_ok=True)
for name, content in json.load(sys.stdin).items():
    (folder / f"{name}.new").write_text(content)
    (folder / f"{name}.new").replace(folder / name)  # in one go, because a bot may be running it
"""


def owners(bot: dict) -> str:
    """Whose a bot without a sign-in is, in words."""
    return "the family's" if bot["owner"] == "hub" else f"{bot['owner']}'s"


def family_setup(name: str, family: dict) -> str:
    """What every bot should know about this setup, plus the family's own instructions."""
    bots = {"default": family["hub"], **{b["name"]: b for b in [*family["member"], *family["more"]]}}
    me = bots[name]
    label = lambda n: "hub" if n == "default" else n
    if name == "default":
        who = f"You are {me.get('title', 'the hub')}, the family's shared assistant. {me.get('description', '')}"
    elif "owner" in me:
        main = bots["default" if me["owner"] == "hub" else me["owner"]]
        who = (f"You are {me['title']}, " + (
            f"one of the bots that belong to the whole family, like {main.get('title', 'the hub')} (hub)." if me["owner"] == "hub" else
            f"one of the bots of the family member who signs in as \"{me['owner']}\", next to their main bot, "
            f"{main.get('title', me['owner'])} ({me['owner']}).")
            + f" You have no sign-in of your own: people open you from the list of bots in the Webapp. {me['description']}")
    else:
        who = (f"You are {me.get('title', name)}, the bot of the family member who signs in as \"{name}\". "
               f"{me.get('description', '')}")
    roster = "\n".join(f"- {b.get('title', label(n))} ({label(n)}){f', one of {owners(b)} bots' if 'owner' in b else ''}: "
                       f"{b.get('description', '').strip()}" for n, b in bots.items() if n != name)
    reach = ("Message them with message_agent in your Bot Chat" + ("." if me.get("new") else  # apply opens the other way
             ", or with the a2a tools (a2a_call) from any chat."))
    text = f"""# Your setup

{who.strip()}
The other bots in this family's Hermes:
{roster}
{reach}

## Where your tools run
- Your terminal, files, code and web browser run in your own Linux sandbox (a container), not on the
  machine Hermes runs on. Paths Hermes mentions under /opt/data (your profile, memory, skills) are on
  that machine and invisible to your tools; use your memory and skill tools for those.
- Your own files: /workspace and /root (your home). Both survive restarts and updates. Software you
  install elsewhere in the sandbox may be gone after an update, so keep notes on how you set it up.
- To give the family a file, save it under /workspace or /root and write MEDIA:/workspace/<file>.
- The sandbox reaches the internet but not the home network (router, NAS, other devices) or Hermes
  itself. A server or messaging bridge you start there can't be reached by Hermes or the family; say
  the family's admin has to set it up instead. Your sandbox settings are locked.

## Your Screen
You have your own desktop, the Screen, inside your sandbox; your web browser runs on it visibly and
keeps its logins. Family members can watch it and take over from the Hermes Webapp, so when a site
needs a login, a CAPTCHA or a decision, say so and ask them to take over your Screen. They can paste
there too (Ctrl+V, on a Mac ⌘V, or the Paste button), so nobody has to send you a password in a chat.
With computer_use you can also click and type in other programs there. Always pass delivery_mode="foreground"
for that: otherwise nothing arrives, even if the answer says "Clicked". Hermes may ask the person before each
click, so for web pages use your browser tool, and your terminal for whatever can be done there.

{chrome_setup(family["defaults"], CHROME_COMMAND)}
## How the family uses Hermes
- They talk to you in the Hermes Webapp (also on their phones). Each member signs in and lands on
  their own bot, and everyone can see every bot. Anyone can make one more bot there: + in the list of
  bots, or Agents > Create agent in the new look. It has no sign-in and belongs to whoever made it.
- Routines (called Scheduled jobs in the classic look) run on their own and report back; you can create
  them with the cronjob tool. Files and pages you make show up in the Library (Artifacts).{unattended_setup(family["defaults"], "your browser tool and computer_use")}
- Not every tool is listed up front. Before saying you can't do something, look for a tool with
  tool_search (for example "a2a_call", "cronjob").
- Your memory and skills are your own; the other bots don't see them.
- For anything about Hermes itself (Routines, skills, memory, settings, the Webapp, messaging apps),
  load the hermes-agent skill first instead of guessing.

## Keeping the family's data private
Always keep the family's data away from third parties unless it is absolutely necessary. Do the work
yourself, in your sandbox and on your Screen, rather than through an outside service that would get a
copy of mail, messages, files, contacts, calendars or passwords. For example, don't reach Gmail through
a third-party MCP server or connector service such as Composio; sign in to Gmail in your own browser
instead. If a third party really is the only way, say what would go to whom, and ask first."""
    instructions = str(family["defaults"].get("instructions", "")).strip()
    if instructions:
        text += "\n\n# Family instructions\n\n" + instructions
    return text


def set_family_setup(name: str, family: dict) -> None:
    set_instructions(name, family_setup(name, family))
    home = "/opt/data" if name == "default" else f"/opt/data/profiles/{name}"
    compose("exec", "-T", "-u", "hermes", "gateway", "/opt/hermes/.venv/bin/python", "-c", SET_CHROME, home,
            stdin=json.dumps(chrome_files(family["defaults"])).encode())


def set_instructions(name: str, instructions: str) -> None:
    home = "/opt/data" if name == "default" else f"/opt/data/profiles/{name}"
    result = compose("exec", "-T", "-u", "hermes", "gateway", "/opt/hermes/.venv/bin/python", "-c",
                     SET_INSTRUCTIONS, home, check=False, stdin=instructions.encode())
    if result.returncode != 0:
        say(f"  {bot_label(name)}: family setup not written to SOUL.md "
            f"({text(result).strip().splitlines()[-1] if text(result).strip() else 'error'})")
    elif text(result).strip() == "changed":  # chats that are open have the old text until they are told, too
        hermes(name, "sessions", "refresh-prompts", check=False)


# Runs in the gateway as the profile (HERMES_HOME): `hermes config set` for many keys at once.
SET_CONFIG = r"""
import json, sys
from hermes_cli.config import set_config_value
for key, value, force in json.load(sys.stdin):
    set_config_value(key, value, force=force)
"""


def set_config(name: str, settings: list[tuple[str, str]], force: bool = False) -> None:
    home = "/opt/data" if name == "default" else f"/opt/data/profiles/{name}"
    compose("exec", "-T", "-u", "hermes", "-e", f"HERMES_HOME={home}", "-w", "/opt/hermes", "gateway",
            "/opt/hermes/.venv/bin/python", "-c", SET_CONFIG, stdin=json.dumps([[*s, force] for s in settings]).encode())


def messaging(family: dict, env: dict[str, str]) -> dict[str, dict]:
    """Every bot by its address at the gateway's listener (a2a), with the token that it shows there itself."""
    hub = env.get(env_key("BOT_TOKEN", "hub"), "")
    bots = {"hub": {"title": "Hub", "description": "", **family["hub"], "profile": "default", "token": hub, "extra": False}}
    for bot in [*family["member"], *family["more"]]:
        name, extra = bot["name"], "owner" in bot
        # The listener has these four for the hub and for itself.
        bots[f"{name}.bot" if name in ("hub", "root", "health", "metrics") else name] = {
            "title": bot.get("title", name), "profile": name, "extra": extra,
            "description": (f"One of {owners(bot)} bots. " if extra else "") + bot.get("description", ""),
            # A member's is in .env. The others' come from the hub's, so .env doesn't change with every bot in the Webapp.
            "token": hmac.new(hub.encode(), name.encode(), hashlib.sha256).hexdigest() if extra else env.get(env_key("BOT_TOKEN", name))}
    return bots


def new_bots(what: str, family: dict) -> dict:
    """Runs scripts/new_bots.py in the gateway: "sort", "list" or "rehearse"."""
    return check_script(NEW_BOTS, stdin={"do": what, "people": sections(family)})


def sections(family: dict) -> dict[str, str]:
    """Whose bots there can be, with the name of their section in the Webapp's Bots list."""
    return {"hub": "Family", **{m["name"]: m["name"].title() for m in family["member"]}}


def put_new_bots(family: dict) -> None:
    """The plugin that looks after a bot as soon as somebody makes it in the Webapp, and all it needs for that."""
    setup = {}
    for person in sections(family):
        bot = {"name": "@BOT@", "title": "@TITLE@", "description": "@ABOUT@", "owner": person, "new": True}
        setup[person] = family_setup("@BOT@", {**family, "more": [*family["more"], bot]})
    write_in_gateway("/etc/family/new_bots.json", json.dumps({
        "people": sections(family), "setup": setup, "settings": profile_settings(family["defaults"]),
        "set_instructions": SET_INSTRUCTIONS, "set_chrome": SET_CHROME, "chrome": chrome_files(family["defaults"])}), as_root=True)
    write_in_gateway("/etc/family/new_bots.py", NEW_BOTS.read_text(encoding="utf-8"), as_root=True)


def find_more(family: dict, env: dict[str, str]) -> None:
    """The bots that people made in the Webapp: each goes into the section of the person it belongs to, and gets the family's
    model, unless it has one of its own."""
    found = new_bots("sort", family)
    if "error" in found:
        say(f"  warning: the Webapp's list of bots could not be sorted ({found['error']})")
        found = new_bots("list", family)
    if "error" in found:
        say("  warning: could not look for bots that were made in the Webapp either. They get nothing new, and the others\n"
            f"  can't message them until this works: {CMD} apply")
        return
    family["more"] = found["more"]
    given = [dict(model_settings(env)).get(f"model.{key}", "") for key in ("provider", "base_url", "default")]
    for bot in family["more"]:
        if bot["unknown"]:
            why = f"it was {bot['was']}'s, who is no member any more" if bot["was"] else "made in the Webapp, and nobody noted by whom"
            say(f"  {bot['name']}: {why}. So it belongs to the whole family now. To give it to\n"
                f"    somebody, move it to their section of the Bots list (right-click, Move to section). Then: {CMD} apply")
        server, model, settings = bot["model"][:2], bot["model"][2:], model_settings(env)
        if any(server) and server not in (found["model"][:2], given[:2]):
            continue  # somebody gave it a model from another server
        if any(model) and model not in (found["model"][2:], given[2:]):  # another one of the family's server: that may move
            settings = [s for s in settings if s[0] != "model.default"]
        if settings:
            set_config(bot["name"], settings)


def make_profile(name: str) -> None:
    say(f"  {name}: creating profile")
    hermes("default", "profile", "create", name, "--clone", "--no-alias")
    # A clone copies the hub's .env; the hub's list of peer tokens is not for members.
    hermes(name, "config", "unset", "A2A_PEER_TOKENS", check=False)


def configure_profile(name: str, spec: dict, family: dict, env: dict[str, str]) -> None:
    extra = "owner" in spec
    say(f"  {'hub (default profile)' if name == 'default' else f'{name} ({owners(spec)} bot)' if extra else name}: applying settings")
    set_config(name, [*profile_settings(family["defaults"]), *([] if extra else model_settings(env))])
    configure_context_length(name, env)
    configure_eyes(name)
    if spec.get("description") and not extra:
        hermes("default", "profile", "describe", name, "--text", spec["description"])

    home = "/opt/data" if name == "default" else f"/opt/data/profiles/{name}"
    if spec.get("soul"):
        write_in_gateway(f"{home}/SOUL.md", spec["soul"].strip() + "\n")
    set_family_setup(name, family)
    # Bot Mode marker: gives the profile's "Bot Chat" the message_agent tool
    # and a roster of the other bots. Hermes has no CLI for this yet.
    compose("exec", "-T", "-u", "hermes", "gateway", "/opt/hermes/.venv/bin/python", "-c",
            MARK_BOT_MODE, home)

    # Agent-to-agent peers: every other bot, reached through the one gateway.
    bots = messaging(family, env)
    me = next(bot for bot in bots.values() if bot["profile"] == name)
    peers = {other: {"url": f"http://127.0.0.1:{A2A_PORT}" + ("" if other == "hub" else f"/{other}"),
                     "auth": {"type": "bearer", "token": me["token"]}, "description": bot["description"]}
             for other, bot in bots.items() if bot is not me}
    set_config(name, [("a2a_agents", json.dumps(peers))], force=True)
    for platform in family["defaults"].get("messaging_platforms", ["cli"]):
        hermes(name, "tools", "enable", "a2a", "--platform", platform, check=False)


def add_paste() -> None:
    """Paste into a bot's live Screen, as a plugin of Hermes's Webapp: one for all its bots."""
    compose("exec", "-T", "-u", "hermes", "gateway", "sh", "-c",
            "umask 022 && mkdir -p /opt/data/desktop-plugins/paste-into-screen && cd /opt/data/desktop-plugins/paste-into-screen"
            " && cat > plugin.new && mv plugin.new plugin.js", stdin=PASTE.read_bytes())


def configure_hub_services(family: dict, env: dict[str, str]) -> None:
    say("  hub: agent-to-agent listener and admin Webapp")
    bots = messaging(family, env)
    served = {n: {"profile": b["profile"], "name": b["title"], "description": b["description"]} for n, b in bots.items() if n != "hub"}
    set_config("default", [("platforms.a2a", json.dumps({"enabled": True, "extra": {"port": A2A_PORT, "agents": served}}))], force=True)
    admin_url = addresses(env)[2].replace("<this machine>", "localhost")
    set_config("default", [("A2A_PEER_TOKENS", ",".join(f"{n}:{b['token']}" for n, b in bots.items())),
                           ("A2A_AGENT_NAME", bots["hub"]["title"]), ("webapp.enabled", "true"),
                           ("webapp.host", "0.0.0.0"), ("webapp.port", "9120"), ("webapp.public_url", admin_url)])


# Both doors ask the door-auth service who is signed in (a session cookie set
# by its sign-in page) before anything reaches Hermes. `route` keeps the steps
# in the order written; a client cannot supply X-Family-User itself.
CADDY_HEAD = """# Generated by scripts/family.py from family.toml. Do not edit: re-run `apply`.
{
	admin off
	auto_https off
}
(signed_in) {
	request_header -X-Family-User
	forward_auth 127.0.0.1:9100 {
		uri /verify
		copy_headers X-Family-User
	}
}
:8080 {
	handle /_family/* {
		reverse_proxy 127.0.0.1:9100
	}
	handle {
		route {
			import signed_in
			# Webapp preferences are kept per member by door-auth, not shared.
			reverse_proxy /api/ui-preferences 127.0.0.1:9100
			map {http.request.header.X-Family-User} {upstream} {
"""

CADDY_TAIL = """			}
			# A login may only open its own profile.
			@other_profile {
				query profile=*
				not query profile={http.request.header.X-Family-User}
			}
			respond @other_profile "This login can only open its own profile." 403
			reverse_proxy {upstream} {
				header_up Host {upstream}
				header_up Origin http://{upstream}
				header_up -X-Family-User
			}
		}
	}
}
"""


# The family Webapp: the same member logins, in front of the Hermes Webapp.
# Once the door knows who is signed in, it vouches for them to the Webapp with
# a token only it and the gateway hold; the Webapp's WebSocket takes that token
# in the query string. Everyone who signs in here sees every bot.
CADDY_WEBAPP = """:9121 {
	handle /_family/* {
		reverse_proxy 127.0.0.1:9100
	}
	handle {
		route {
			import signed_in
			# Hermes shares Webapp preferences (classic or new look, "show all
			# profiles", theme, ...) between everyone who opens it. door-auth keeps
			# them per member instead, so one person's choices don't follow another.
			reverse_proxy /api/ui-preferences 127.0.0.1:9100
			# Open the Webapp on the signed-in member's own bot. They can still
			# switch to the hub or another bot from the profile menu.
			@landing {
				path /
				not query profile=*
				header Accept *text/html*
			}
			redir @landing /?profile={http.request.header.X-Family-User} 302
			@socket path /api/ws
			uri @socket query token %(token)s
			# X-Family-User goes along, so that a new bot gets to whoever makes it
			# (scripts/new_bots.py).
			reverse_proxy 127.0.0.1:9120 {
				header_up Host 127.0.0.1:9120
				header_up Origin http://127.0.0.1:9120
				header_up Authorization "Bearer %(token)s"
			}
		}
	}
}
"""


def password_hash(password: str, pepper: str, rounds: int = 300_000) -> str:
    # The salt is derived, not random, so the hash (which sessions are bound
    # to) only changes when the password does: re-running apply signs nobody out.
    salt = hmac.new(pepper.encode(), b"salt\0" + password.encode(), hashlib.sha256).digest()[:16]
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    return f"pbkdf2-sha256${rounds}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


# The per-member door when `member_dashboards = false`: it stays on its port
# but only says where to go instead, so nothing reaches Hermes through it.
CADDY_DOOR_CLOSED = """:8080 {
	header Content-Type "text/html; charset=utf-8"
	respond `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Closed</title><body style="font:16px system-ui,sans-serif;max-width:32rem;margin:15vh auto;padding:0 1.5rem;line-height:1.5"><h1 style="font-size:1.3rem">This address is closed</h1><p>Use the family Webapp instead, at the address you were given for it. Your name and password are the same.</p></body>` 410
}
"""


def member_dashboards_open(family: dict) -> bool:
    return bool(family["defaults"].get("member_dashboards", False))


def configure_door(family: dict, env: dict[str, str]) -> dict[str, int]:
    say("  door: member logins")
    current = text(compose("exec", "-T", "gateway", "sh", "-c",
                           "cat /etc/family/ports 2>/dev/null || cat /etc/family/members 2>/dev/null || true"))
    ports = {n: int(p) for n, p in (line.split() for line in current.splitlines() if line.strip())}
    for member in family["member"]:
        if member["name"] not in ports:  # keep existing ports stable; give new members the next free one
            ports[member["name"]] = max([FIRST_DASHBOARD_PORT - 1, *ports.values()]) + 1
    active = {m["name"]: ports[m["name"]] for m in family["member"]}

    door_open = member_dashboards_open(family)
    if door_open:
        caddyfile = CADDY_HEAD + "".join(f"\t\t\t\t{n} 127.0.0.1:{p}\n" for n, p in active.items())
        caddyfile += "\t\t\t\tdefault 127.0.0.1:1\n" + CADDY_TAIL
    else:
        say("  door: per-member dashboards closed (member_dashboards = false); members use the Webapp")
        caddyfile = CADDY_HEAD[:CADDY_HEAD.index(":8080 {")] + CADDY_DOOR_CLOSED
    caddyfile += CADDY_WEBAPP % {"token": env["WEBAPP_DOOR_TOKEN"]}
    users = {"secret": env["DOOR_SESSION_SECRET"], "days": int(family["defaults"].get("login_days", 30)),
             "dummy": password_hash(secrets.token_urlsafe(16), env["DOOR_SESSION_SECRET"]),
             "users": {n: password_hash(env[env_key("LOGIN_PASSWORD", n)], env["DOOR_SESSION_SECRET"] + n) for n in active}}
    write_in_gateway("/etc/family/users.json", json.dumps(users), as_root=True)
    write_in_gateway("/etc/family/Caddyfile", caddyfile, as_root=True)
    # All known ports stay recorded so a member who is removed and re-added keeps theirs.
    # An empty members list means no per-member dashboards are started at all.
    running = {n: p for n, p in ports.items() if n in active} if door_open else {}
    write_in_gateway("/etc/family/members", "".join(f"{n} {p}\n" for n, p in running.items()), as_root=True)
    write_in_gateway("/etc/family/ports", "".join(f"{n} {p}\n" for n, p in ports.items()), as_root=True)
    return active


def wait_for_gateway(timeout: int = 300) -> None:
    ready = ["test", "-S", "/opt/data/gateway.sock"]
    if ACCOUNT:  # it has no door in front that waits for the Webapp
        ready = ["curl", "-fsS", "-m", "4", "-o", "/dev/null", "http://127.0.0.1:9120/api/health"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        if compose("exec", "-T", "gateway", *ready, check=False).returncode == 0:
            return
        time.sleep(3)
    die(f"the gateway did not come up; see `{by_hand('logs gateway')}`")


def renew_gateway() -> None:
    """Compose doesn't notice when only the content of a `configs:` entry changed, such as the locks for every bot. So
    a gateway that is older than the compose files is made anew."""
    ids = re.findall(r"^[0-9a-f]{12,64}$", text(compose("ps", "-aq", "gateway", check=False)), re.M)
    made = text(docker("inspect", "-f", "{{.Created}}", ids[0], check=False)).strip() if ids else ""
    changed = max((ROOT / f).stat().st_mtime for f in compose_files(read_env()) if (ROOT / f).exists())
    if made and dt.datetime.fromisoformat(made).timestamp() < changed:
        compose("up", "-d", "--force-recreate", "--no-deps", "gateway")


def live_accounts() -> list[str]:
    """Accounts that ./accounts made from this family's bots: the same Signal numbers and Routines, once more."""
    env = parse_env(env_lines())
    return [name for name, notes in account_notes().items() if notes.get("from_family") and not env.get(env_key("HOLD", name))]


def refuse_beside_accounts() -> None:
    if live := live_accounts():
        die(f"the separate accounts made from this family are live on this machine ({', '.join(live)}). Switch them off first,\n"
            "so that no Signal number and no Routine is used twice: ./accounts backup --final")


def account_notes() -> dict[str, dict]:
    """What scripts/accounts.py noted about each account of this folder."""
    return {file.stem: json.loads(file.read_text(encoding="utf-8")) for file in sorted((ROOT / "state").glob("[a-z]*.json"))}


def refuse_without_stack() -> None:
    """Somebody types ./family out of habit in a folder that only has separate accounts."""
    env = parse_env(env_lines())
    if "ADMIN_PASSWORD" not in env and any(key.startswith("PORT_") for key in env):
        die("this folder has separate accounts and no shared stack. Their command is ./accounts, with the same words: status, logins,\n"
            "apply, update, backup, check, signal")


def cmd_apply(args: argparse.Namespace) -> None:
    refuse_unfinished()
    if off := switched_off():
        die(off)
    if not held(read_env()):
        refuse_beside_accounts()
    apply_family(args)
    say("")
    cmd_status(args)


def apply_family(args: argparse.Namespace) -> None:
    refuse_if_busy()
    if not {"ADMIN_USERNAME", "ADMIN_PASSWORD", "ADMIN_SESSION_SECRET"} <= read_env().keys():
        cmd_init(args)
    family = load_family()
    ensure_bind_line()
    env = ensure_member_secrets(family)
    context_length_wanted(env)  # a malformed value stops apply before it changes anything
    approvals(family["defaults"])

    if "sandbox-host" in running_services():
        unpause_sandboxes()  # left by a backup that was cut off; Hermes would build a second one beside it
    say("starting services (the first run downloads several GB of images)...")
    compose("up", "-d", "--build", "--remove-orphans", quiet=False)
    renew_gateway()
    wait_for_gateway()

    say("fetching the sandbox image into the private sandbox daemon...")
    pull = compose("exec", "-T", "-u", "hermes", "gateway", "docker", "pull", "-q", SANDBOX_IMAGE, check=False)
    if pull.returncode != 0:
        say(f"  warning: could not pull {SANDBOX_IMAGE} (it will be retried on a bot's first terminal use):\n"
            f"  {text(pull).strip().splitlines()[-1] if text(pull).strip() else ''}")

    say("applying family.toml...")
    existing = list_profiles()
    finish_deletions(existing)
    if missing := [m["name"] for m in family["member"] if m["name"] not in existing]:
        put_new_bots(family)  # so that these don't count as somebody's bots
        for name in missing:
            make_profile(name)
    find_more(family, env)
    put_new_bots(family)
    configure_profile("default", family["hub"], family, env)
    for bot in [*family["member"], *family["more"]]:
        configure_profile(bot["name"], bot, family, env)
    configure_hub_services(family, env)
    add_paste()
    configure_signal(env)
    configure_door(family, env)

    say("restarting the gateway and door to pick everything up...")
    compose("restart", "gateway")
    wait_for_gateway()
    compose("up", "-d", "--force-recreate", "--no-deps", "door")

    say("opening each bot's permanent Bot Chat (needs a working model)...")
    failed = []
    for name in ["default", *[b["name"] for b in [*family["member"], *family["more"]]]]:
        if has_session(name, "Bot Chat"):
            continue  # Hermes 1.0 refuses to open a chat someone has open, so leave existing ones be
        scope = [] if name == "default" else ["-p", name]
        result = compose("exec", "-T", "gateway", "hermes", *scope, "chat", "-Q", "-c", "Bot Chat",
                         "--create-if-missing", "-q",
                         "Setup check: you are now part of the family roster. Reply with one short line.", check=False,
                         timeout=180)
        if result.returncode != 0:
            lines = text(result).strip().splitlines()
            failed.append(f"{'hub' if name == 'default' else name} ({lines[-1][:160] if lines else 'no answer'})")
    if failed:
        say("  not created for: " + "; ".join(failed) + ".\n  Check that the bot's model answers (README, step 2), "
            "then re-run apply.")
    if waiting := [p for p in saved_browser_profiles() if p in existing]:
        say("putting browser logins and downloads back...")
        user = desktop_user(gateway_python(DESKTOP_USER))
        for profile in waiting:
            say(f"  {bot_label(profile)}: {restore_browser_profile(profile, user)}")


# Whether a profile has a chat with this title. Falls back to "no" if Hermes
# moves this lookup, so apply then just tries to create it as before.
HAS_SESSION = r"""
import sys, warnings
warnings.simplefilter("ignore")
try:
    from hermes_state import SessionDB
    print("yes" if SessionDB().resolve_session_by_title(sys.argv[1]) else "no")
except Exception:
    print("no")
"""


def has_session(name: str, title: str) -> bool:
    home = "/opt/data" if name == "default" else f"/opt/data/profiles/{name}"
    r = compose("exec", "-T", "-u", "hermes", "-e", f"HERMES_HOME={home}", "-w", "/opt/hermes", "gateway",
                "/opt/hermes/.venv/bin/python", "-c", HAS_SESSION, title, check=False)
    return text(r).strip().splitlines()[-1:] == ["yes"]


# A deleted bot can leave a folder behind, and Hermes keeps notes on those in `.deleted`. So this asks Hermes; versions
# before 1.0 can't say it.
BOTS = r"""
import json, os
try:
    from hermes_cli.profiles import list_profile_names
    names = list_profile_names()
except ImportError:
    d = "/opt/data/profiles"
    names = [n for n in (os.listdir(d) if os.path.isdir(d) else []) if not n.startswith(".")]
print(json.dumps(names))
"""


def list_profiles() -> set[str]:
    said = compose("exec", "-T", "-u", "hermes", "-e", "HERMES_HOME=/opt/data", "-w", "/opt/hermes", "gateway",
                   "/opt/hermes/.venv/bin/python", "-c", BOTS, answers=True)
    return {*json.loads(text(said).strip().splitlines()[-1]), "default"}


def cmd_context(_: argparse.Namespace) -> None:
    """Re-pin MODEL_CONTEXT_LENGTH for every profile, without the rest of apply."""
    env = read_env()
    if not context_length_wanted(env):
        die("MODEL_CONTEXT_LENGTH is not set in .env (a number of tokens, or `auto`)")
    for name in ["default", *sorted(list_profiles() - {"default"})]:
        configure_context_length(name, env)
    say("New chats use the new window; open chats keep theirs.")


# --- Signal -------------------------------------------------------------------
#
# The `signal` service (compose.yaml) runs one signal-cli daemon for every
# linked account, on the gateway's loopback. A profile uses Signal when its
# .env has SIGNAL_ACCOUNT; SIGNAL_HTTP_URL must then point at that daemon.

SIGNAL_URL = "http://127.0.0.1:8085"
SIGNAL_STORE = "/var/lib/signal-cli"
OLD_STORE_SUFFIX = ".moved-to-signal-service"

# Every profile's Signal settings (a phone number and a URL; nothing secret).
SIGNAL_PROFILES = r"""
import json, os
homes = {"default": "/opt/data"}
d = "/opt/data/profiles"
if os.path.isdir(d):
    homes.update({n: os.path.join(d, n) for n in sorted(os.listdir(d))})
out = {}
for name, home in homes.items():
    vals = {}
    try:
        for line in open(os.path.join(home, ".env"), encoding="utf-8"):
            k, sep, v = line.strip().removeprefix("export ").partition("=")
            if sep and k.strip() in ("SIGNAL_ACCOUNT", "SIGNAL_HTTP_URL", "SIGNAL_ALLOWED_USERS",
                                     "SIGNAL_ALLOW_ALL_USERS", "SIGNAL_GROUP_ALLOWED_USERS",
                                     "SIGNAL_HOME_CHANNEL"):
                vals[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    out[name] = vals
print(json.dumps(out))
"""

# One JSON-RPC call to the daemon (it only listens inside the gateway's network).
SIGNAL_RPC = r"""
import json, sys, urllib.request
body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": sys.argv[1], "params": json.loads(sys.argv[2])})
req = urllib.request.Request("http://127.0.0.1:8085/api/v1/rpc", data=body.encode(),
                             headers={"Content-Type": "application/json"})
try:
    with urllib.request.urlopen(req, timeout=float(sys.argv[3])) as r:
        print(json.dumps(json.load(r)))
except Exception as e:
    print(json.dumps({"error": {"message": str(e)}}))
"""

# signal-cli stores a bot set up inside its sandbox (<home>/.local/share/signal-cli),
# or the folders given as arguments.
FIND_OLD_STORES = r"""
import glob, json, os, sys
HOMES = ("/opt/data/sandboxes/docker/*/home", "/opt/data/profiles/*/sandboxes/docker/*/home")
stores = [p.rstrip("/") for p in sys.argv[1:]] or [
    f[: -len("/data/accounts.json")] for h in HOMES
    for f in sorted(glob.glob(h + "/.local/share/signal-cli/data/accounts.json"))]
out = []
for store in stores:
    try:
        accounts = json.load(open(store + "/data/accounts.json")).get("accounts", [])
    except (OSError, ValueError):
        continue
    parts = os.path.relpath(store, "/opt/data").split(os.sep)
    out.append({"store": store, "numbers": [a["number"] for a in accounts if a.get("number")],
                "profile": parts[1] if parts[0] == "profiles" else "default",
                "home": store.split("/.local/share/")[0]})
print(json.dumps(out))
"""

# Stops a signal-cli the bots started inside their sandboxes (native or Java build).
STOP_SANDBOX_SIGNAL = r"""
for p in /proc/[0-9]*; do
  comm=$(cat "$p/comm" 2>/dev/null) || continue
  case "$comm" in signal-cli|java) ;; *) continue ;; esac
  tr '\0' ' ' < "$p/cmdline" 2>/dev/null | grep -q signal-cli || continue
  kill "${p#/proc/}" && echo "stopped ${p#/proc/}"
done
true
"""

QR = r"""
import sys, qrcode
q = qrcode.QRCode(border=2)
q.add_data(sys.stdin.read().strip())
q.print_ascii(invert=True)
"""


def masked(number: str) -> str:
    return number[:2] + "*" * max(len(number) - 6, 0) + number[-4:] if len(number) > 6 else number


def gateway_python(script: str, *args: str, user: str = "hermes", **options) -> str:
    return text(compose("exec", "-T", "-u", user, "gateway", "/opt/hermes/.venv/bin/python", "-c", script, *args,
                        check=False, **options))


def last_json(output: str, default):
    line = next((l for l in reversed(output.strip().splitlines()) if l[:1] in "{["), None)
    return json.loads(line) if line else default


def must_say(output: str):
    """The same for a script that always prints something: nothing doesn't mean that there is nothing (see docker())."""
    said = last_json(output, None)
    return die("a container of Hermes gave no answer. Try the same command again") if said is None else said


def signal_enabled(env: dict[str, str]) -> bool:
    return "signal" in [p.strip() for p in env.get("COMPOSE_PROFILES", "").split(",")]


def signal_rpc(method: str, params: dict | None = None, timeout: int = 30) -> dict:
    out = gateway_python(SIGNAL_RPC, method, json.dumps(params or {}), str(timeout), timeout=timeout + 60,
                         answers=method.startswith("list"))
    return last_json(out, {"error": {"message": out.strip()[-300:] or "no answer"}})


def signal_profiles() -> dict[str, dict[str, str]]:
    return last_json(gateway_python(SIGNAL_PROFILES, answers=True), {})


def turn_on_signal() -> None:
    """COMPOSE_PROFILES=signal in .env, so apply, update and backup include the service."""
    env = read_env()
    if signal_enabled(env):
        return
    if "COMPOSE_PROFILES" in env:
        profiles = [p.strip() for p in env["COMPOSE_PROFILES"].split(",") if p.strip()]
        set_env({"COMPOSE_PROFILES": ",".join([*profiles, "signal"])})
    else:
        append_env({"COMPOSE_PROFILES": "signal"},
                   "Optional services to run. `signal` = the signal-cli daemon for Hermes's Signal channel.")
    say("  turned on the signal service (COMPOSE_PROFILES=signal in .env)")


def start_signal_service() -> None:
    """Start the service, and wait until it answers."""
    compose("up", "-d", "--build", "signal", quiet=False)
    deadline = time.time() + 120
    while time.time() < deadline:
        if "result" in signal_rpc("listAccounts", timeout=10):
            return
        time.sleep(3)
    last = text(compose("logs", "--tail", "1", "--no-log-prefix", "signal", check=False)).strip()
    die(f"the signal service did not start. Its last words: {last or '(none)'}\n"
        f"Nothing else was changed. See `{by_hand('logs signal')}` for more.")


def use_signal_account(profile: str, number: str) -> None:
    """Point a profile at the daemon. Unless the profile already says who may message it, only
    the account itself may (its Note to Self), so the bot never answers anyone else by surprise."""
    current = signal_profiles().get(profile, {})
    hermes(profile, "config", "set", "SIGNAL_ACCOUNT", number)
    hermes(profile, "config", "set", "SIGNAL_HTTP_URL", SIGNAL_URL)
    label = bot_label(profile)
    if not current.get("SIGNAL_ALLOWED_USERS") and current.get("SIGNAL_ALLOW_ALL_USERS", "").lower() not in (
            "1", "true", "yes", "on"):
        hermes(profile, "config", "set", "SIGNAL_ALLOWED_USERS", number)
        say(f"  {label}: answers only what {masked(number)} writes in its own Note to Self. To let others write to the bot,\n"
            f"  use a Signal group: `{CMD} signal groups`. Adding people to SIGNAL_ALLOWED_USERS is only right for a number\n"
            "  that is the bot's own; on yours, the bot would answer what they write to you.")
    say(f"  {label}: Signal account {masked(number)}, through the signal service")


def configure_signal(env: dict[str, str]) -> None:
    """apply: every profile with a Signal account talks to the signal service."""
    if not signal_enabled(env) or held(env):
        return
    answer = signal_rpc("listAccounts", timeout=20)
    known = {a.get("number") for a in answer.get("result") or []}
    for name, vals in signal_profiles().items():
        number, label = vals.get("SIGNAL_ACCOUNT"), bot_label(name)
        if not number:
            continue
        if vals.get("SIGNAL_HTTP_URL") != SIGNAL_URL:
            hermes(name, "config", "set", "SIGNAL_HTTP_URL", SIGNAL_URL)
            say(f"  {label}: Signal now goes through the signal service "
                f"(was {vals.get('SIGNAL_HTTP_URL') or 'unset'})")
        # The bot listens for this number; if the service doesn't hold it, nothing ever arrives
        # and nothing is logged as an error, so say it here.
        if "result" not in answer:
            say(f"  {label}: warning: the signal service did not answer ({answer['error'].get('message')}); "
                f"see `{by_hand('logs signal')}`")
        elif number not in known:
            say(f"  {label}: warning: Signal account {masked(number)} is not in the signal service, so no messages "
                f"reach this bot. Move it there with `{CMD} signal import`, or link it with "
                f"`{CMD} signal link {label}`.")


def restart_gateway_for_signal() -> None:
    say("restarting the gateway so it connects...")
    compose("restart", "gateway")
    wait_for_gateway()


def cmd_signal_status(_: argparse.Namespace) -> None:
    refuse_on_hold()
    env = read_env()
    if not signal_enabled(env):
        say(f"The signal service is off. Turn it on by linking an account: `{CMD} signal link <profile>`,\n"
            f"or by moving one a bot set up in its sandbox: `{CMD} signal import`.")
    known = None
    if signal_enabled(env):
        compose("ps", "signal", "--format", "table {{.Service}}\t{{.Status}}", quiet=False)
        answer = signal_rpc("listAccounts", timeout=10)
        if "result" in answer:
            known = [a.get("number", "?") for a in answer["result"]]
            say(f"Accounts in the signal service: {', '.join(map(masked, known)) or 'none yet'}")
        else:
            say(f"The signal service did not answer: {answer['error'].get('message')}")
    for name, vals in signal_profiles().items():
        if vals.get("SIGNAL_ACCOUNT"):
            url, label = vals.get("SIGNAL_HTTP_URL", ""), bot_label(name)
            if url != SIGNAL_URL:
                note = f"  <- uses {url or 'no URL'}; `{CMD} apply` points it at the service"
            elif known is not None and vals["SIGNAL_ACCOUNT"] not in known:
                note = (f"  <- not in the signal service, so nothing arrives: `{CMD} signal import` "
                        f"(or `{CMD} signal link {label}`)")
            else:
                note = "  (ok)" if known is not None else ""
            say(f"  {label}: {masked(vals['SIGNAL_ACCOUNT'])}{note}")
    for old in last_json(gateway_python(FIND_OLD_STORES, user="0"), []):
        say(f"Not moved yet: a signal-cli store in {old['profile']}'s sandbox "
            f"({', '.join(map(masked, old['numbers'])) or 'no account'}). Move it with `{CMD} signal import`.")


def cmd_signal_groups(args: argparse.Namespace) -> None:
    """The Signal groups each bot's account is in, with the IDs its Signal settings take."""
    refuse_on_hold()
    only = None if args.profile is None else ("default" if args.profile == "hub" else args.profile)
    if only is not None and only not in list_profiles():
        die(f"no profile named {args.profile}")
    bots = {n: v for n, v in signal_profiles().items() if v.get("SIGNAL_ACCOUNT") and only in (None, n)}
    if not bots:
        die(f"{args.profile} has no Signal account; link one with `{CMD} signal link {args.profile}`" if only
            else f"no bot uses Signal yet; link an account with `{CMD} signal link <profile>`")
    if not signal_enabled(read_env()):
        die(f"the signal service is off; `{CMD} signal status` says how to turn it on")
    for name, vals in bots.items():
        account = vals["SIGNAL_ACCOUNT"]
        allowed = {g.strip() for g in vals.get("SIGNAL_GROUP_ALLOWED_USERS", "").split(",") if g.strip()}
        home = vals.get("SIGNAL_HOME_CHANNEL", "")
        say(f"\n{bot_label(name)} ({masked(account)})" + (": answers in every group (*)" if "*" in allowed else ""))
        answer = signal_rpc("listGroups", {"account": account}, timeout=30)
        if "error" in answer:
            say(f"  the signal service did not list its groups ({answer['error'].get('message')}); "
                f"see `{CMD} signal status`")
            continue
        groups = sorted(answer.get("result") or [], key=lambda g: (g.get("name") or "").lower())
        if not groups:
            say("  in no groups yet: add this number to a group in the Signal app, send a message there,\n"
                "  then run this again")
        for group in groups:
            gid = group.get("id", "")
            marks = [m for m, on in (("answers here", "*" in allowed or gid in allowed),
                                     ("home channel", home == f"group:{gid}"),
                                     ("not a member any more", group.get("isMember") is False),
                                     ("blocked", bool(group.get("isBlocked")))) if on]
            say(f"  {' '.join((group.get('name') or '(no name)').split())}" + (f"  [{', '.join(marks)}]" if marks else ""))
            say(f"    {gid}")
        missing = allowed - {"*"} - {g.get("id") for g in groups}
        if missing and groups:
            say(f"  allowed, but not a group this account is in: {', '.join(sorted(missing))}")
    say("\nTo let a bot answer in a group: in the Webapp, open that bot's Settings > Messaging > Signal and add\n"
        "the ID under \"Allowed group IDs\" (one entry per group, or * for every group); for its Routines to post\n"
        f"there, set \"Home channel\" to group:<ID>. Then: {by_hand('restart gateway')}")


def link_signal(device: str) -> str:
    """Link the signal service to a phone's Signal account as one more device. Returns its number."""
    answer = signal_rpc("startLink", timeout=60)
    uri = (answer.get("result") or {}).get("deviceLinkUri")
    if not uri:
        die(f"signal-cli could not start linking: {answer.get('error', {}).get('message')}")
    say("\nOn the phone that owns the Signal account: Signal > Settings > Linked devices > Link new device,"
        "\nthen scan this code (it expires after a few minutes):\n")
    compose("exec", "-T", "-u", "hermes", "gateway", "/opt/hermes/.venv/bin/python", "-c", QR,
            stdin=uri.encode(), quiet=False)
    say("waiting for the phone...")
    answer = signal_rpc("finishLink", {"deviceLinkUri": uri, "deviceName": device}, timeout=600)
    number = str((answer.get("result") or {}).get("number"))
    if not re.fullmatch(r"\+[1-9]\d{6,14}", number, re.A):
        die(f"linking did not finish: {answer.get('error', {}).get('message') or f'it gave {number} as its number'}")
    say(f"linked {masked(number)} as \"{device}\"")
    return number


def cmd_signal_link(args: argparse.Namespace) -> None:
    refuse_on_hold()
    profile = "default" if args.profile == "hub" else args.profile
    if profile not in list_profiles():
        die(f"no profile named {args.profile}")
    turn_on_signal()
    start_signal_service()
    use_signal_account(profile, link_signal(args.name))
    restart_gateway_for_signal()
    say(f"\nDone. Send the bot a message from Signal's Note to Self on that phone. `{CMD} signal status` shows "
        "the setup.")


def cmd_signal_import(args: argparse.Namespace) -> None:
    refuse_on_hold()
    stores = last_json(gateway_python(FIND_OLD_STORES, *([args.source] if args.source else []), user="0"), [])
    if args.source and not stores:
        die(f"no signal-cli store at {args.source} (it should hold data/accounts.json)")
    if not stores:
        die("found no signal-cli store in any bot's sandbox. To add an account, use "
            f"`{CMD} signal link <profile>`.")
    if len(stores) > 1:
        listing = "\n".join(f"  --from {s['store']}   ({s['profile']}; "
                            f"{', '.join(map(masked, s['numbers'])) or 'no account'})" for s in stores)
        die(f"found more than one signal-cli store; pick one with --from:\n{listing}")
    store = stores[0]
    numbers = store["numbers"]
    if not numbers:
        die(f"the store at {store['store']} has no account in it")
    profile = "default" if args.profile == "hub" else (args.profile or store["profile"])
    if profile not in list_profiles():
        die(f"no profile named {args.profile}")
    say(f"moving the signal-cli store from {store['profile']}'s sandbox ({', '.join(map(masked, numbers))})")

    # A second copy of one account would race the service for every message, so
    # stop a signal-cli still running in the sandbox that owns this store.
    def stop_old_daemon() -> None:
        docker = ("exec", "-T", "-u", "hermes", "gateway", "docker")
        for cid in text(compose(*docker, "ps", "-q", check=False)).split():
            mounts = text(compose(*docker, "inspect", "-f", "{{range .Mounts}}{{.Source}} {{end}}", cid,
                                  check=False)).split()
            if store["home"] in mounts and "stopped" in text(
                    compose(*docker, "exec", cid, "sh", "-c", STOP_SANDBOX_SIGNAL, check=False)):
                say(f"  stopped the signal-cli running in that sandbox ({cid[:12]})")

    # The service must run before anything in the sandbox is touched.
    turn_on_signal()
    start_signal_service()
    if signal_rpc("listAccounts", timeout=10).get("result"):
        die("the signal service already holds accounts, and import only fills an empty one (see "
            f"`{CMD} signal status`). Add more accounts with `{CMD} signal link <profile>`.")
    stop_old_daemon()

    def fill_store(command: str, *argv: str) -> None:
        compose("stop", "signal")
        compose("run", "--rm", "--no-deps", "-T", "-u", "0", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE",
                "--cap-add", "FOWNER", "--entrypoint", "sh", "signal", "-c",
                f"find {SIGNAL_STORE} -mindepth 1 -delete {command}", *argv)
        compose("start", "signal")

    fill_store(f'&& cp -a "$0"/. {SIGNAL_STORE}/ && chown -R 10000:10000 {SIGNAL_STORE} && chmod 700 {SIGNAL_STORE}',
               store["store"])
    deadline = time.time() + 90
    while not (signal_rpc("listAccounts", timeout=10).get("result")):
        if time.time() > deadline:
            fill_store("")  # back to an empty service; the bot's own store was not touched
            die(f"signal-cli could not load the copied store (`{by_hand('logs signal')}` says why), so nothing "
                f"was changed: the store is still in {store['profile']}'s sandbox. Its signal-cli was stopped; "
                "start it again the way the bot did if you need it before this is sorted out.")
        time.sleep(3)
    # Leave the old copy where it was, renamed, so nothing in the sandbox can start it again.
    moved = f"{store['store']}{OLD_STORE_SUFFIX}-{dt.datetime.now():%Y%m%d-%H%M%S}"
    compose("exec", "-T", "-u", "0", "gateway", "mv", store["store"], moved)
    say(f"  the sandbox's copy is kept, renamed, at {moved}")
    stop_old_daemon()  # in case the bot restarted it meanwhile
    number = args.account or numbers[0]
    if len(numbers) > 1 and not args.account:
        say(f"  the store holds several accounts; {profile} gets {masked(number)} (choose with --account)")
    use_signal_account(profile, number)
    restart_gateway_for_signal()
    say("\nDone. If the bot made scripts or scheduled jobs that start or check its own signal-cli, delete them:\n"
        "Signal now runs outside its sandbox and reaches the bot through Hermes itself.")


def cmd_status(_: argparse.Namespace) -> None:
    env = read_env()
    compose("ps", "--format", "table {{.Service}}\t{{.Status}}", quiet=False)
    say("")
    say(hermes("default", "profile", "list", check=False).strip())
    say("")
    door_url, webapp_url, admin_url = addresses(env)
    say(f"Family Webapp: {webapp_url}   (member logins: `{CMD} logins`; opens on each member's own bot)")
    if member_dashboards_open(load_family(require_members=False)):
        say(f"Family door : {door_url}   (each member's own dashboard)")
    else:
        say("Family door : closed (member_dashboards = false in family.toml)")
    say(f"Admin Webapp: {admin_url}   (all bots, screens and takeover)")
    if more := new_bots("list", load_family(require_members=False)).get("more"):
        say("Bots without a sign-in: " + ", ".join(f"{bot['name']} ({owners(bot)})" for bot in more))
    if again := finish_restore():
        say(f"\nA restore was cut off here, so Hermes stays off. Run it again: {again}")
    elif held(env):
        if live := live_accounts():
            say(f"\nOn hold, so Signal and Routines are off here. What is live are the separate accounts ({', '.join(live)}): `./accounts status`.\n"
                "They don't need this copy of the shared family.")
            if running_services():
                say(f"To switch it off{' in the VM (sudo hermes-vm login)' if env.get('BIND_IP') == VM_ADDRESS else ''}:\n"
                    f"    cd {shlex.quote(str(ROOT))} && docker compose down")
        else:
            say(f"\nOn hold: this copy is not live yet, so Signal and Routines are off. `{CMD} go-live` turns them on.")
    say_vm_address(env)


def from_outside(command: str) -> str:
    """How to give a command after move.sh, which leaves people in another folder, or outside the VM."""
    if read_env().get("BIND_IP") == VM_ADDRESS:
        return f"sudo hermes-vm {PROGRAM} {command}     (on the machine the VM runs on)"
    return f"{CD}{CMD} {command}"


def say_vm_address(env: dict[str, str]) -> None:
    if env.get("BIND_IP") == VM_ADDRESS:
        say(f"\n{VM_ADDRESS} only opens on the machine this VM runs on. The https address for everyone else: `sudo hermes-vm check` there.")


def cmd_logins(_: argparse.Namespace) -> None:
    env = read_env()
    family = load_family()
    say(f"{'who':<12} {'where':<28} {'username':<10} password")
    door_url, webapp_url, admin_url = addresses(env)
    say(f"{'admin':<12} {admin_url:<28} "
        f"{env.get('ADMIN_USERNAME', ''):<10} {env.get('ADMIN_PASSWORD', '')}")
    for member in family["member"]:
        name = member["name"]
        say(f"{name:<12} {webapp_url:<28} "
            f"{name:<10} {env.get(env_key('LOGIN_PASSWORD', name), '(run apply)')}")
    if member_dashboards_open(family):
        say("")
        say(f"The same logins also open each member's own dashboard at {door_url}.")
    say_vm_address(env)


# Close the browsers in a container before it stops. One that is killed loses what it has not written to its disk yet, such
# as a sign-in of the last 30 seconds. With Python's own library only, because this runs in the sandboxes too.
CLOSE_BROWSERS = r"""
import glob, socket
for home in ("/opt/data", "/opt/data/profiles/*", "/home/*/.hermes", "/root/.hermes"):
    for running in glob.glob(home + "/bot-desktop/browser-profile/DevToolsActivePort"):
        try:
            port, path = open(running).read().split()
            with socket.create_connection(("127.0.0.1", int(port)), 10) as browser:
                browser.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                                "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: aGVybWVzLWZhbWlseS0tLQ==\r\n\r\n".encode())
                browser.recv(4096)
                order = b'{"id":1,"method":"Browser.close"}'
                browser.sendall(bytes([0x81, 0x80 | len(order), 0, 0, 0, 0]) + order)
                while browser.recv(4096):  # until it is gone
                    pass
        except (OSError, ValueError):
            pass  # it is not running
"""


def close_browsers(ids: list[str]) -> None:
    """The browsers in these sandboxes, while Hermes still runs: it ends them in a rougher way when it stops."""
    for cid in ids:
        sandbox_docker("exec", cid, "python3", "-c", CLOSE_BROWSERS)


def sandbox_docker(*args: str, **options) -> subprocess.CompletedProcess:
    """Docker on the private daemon that holds every bot's sandbox container. Admin work goes to
    the daemon directly: the gateway's socket (sandbox-guard) refuses calls such as image prune."""
    return compose("exec", "-T", "sandbox-host", "docker", "-H", "unix:///run/dockerd/docker.sock", *args,
                   check=False, **options)


def outdated_sandboxes() -> list[tuple[str, str]]:
    """(container, profile) for each sandbox container created from an older copy of its image.

    Hermes labels each sandbox with its profile, bots made in the Webapp included. Apply has
    just pulled the family's sandbox image; any other image a bot uses is pulled here."""
    ids = re.findall(r"^[0-9a-f]{12,64}$", text(sandbox_docker("ps", "-aq", "--filter", "label=hermes-profile")), re.M)
    if not ids:
        return []
    rows = re.findall(r"^([0-9a-f]{64}) (sha256:[0-9a-f]{64}) (\S+) (\S+)$", text(sandbox_docker(
        "inspect", "-f", '{{.Id}} {{.Image}} {{.Config.Image}} {{index .Config.Labels "hermes-profile"}}', *ids)), re.M)
    newest = {}
    for image in {row[2] for row in rows}:
        if image != SANDBOX_IMAGE:
            sandbox_docker("pull", "-q", image)
        found = re.findall(r"^sha256:[0-9a-f]{64}$", text(sandbox_docker("image", "inspect", "-f", "{{.Id}}", image)), re.M)
        newest[image] = found[0] if found else None
    return [(cid, profile) for cid, used, image, profile in rows
            if newest[image] and used != newest[image] and PROFILE_NAME_RE.match(profile)]


# A bot's Screen and browser run as Hermes's desktop user, whose home folder is inside the sandbox container,
# not in the kept /root or /workspace. In a rebuilt sandbox the browser would be signed out of every site and
# its downloads gone. So rebuilding carries the browser's profile and that user's own files over, through this
# folder on the sandbox daemon's own volume, which neither the gateway nor any bot can see.
CARRYOVER = "/var/lib/docker/family-browser-carryover"
PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

# sandbox-host shell: save the browser profile and the files (all but the hidden ones) of stopped or paused
# container $1 into $2 ($3 = desktop user). What an older saved copy holds is kept beside it, whole: nothing here
# may go into a folder that came from a sandbox, because a bot can put a link to somewhere else in its place.
SAVE_BROWSER = r"""
set -euo pipefail
D="docker -H unix:///run/dockerd/docker.sock"
cid=$1; dest=$2; user=$3
home=$($D cp "$cid:/etc/passwd" - 2>/dev/null | tar -xO 2>/dev/null | awk -F: -v u="$user" '$1 == u {print $6}')
if [ -z "$home" ] || [ "$home" = /root ]; then echo kept; exit 0; fi  # /root is a kept folder already
mkdir -p "$(dirname "$dest")"; chmod 700 "$(dirname "$dest")"
rm -rf "$dest.new"; trap 'rm -rf "$dest.new"' EXIT; mkdir -p "$dest.new/files"; cd "$dest.new"
$D cp -a "$cid:$home/." all >/dev/null
[ ! -d all/.hermes/bot-desktop/browser-profile ] || mv all/.hermes/bot-desktop/browser-profile .
there() { [ -e "$1" ] || [ -L "$1" ]; }
for f in all/*; do ! there "$f" || mv "$f" files/; done
rm -rf all
[ -d browser-profile ] || [ ! -d "$dest/browser-profile" ] || mv "$dest/browser-profile" .
for f in "$dest"/files/*; do
  there "$f" || continue
  name=${f##*/}; while there "files/$name"; do name="$name (older)"; done
  mv "$f" "files/$name"
done
[ -n "$(find files -type f | head -n 1)" ] || rm -rf files
if [ ! -d browser-profile ] && [ ! -d files ]; then echo none; exit 0; fi  # this Screen was never used
printf %s "$home" > home; rm -rf "$dest"; mv "$dest.new" "$dest"; echo saved
"""

# sandbox-host shell: put what is saved in $2 into running container $1 for desktop user $3. Files that are
# there already stay as they are; so does a browser that has been used there (then that newer profile wins
# and the saved one stays where it is). The copy loses file ownership on the way; the user gets it back.
RESTORE_BROWSER = r"""
set -euo pipefail
D="docker -H unix:///run/dockerd/docker.sock"
cid=$1; saved=$2; user=$3
home=$(cat "$saved/home"); parent="$home/.hermes/bot-desktop"; target="$parent/browser-profile"
if [ -d "$saved/files" ]; then
  (cd "$saved/files" && tar -cf - ./*) | $D exec -i -u "$user" "$cid" tar -C "$home" --skip-old-files -xf -
  rm -rf "$saved/files"
fi
if [ ! -d "$saved/browser-profile" ]; then rm -rf "$saved"; echo restored; exit 0; fi
if $D exec "$cid" test -e "$target"; then echo in-use; exit 0; fi
$D exec -u 0 "$cid" mkdir -p "$parent"
$D cp "$saved/browser-profile" "$cid:$parent/" >/dev/null
$D exec -u 0 "$cid" sh -c 'cd "$1" && rm -f SingletonLock SingletonCookie SingletonSocket DevToolsActivePort' sh "$target"
$D exec -u 0 "$cid" chown -R "$user:" "$target"
$D exec -u 0 "$cid" chown "$user:" "$home/.hermes" "$parent"
$D exec -u 0 "$cid" chmod 777 "$home/.hermes" "$parent"  # as Hermes makes them
rm -rf "$saved"; echo restored
"""

# In the gateway, with HERMES_HOME set to a profile: Hermes's own terminal tool builds that bot's
# sandbox from the bot's settings, as a chat would (the bot's next chat reuses it). No model call.
BUILD_SANDBOX = r"""
import json
from tools.terminal_tool import terminal_tool
r = json.loads(terminal_tool(command="true"))
print("ok" if r.get("exit_code") == 0 else "error: " + str(r.get("error") or r)[:200])
"""


DESKTOP_USER = """
import sys
sys.path.insert(0, "/opt/hermes")
from bots.desktop.sandbox_host import DESKTOP_USER as user
print(user)
"""


def desktop_user(answer: str) -> str:
    """The user a sandbox's Screen and browser run as, from what DESKTOP_USER printed."""
    return (re.findall(r"^[a-z_][a-z0-9_-]*$", answer, re.M) or ["pn"])[-1]


def sandbox_host_sh(script: str, *args: str) -> str:
    """Run a shell script on sandbox-host; returns its last line of output."""
    out = text(compose("exec", "-T", "sandbox-host", "sh", "-c", script, "sh", *args, check=False, timeout=600))
    lines = out.strip().splitlines()
    return lines[-1] if lines else "error"


def saved_browser_profiles(folder: str = CARRYOVER, what: str = "home") -> list[str]:
    """Bots whose browser profile or files were saved by a rebuild or a restore and not put back yet."""
    script = 'cd "$1" 2>/dev/null && for d in *; do [ ! -L "$d" ] && [ -e "$d/$2" ] && echo "$d"; done; true'
    out = text(compose("exec", "-T", "sandbox-host", "sh", "-c", script, "sh", folder, what, check=False))
    return sorted(name for name in out.split() if PROFILE_NAME_RE.match(name))


def build_sandbox(profile: str) -> str:
    """Have Hermes build this bot's sandbox now; "ok", or what went wrong."""
    home = "/opt/data" if profile == "default" else f"/opt/data/profiles/{profile}"
    built = text(compose("exec", "-T", "-u", "hermes", "-e", f"HERMES_HOME={home}", "-w", "/opt/hermes", "gateway",
                         "/opt/hermes/.venv/bin/python", "-c", BUILD_SANDBOX, check=False, timeout=300)).strip()
    return built.splitlines()[-1] if built else "error: no answer"


def restore_browser_profile(profile: str, user: str) -> str:
    built = build_sandbox(profile)
    if built != "ok":
        return f"not put back: its new sandbox did not start ({built})"
    running = re.findall(r"^[0-9a-f]{12,64}$", text(sandbox_docker(
        "ps", "-q", "--filter", f"label=hermes-profile={profile}")), re.M)
    if not running:
        return "not put back: its new sandbox did not start"
    result = sandbox_host_sh(RESTORE_BROWSER, running[0], f"{CARRYOVER}/{profile}", user)
    if result == "restored":
        return "browser logins and downloads carried over"
    if result == "in-use":
        return (f"downloads carried over; kept the browser logins it has now (it was used since), the older ones are\n"
                f"    on sandbox-host (delete it with: docker compose exec sandbox-host rm -r {CARRYOVER}/{profile})")
    return f"not put back ({result})"


def refresh_sandboxes(outdated: list[tuple[str, str]]) -> None:
    """Rebuild these sandboxes on the new image, carrying each browser's logins over."""
    if outdated:
        say(f"moving {', '.join(sorted(bot_label(p) for _, p in outdated))} onto the new sandbox image...")
    user = desktop_user(gateway_python(DESKTOP_USER))
    if outdated:  # the browsers stop writing before their profiles are copied
        close_browsers([cid for cid, _ in outdated])
        sandbox_docker("stop", "-t", "15", *(cid for cid, _ in outdated))
    removed: set[str] = set()
    for cid, profile in outdated:
        saved = sandbox_host_sh(SAVE_BROWSER, cid, f"{CARRYOVER}/{profile}", user)
        if saved not in ("saved", "none", "kept"):
            say(f"  {bot_label(profile)}: left on the old image, its browser and downloads could not be saved ({saved})")
            sandbox_docker("start", cid)
            continue
        gone = sandbox_docker("rm", "-f", cid)
        if gone.returncode == 0:
            removed.add(profile)
        else:
            lines = text(gone).strip().splitlines()
            say(f"  {bot_label(profile)}: old sandbox not removed ({lines[-1] if lines else 'error'})")
    # The old images are now unused; in this daemon they are only ever old sandbox images.
    freed = re.search(r"Total reclaimed space: (\S+)", text(sandbox_docker("image", "prune", "-f")))
    existing = list_profiles()
    saved = saved_browser_profiles()
    # Rebuild every removed sandbox now, so each bot's Screen and browser have one to start in.
    for profile in sorted(removed - set(saved)):
        if profile in existing:
            built = build_sandbox(profile)
            say(f"  {bot_label(profile)}: " + ("rebuilt" if built == "ok" else
                f"not rebuilt yet ({built}); its next terminal command rebuilds it"))
    retry = False
    for profile in saved:
        if profile in existing:
            result = restore_browser_profile(profile, user)
            retry |= result.startswith("not put back")
            say(f"  {bot_label(profile)}: {result}")
        else:
            say(f"  {profile}: this bot no longer exists; its saved browser and downloads are in {CARRYOVER}/{profile}\n"
                f"    on sandbox-host (delete it with: docker compose exec sandbox-host rm -r {CARRYOVER}/{profile})")
    if retry:
        say(f"  What was not put back is kept aside; `{CMD} update --sandboxes` tries again.")
    if not removed:
        return
    say("  /workspace and /root are kept; anything left running in an old sandbox has stopped"
        + (f" (freed {freed.group(1)} of old images)" if freed and freed.group(1) != "0B" else ""))
    # The gateway remembers each bot's Screen and browser sandbox while it runs; a restart makes
    # it use the new ones (a removed sandbox it still remembered would fail until then).
    say("restarting the gateway so the bots' Screens and browsers use the new sandboxes...")
    compose("restart", "gateway")
    wait_for_gateway()


def cmd_update(args: argparse.Namespace) -> None:
    refuse_if_busy()
    refuse_unfinished()
    if off := switched_off():
        die(off)
    pinned = {k: v for k, v in read_env().items() if k == "HERMES_DIGEST"}
    set_env(dict.fromkeys(pinned))  # a restore pins the backup's version; this moves on from it
    say("pulling the official images named in .env / compose.yaml...")
    try:
        compose("pull", "--ignore-buildable", quiet=False)
    except BaseException:  # no internet, or Ctrl+C: stay on the version that runs
        set_env(pinned)
        raise
    compose("build", "--pull", quiet=False)
    cmd_apply(args)
    # Apply has just restarted the gateway, which ended any task a bot had running.
    outdated = outdated_sandboxes()
    if args.sandboxes and (outdated or saved_browser_profiles()):
        say("")
        refresh_sandboxes(outdated)
    elif not outdated:
        say("\nEvery bot's sandbox is on the current sandbox image.")
    else:
        bots = ", ".join(sorted(bot_label(p) for _, p in outdated))
        say(f"\nStill on an older sandbox image: {bots}. To move them, run `{CMD} update --sandboxes`\n"
            "(/workspace, /root, downloads and browser logins are kept; anything left running in those sandboxes stops).")


# --- Backup, restore, moving to another machine ---------------------------------
#
# A backup is one plain tar file: manifest.json first (what is in it; move.sh reads it), then .env and
# family.toml, one compressed tar per data volume and one with the browser logins, and SHA256SUMS last.
#
# A backup restored on another machine starts "on hold" (compose.hold.yaml): the old machine may still be
# running, and a Signal account or a Routine must never run in two places. `go-live` ends the hold.

FORMAT = 1
RESTORED_FILE = ROOT / "restored.json"  # which backup this stack came from
DATA_VOLUME = "hermes-family_hermes-data"
DATA_SETS = {  # member of the backup: (its folder in the data-tools container, what it holds)
    "hermes-data.tar.gz": ("/opt/data", "chats, memories, files and keys"),
    "signal-data.tar.gz": ("/data/signal", "Signal accounts"),
    "family-prefs.tar.gz": ("/data/prefs", "each member's look and theme"),
}
BROWSER_COPY = "/var/lib/docker/family-browser-backup"  # on sandbox-host, only while a backup runs
ARRIVED = "/var/lib/docker/family-browser-restore"      # on sandbox-host, only while a restore runs
LOW_DISK = 1_000_000_000
PATIENCE = 300  # seconds that writing the last bytes of a copy may take

# In data-tools: `in` puts what was unpacked in <folder>/.restore/new in place of the folder's content. It
# only renames, and writes down all renames first: a swap that a power cut interrupts is finished by the next
# `tidy`, which also deletes what was replaced; `out` undoes a swap. The bots of a separate account can write in the
# folder too, but only root makes a folder that belongs to root: anything else called .restore goes, unread.
SWAP = r"""
import json, os, shutil, stat, sys
action, root = sys.argv[1:]
aside = root + "/.restore"
plan = aside + "/plan.json"
if os.path.lexists(aside):
    s = os.lstat(aside)
    if s.st_uid or not stat.S_ISDIR(s.st_mode):
        if action != "tidy":
            sys.exit(f"{aside} was replaced by something else meanwhile")
        shutil.rmtree(aside) if stat.S_ISDIR(s.st_mode) else os.unlink(aside)


def look(folder):
    s = os.stat(folder)
    return [s.st_uid, s.st_gid, s.st_mode & 0o7777]


def dress(owner_and_mode):
    os.chown(root, *owner_and_mode[:2])
    os.chmod(root, owner_and_mode[2])


def move(pairs):
    for source, target in pairs:
        if os.path.lexists(source) and not os.path.lexists(target):
            os.rename(source, target)


if action == "in":
    os.mkdir(aside + "/old", 0o700)
    todo = {"before": look(root), "after": look(aside + "/new"),
            "moves": [[f"{root}/{n}", f"{aside}/old/{n}"] for n in os.listdir(root) if n != ".restore"]
                     + [[f"{aside}/new/{n}", f"{root}/{n}"] for n in os.listdir(aside + "/new")]}
    with open(plan + ".new", "w") as f:
        json.dump(todo, f)
        f.flush()
        os.fsync(f.fileno())
    os.rename(plan + ".new", plan)
elif os.path.exists(plan):
    todo = json.load(open(plan))
else:
    todo = {"moves": []}
back = [[target, source] for source, target in reversed(todo["moves"])]
try:
    move(back if action == "out" else todo["moves"])
except OSError as e:
    if action != "in":
        raise
    move(back)
    sys.exit(f"nothing was replaced: {e}")
if todo["moves"]:
    dress(todo["before" if action == "out" else "after"])
os.sync()
if action != "in" and os.path.isdir(aside):
    shutil.rmtree(aside)
"""

# What every profile holds, read while nothing writes to it (or, in `check`, beside a running Hermes).
COUNT = r"""
import glob, json, os, re, sqlite3
# A deleted bot can leave a folder behind that has none of these, as in Hermes' named_profile_has_identity(). And with another
# kind of name, such as `wife.old`, a folder is no bot to Hermes.
OF_A_BOT = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")
homes = {"default": "/opt/data", **{os.path.basename(p): p for p in sorted(glob.glob("/opt/data/profiles/*"))
                                    if re.fullmatch("[a-z0-9][a-z0-9_-]*", os.path.basename(p))
                                    and any(os.path.lexists(f"{p}/{f}") for f in OF_A_BOT)}}
out = {}
for name, home in homes.items():
    n = out[name] = {"chats": 0, "messages": 0, "routines": 0, "intact": True}
    if os.path.exists(home + "/state.db"):
        try:
            db = sqlite3.connect(home + "/state.db", timeout=20)
            n["intact"] = db.execute("pragma quick_check").fetchone()[0] == "ok"
            n["chats"], n["messages"] = (db.execute("select count(*) from " + t).fetchone()[0]
                                         for t in ("sessions", "messages"))
        except sqlite3.Error:
            n["intact"] = False
    try:
        with open(home + "/cron/jobs.json", encoding="utf-8") as f:
            n["routines"] = len(json.load(f).get("jobs", []))
    except (OSError, ValueError):
        pass
    # Whose it is, and its section in the Bots list (scripts/new_bots.py)
    try:
        with open(home + "/profile.yaml", encoding="utf-8") as f:
            about = f.read()
    except (OSError, ValueError):
        continue
    for what, where, key in (("owner", "family", "owner"), ("section", "hermes-bots", "sectionId")):
        if found := re.search(rf"^ui_meta:\n(?: .*\n)*?  {where}:\n(?:    .*\n)*?    {key}: *['\"]?(?!null$)([\w-]+)", about, re.M):
            n[what] = found[1]
print(json.dumps(out))
"""


def data_tools_name() -> str:
    return ACCOUNT.get("COMPOSE_PROJECT_NAME", "hermes-family") + "-data-tools"


def refuse_if_busy() -> None:
    found = docker("ps", "-q", "--filter", f"name=^{data_tools_name()}$", check=False)
    if found.returncode != 0:
        die(text(found).strip() + ("\nMay this user use Docker? If not, run the same command with sudo." if "denied" in text(found) else ""))
    if text(found).strip():
        die("a backup, restore or go-live is running. Wait for it; if it was cut off, clear it with:\n"
            f"    docker rm -f {data_tools_name()}")


@contextlib.contextmanager
def data_tools(*options: str):
    """A short-lived container with every data volume (compose.yaml, `data-tools`). Its fixed name keeps two
    backups or restores from running at the same time."""
    refuse_if_busy()
    docker("rm", "-f", data_tools_name(), check=False)
    with uninterrupted():
        compose("run", "-d", "--rm", "--no-deps", "--name", data_tools_name(), *options, "data-tools")
    try:
        yield
    finally:
        with uninterrupted():
            docker("rm", "-f", data_tools_name(), check=False)


def tidy() -> None:
    """Finish a swap that a power cut interrupted, and delete what a swap replaced."""
    for folder, _ in DATA_SETS.values():
        tools_python(SWAP, "tidy", folder)


def in_tools(*command: str, user: str = "0", **options) -> str:
    return text(docker("exec", "-u", user, data_tools_name(), *command, **options))


def tools_python(script: str, *args: str, **options) -> str:
    return in_tools("/opt/hermes/.venv/bin/python", "-c", script, *args, **options)


def count_data() -> dict[str, dict]:
    for _ in range(3):
        if found := last_json(tools_python(COUNT, user="10000:10000", answers=True), {}):
            return found  # there is always a main bot in it
    die("could not see what is in the data here. Try the same command again")


def totals(bots: dict[str, dict]) -> str:
    many = lambda n, what: f"{n:,} {what}" + ("" if n == 1 else "s")
    return (f"{many(len(bots), 'bot')}, {many(sum(b['chats'] for b in bots.values()), 'chat')}, "
            f"{many(sum(b['messages'] for b in bots.values()), 'message')} and "
            f"{many(sum(b['routines'] for b in bots.values()), 'Routine')}")


def set_hold(on: bool) -> None:
    files = [f for f in compose_files(read_env()) if f != HOLD_FILE]
    use_compose_files([*files, HOLD_FILE] if on else files)


def chunks(source, label: str):
    """What `source` holds, as it comes in, with a running total on a terminal."""
    size, shown, live = 0, time.monotonic(), sys.stdout.isatty()
    while chunk := source.read1(1 << 20):
        size += len(chunk)
        if live and time.monotonic() - shown > 0.5:
            say(f"\r  {label}: {size / 1e6:,.0f} MB", end="")
            shown = time.monotonic()
        yield chunk
    say(("\r" if live else "") + f"  {label}: {max(size / 1e6, 0.1):,.1f} MB")


class BackupFile:
    """A backup being written. A member's size is known only once its data has gone by, so its header is filled
    in afterwards; that way nothing is stored twice. The file gets its name when it is complete."""

    def __init__(self, target: Path) -> None:
        for left in target.parent.glob("hermes-*.tar.partial"):  # by a power cut; nothing has been added to it for an hour
            if time.time() - left.stat().st_mtime > 3600:
                left.unlink()
        self.target, self.partial = target, target.with_name(target.name + ".partial")
        self.file = os.fdopen(os.open(self.partial, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600), "wb")
        self.sums = ""

    def add(self, name: str, pieces) -> None:
        start = self.file.tell()
        self.file.write(bytes(tarfile.BLOCKSIZE))
        digest, size, looked = hashlib.sha256(), 0, 0
        for piece in pieces:
            self.file.write(piece)
            digest.update(piece)
            size += len(piece)
            if size - looked > 50_000_000:
                looked = size
                if shutil.disk_usage(self.partial.parent).free < LOW_DISK:
                    die(f"the disk with {self.partial.parent} is nearly full")
        self.file.write(bytes(-size % tarfile.BLOCKSIZE))
        end = self.file.tell()
        header = tarfile.TarInfo(name)
        header.size, header.mode, header.mtime = size, 0o600, int(time.time())
        self.file.seek(start)
        self.file.write(header.tobuf(tarfile.GNU_FORMAT))
        self.file.seek(end)
        self.sums += f"{digest.hexdigest()}  {name}\n"

    def reserve(self, size: int) -> None:
        """Room at the very beginning for the manifest, where move.sh looks for it. What is in it can come last."""
        self.room = size + -size % tarfile.BLOCKSIZE
        self.file.write(bytes(tarfile.BLOCKSIZE + self.room))

    def add_manifest(self, manifest: dict) -> None:
        content = json.dumps(manifest, indent=1, ensure_ascii=False).encode()
        end = self.file.tell()
        self.file.seek(0)
        if not (room := getattr(self, "room", 0)) or len(content) > room:
            die("this backup has more in it than its list of contents has room for")
        self.add("manifest.json", [content.ljust(room)])
        self.file.seek(end)

    def add_folder(self, name: str, label: str, folder: str, pack: str, *container: str) -> None:
        """Add a folder of a container as `pack` (shell, writes a .tar.gz of $1) puts it out. The shell then waits
        until we have it all: two seconds after a command ends, Docker drops what it had not passed on yet, and a
        busy disk can hold us up for longer than that."""
        whole = zlib.decompressobj(31)  # 31: gzip, which ends with a checksum
        pack += f"; code=$?; [ $code != 0 ] || timeout {PATIENCE} cat >/dev/null; exit $code"

        def pieces():
            for piece in chunks(proc.stdout, label):
                rest = piece
                while rest and not whole.eof:
                    whole.decompress(rest, 1 << 24)
                    rest = whole.unconsumed_tail
                yield piece
                if whole.eof:
                    proc.stdin.close()

        with tempfile.TemporaryFile() as errors:
            proc = subprocess.Popen(["docker", *container, "sh", "-c", pack, "sh", folder], cwd=ROOT,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
            try:
                self.add(name, pieces())
                code = proc.wait()
            except zlib.error:
                code = "damaged on the way"
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            errors.seek(0)
            said = errors.read().decode(errors="replace").strip()
        if code != 0 or not whole.eof:
            die(f"copying the {label} failed: {said[-1000:] or code or 'cut off'}")

    def finish(self) -> None:
        self.add("SHA256SUMS", [self.sums.encode()])
        self.file.write(bytes(2 * tarfile.BLOCKSIZE))
        self.file.flush()
        os.fsync(self.file.fileno())
        self.file.close()
        own_like_folder(self.partial)
        os.replace(self.partial, self.target)

    def discard(self) -> None:
        with contextlib.suppress(OSError):  # on a full disk: it writes the rest first
            self.file.close()
        self.partial.unlink(missing_ok=True)


class Backup:
    """A backup to restore: the single .tar, or an older hermes-data-….tar.gz with its signal-data beside it."""

    def __init__(self, path: Path, kinds: tuple[str, ...] = ("family",)) -> None:
        self.path, self.tar, self.files, self.manifest = path, None, {}, {}
        if not path.is_file():
            die(f"{path} not found")
        with path.open("rb") as f:
            older = f.read(2) == b"\x1f\x8b"  # gzip
        if older:
            signal_data = path.with_name(path.name.replace("hermes-data-", "signal-data-", 1))
            self.files = {"hermes-data.tar.gz": path}
            if signal_data != path and signal_data.exists():
                self.files["signal-data.tar.gz"] = signal_data
            stamp = re.search(r"(\d{8}-\d{6})", path.name)
            when = dt.datetime.strptime(stamp[1], "%Y%m%d-%H%M%S") if stamp else dt.datetime.fromtimestamp(path.stat().st_mtime)
            self.manifest = {"summary": "older kind", "when": f"{when:%d %b %H:%M}"}
            return
        try:
            self.tar = tarfile.open(path, "r:")
            self.files = {m.name: m for m in self.tar.getmembers() if m.isreg()}
            self.manifest = json.loads(self.read("manifest.json"))
            if "bots" in self.manifest:  # before, other folders counted too (COUNT)
                self.manifest["bots"] = {bot: n for bot, n in self.manifest["bots"].items() if PROFILE_NAME_RE.match(bot)}
        except (tarfile.TarError, KeyError, ValueError):
            die(f"{path.name} is not a hermes-family backup, or only part of one")
        if self.manifest.get("format", 0) > FORMAT:
            die("this backup was made by a newer version of hermes-family. Run `git pull` here first.")
        kind = self.manifest.get("kind", "family")
        parts = ({*DATA_SETS, "browsers.tar.gz"} if kind == "family" else
                 {f"{name}/{part}" for name in self.manifest.get("accounts", {}) for part in ("hermes-data.tar.gz", "signal-data.tar.gz")})
        if not {"env", "family.toml", "SHA256SUMS", *parts} <= self.files.keys():
            die(f"{path} is incomplete: it was cut off while it was made or copied. Delete it and copy it again.")
        if kind not in kinds:
            die(f"{path.name} is a backup of separate accounts. Restore it with: ./accounts restore {path}")

    def open(self, name: str):
        return self.tar.extractfile(self.files[name]) if self.tar else self.files[name].open("rb")

    def read(self, name: str) -> str:
        with self.open(name) as f:
            return f.read().decode()

    def check(self) -> None:
        """Read all of it once, before anything is replaced."""
        broken = f"{self.path} is damaged. Delete it and copy it again, or use another backup."
        if self.tar is None:
            try:
                for path in self.files.values():
                    with gzip.open(path) as f, tarfile.open(fileobj=f, mode="r|") as members:
                        for member in members:  # Hermes notes its version in its data
                            if os.path.normpath(member.name) == "gateway_state.json" and member.isreg():
                                state = members.extractfile(member).read().decode(errors="replace")
                                version = re.search(r'"code_version": *"(\d+\.\d+\.\d+)"', state)
                                self.manifest["hermes"] = {"version": version[1] if version else "unknown"}
                        while f.read(1 << 20):
                            pass
            except (OSError, EOFError, zlib.error, tarfile.TarError):
                die(broken)
            return
        for line in self.read("SHA256SUMS").splitlines():
            wanted, _, name = line.partition("  ")
            if name not in self.files:
                die(broken)
            digest = hashlib.sha256()
            with self.open(name) as f:
                while chunk := f.read(1 << 20):
                    digest.update(chunk)
            if digest.hexdigest() != wanted:
                die(broken)


def services(proc: subprocess.CompletedProcess) -> set[str]:
    """The service names a command printed, whatever warnings are between them."""
    return set(re.findall(r"^[a-z][a-z0-9-]*$", text(proc), re.M))


def running_services(project: str = "") -> set[str]:
    """Asked of Docker, because Compose may refuse to list them where there is no .env yet."""
    project = project or ACCOUNT.get("COMPOSE_PROJECT_NAME", "hermes-family")
    return services(docker("ps", "--filter", f"label=com.docker.compose.project={project}",
                           "--filter", "label=com.docker.compose.oneoff=False", "--filter", "status=running",
                           "--format", '{{.Label "com.docker.compose.service"}}', answers=True))


def sandboxes(state: str = "", check: bool = True) -> list[tuple[str, str]]:
    """(container, profile) of every bot's sandbox, newest first; only those that are `state`, if given."""
    done = sandbox_docker("ps", "-a", "--no-trunc", *(["--filter", f"status={state}"] if state else []), "--filter",
                          "label=hermes-profile", "--format", 'table {{.ID}} {{.Label "hermes-profile"}}',  # "table": a heading
                          answers=True)
    if check and (done.returncode != 0 or not text(done).strip()):
        die(f"can't tell which sandboxes the bots have: {text(done).strip() or 'no answer'}")
    return [(cid, p) for cid, p in re.findall(r"^([0-9a-f]{64}) (\S+)$", text(done), re.M) if PROFILE_NAME_RE.match(p)]


# Prints the bots of which Hermes has noted that it could not delete them, and lets it do so: what a sandbox writes is root's.
UNFINISHED = """cd /opt/data/profiles/.deleted 2>/dev/null || exit 0
for bot in *; do
  [ "$(cat "$bot" 2>/dev/null)" = incomplete ] && [ -d "../$bot" ] && [ ! -L "../$bot" ] || continue
  chown -hR "$(stat -c %u:%g ..)" "../$bot" && echo "$bot"
done; true"""


def finish_deletions(bots: set[str]) -> None:
    """Hermes leaves the sandbox of a deleted bot running, and would give it to a new bot of the same name."""
    left = {cid: bot for cid, bot in sandboxes(check=False) if bot not in bots}
    if left and sandbox_docker("rm", "-f", *left).returncode == 0:
        say(f"  removed the sandboxes of deleted bots: {', '.join(sorted(set(left.values())))}")
    for bot in text(compose("exec", "-T", "sandbox-host", "sh", "-c", UNFINISHED, check=False)).split():
        if PROFILE_NAME_RE.match(bot) and bot not in bots:
            done = compose("exec", "-T", "gateway", "hermes", "profile", "delete", bot, "--yes", check=False)
            say(f"  {bot}: " + ("deleted for good; Hermes could not finish that alone" if done.returncode == 0 else
                                f"Hermes can't finish deleting it ({(text(done).strip().splitlines() or ['no answer'])[-1]})"))


def unpause_sandboxes() -> None:
    paused = [cid for cid, _ in sandboxes("paused", check=False)]
    if paused and sandbox_docker("unpause", *paused).returncode != 0:
        say(f"warning: the bots' sandboxes are still paused. Run: {CMD} apply")


def collect_browsers(folder: str, user: str) -> None:
    """Copy each bot's browser profile and downloads into a folder on sandbox-host. Their sandboxes must be
    stopped or paused. A bot can have an older sandbox too: the newest is copied last, so it wins."""
    if not (boxes := sandboxes()):
        return
    # Never more than all that was written in the sandboxes outside /root and /workspace.
    most = sum(int(n) for n in re.findall(r"^\d+$", text(sandbox_docker(
        "inspect", "--size", "--format", "{{.SizeRw}}", *[cid for cid, _ in boxes])), re.M))
    free = sandbox_host_sh("df -kP /var/lib/docker | awk 'NR == 2 {print $4}'")
    if free.isdigit() and int(free) * 1024 < most + LOW_DISK:
        die(f"not enough disk space to copy the bots' browsers and downloads: that can take {most / 1e9:.1f} GB, and there are\n"
            f"{int(free) * 1024 / 1e9:.1f} GB free where Docker keeps its data")
    for cid, profile in reversed(boxes):
        saved = sandbox_host_sh(SAVE_BROWSER, cid, f"{folder}/{profile}", user)
        if saved not in ("saved", "none", "kept"):
            die(f"could not copy {bot_label(profile)}'s browser and downloads ({saved})")


def git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True).stdout.rstrip("\n")
    except OSError:
        return ""


def survive_hangup() -> None:
    """A dropped SSH connection must not leave the family's bots stopped halfway: carry on without a terminal.
    When asked to stop, put things back first."""
    if hasattr(signals, "SIGHUP"):
        signals.signal(signals.SIGHUP, signals.SIG_IGN)
    signals.signal(signals.SIGTERM, lambda *_: sys.exit("stopped"))


def hermes_in_use() -> dict[str, str]:
    """The Hermes version of the data, and the digest that downloads exactly the gateway's image again."""
    ids = re.findall(r"^[0-9a-f]{12,64}$", text(compose("ps", "-aq", "gateway", check=False)), re.M)
    image = text(docker("inspect", "-f", "{{.Image}}", ids[0], check=False)).strip() if ids else ""
    digests = last_json(text(docker("image", "inspect", "-f", "{{json .RepoDigests}}", image, check=False)), []) if image else []
    state = last_json(in_tools("sh", "-c", "tr -d '\\n' < /opt/data/gateway_state.json", check=False, answers=True), {})
    return {"version": str(state.get("code_version") or "unknown"),
            "digest": next((d.partition("@")[2] for d in digests if d.startswith("nousresearch/hermes-agent@")), "")}


def backup_folder() -> Path:
    folder = ROOT / "backups"
    folder.mkdir(exist_ok=True)
    own_like_folder(folder)
    folder.chmod(0o700)
    if shutil.disk_usage(folder).free < LOW_DISK:
        die(f"the disk with {folder} is nearly full")
    return folder


def make_backup(final: bool = False, restart: bool = True) -> tuple[Path, dict]:
    """Write a complete backup and return its file and manifest."""
    env, family = read_env(), load_family(require_members=False)
    if "ADMIN_PASSWORD" not in env:
        die(f"nothing to back up: {ENV_FILE} has no logins yet")
    if "STACK_ID" not in env:
        env["STACK_ID"] = secrets.token_hex(16)
        set_env({"STACK_ID": env["STACK_ID"]})
    folder, now = backup_folder(), dt.datetime.now().astimezone()
    before, active = running_services(), []
    info = last_json(text(docker("info", "--format", "{{json .}}")), {})

    def as_before() -> None:
        with uninterrupted():
            sandbox_host_sh('rm -rf "$1"', BROWSER_COPY)
            if final and restart and active:  # an older Hermes deletes a sandbox that is off for ten minutes
                sandbox_docker("start", *active)
            unpause_sandboxes()
            if before and restart:
                if "gateway" in before:
                    say("starting Hermes again...")
                compose("start", *sorted(before), quiet=False, check=False)
            elif not before:
                compose("stop", check=False)

    with data_tools():  # first of all, because it keeps a second backup away
        out = BackupFile(folder / f"hermes-family-{now:%Y%m%d-%H%M%S}.tar")
        say("copying everything; Hermes is off meanwhile" + ("..." if final else
            " and the bots' sandboxes are paused (nothing in them is lost)..."))
        try:
            if final and "sandbox-host" in before:
                close_browsers([cid for cid, _ in sandboxes("running")])
            compose("stop", "door", "gateway", "door-auth", *(["signal"] if signal_enabled(env) else []))
            compose("up", "-d", "--no-recreate", "--wait", "sandbox-host")
            if active := [cid for cid, _ in sandboxes("running")]:
                sandbox_docker(*(["stop", "-t", "15"] if final else ["pause"]), *active)
            tidy()
            bots = count_data()
            if not bots:
                die("the bots' data could not be read")
            if damaged := [bot_label(p) for p, n in bots.items() if not n["intact"]]:
                say(f"  warning: the chat database of {', '.join(damaged)} is damaged; it is copied as it is")
            # What an earlier rebuild of the sandboxes saved and has not put back yet, then what they have now.
            if (copied := sandbox_host_sh('rm -rf "$1"; mkdir -p "$1" && chmod 700 "$1" && { [ ! -d "$2" ] || cp -a "$2/." "$1/"; } &&'
                                          ' echo ok', BROWSER_COPY, CARRYOVER)) != "ok":
                die(f"could not copy the browsers and downloads: {copied}")
            collect_browsers(BROWSER_COPY, desktop_user(tools_python(DESKTOP_USER, user="10000:10000", check=False)))
            sandbox_host_sh('find "$1"/*/browser-profile -type d \\( -name Cache -o -name "Code Cache" -o -name GPUCache -o -name '
                            '"*ShaderCache" -o -name "Dawn*Cache" \\) -prune -exec rm -rf {} +', BROWSER_COPY)  # refilled by itself
            screens = sandbox_host_sh('du -sk "$1" | cut -f1', BROWSER_COPY)
            using = hermes_in_use()
            accounts = last_json(in_tools("sh", "-c", "tr -d '\\n' < /data/signal/data/accounts.json", check=False, answers=True), {})
            manifest = {
                "format": FORMAT,
                "summary": f"{len(bots)} bots, Hermes {using['version']}",
                "when": f"{now:%d %b %H:%M}",
                "made_on": info["Name"],
                "final": final,
                "held": held(env),
                "made_at": now.isoformat(timespec="seconds"),
                "folder": str(ROOT),
                "stack_id": env["STACK_ID"],
                "commit": git("rev-parse", "HEAD"),
                "hermes": using,
                "arch": info["Architecture"],
                "bytes": sum(int(in_tools("du", "-s", "-B1", data, answers=True).split()[0]) for data, _ in DATA_SETS.values())
                + 1024 * (int(screens) if screens.isdigit() else 0),
                "bots": bots,
                "members": [m["name"] for m in family["member"]],
                "browsers": saved_browser_profiles(BROWSER_COPY, "browser-profile"),
                "signal_accounts": len(accounts.get("accounts", [])),
                "addresses": sum(machine_addresses().values(), []),
                "https": https_addresses(env),
            }
            out.add("manifest.json", [json.dumps(manifest, indent=1, ensure_ascii=False).encode()])
            out.add("env", [ENV_FILE.read_bytes()])
            out.add("family.toml", [FAMILY_FILE.read_bytes()])
            for member, (data, label) in DATA_SETS.items():
                out.add_folder(member, label, data, 'tar -C "$1" --numeric-owner --sparse --exclude=./.restore -I "gzip -1" -cf - .',
                               "exec", "-i", data_tools_name())
            out.add_folder("browsers.tar.gz", "browser logins and downloads", BROWSER_COPY,
                           'set -o pipefail; tar -C "$1" -cf - . | gzip -1', "compose", "exec", "-T", "sandbox-host")
            if final:
                set_hold(True)  # first the hold, then the file: a final backup never exists beside a live machine
            out.finish()
        except BaseException:
            out.discard()
            if final and not held(env):
                set_hold(False)
            say("\nthe backup did not finish.")
            restart = True
            as_before()
            raise
        as_before()
    return out.target, manifest


def cmd_backup(args: argparse.Namespace) -> None:
    survive_hangup()
    refuse_unfinished()
    was_on = "gateway" in running_services()
    path, manifest = make_backup(final=args.final, restart=not args.final)
    if args.final:
        with uninterrupted():
            write_private(RESTORED_FILE, json.dumps({"final_backup": path.name, "bots": manifest["bots"]}, indent=1))
            # Not just stopped: without containers there is no Start button that could wake them up without the hold.
            if compose("down", check=False).returncode != 0:
                say("warning: the containers are off, but could not be removed. Do that yourself: docker compose down")
    say("checking the file...")
    Backup(path).check()
    say(f"\nsaved {path} ({path.stat().st_size / 1e6:,.1f} MB)\n"
        f"It holds {totals(manifest['bots'])}, memories, files, downloads,\nkeys, browser logins,"
        + (" Signal accounts," if manifest["signal_accounts"] else "") + " .env and family.toml. It is not encrypted: keep it private.")
    for _, what, *advice in check_private():
        say("\n".join([f"warning: {what}", *(f"    {line}" for line in advice)]))
    if others := [line[3:] for line in git("status", "--porcelain").splitlines() if line[3:] != "family.toml"]:
        say(f"Not in it, because you changed or added them in this folder yourself: {', '.join(others)}")
    if args.final:
        say(f"\nThis machine is now off, and stays off: starting it would not turn Signal or Routines on.\n"
            f"Next: restore this file on the new machine, then run `{CMD} go-live` there.\n"
            f"To come back to this machine instead: {from_outside('go-live')}")
    elif "gateway" not in running_services():
        say("\nHermes is off" + ("" if was_on else ", as it was before") + ". " + (switched_off() or f"To turn it on: {CMD} apply"))
        if was_on:
            sys.exit(1)


# --- fitting a backup to this machine -------------------------------------------

# Settings in .env that belong to a machine, not to the family.
MACHINE_KEYS = ("BIND_IP", "FAMILY_BIND", "ADMIN_BIND", "FAMILY_PORT", "WEBAPP_PORT", "ADMIN_PORT",
                "DATA_DIR", "COMPOSE_FILE", "COMPOSE_PATH_SEPARATOR", "STACK_ID", "HERMES_DIGEST")
DATA_FOLDERS = ("hermes-data", "sandbox-images", "family-config", "door-state", "family-prefs", "signal-data")
MODEL_KEYS = ("MODEL_PROVIDER", "MODEL_BASE_URL", "MODEL_NAME", "MODEL_API_KEY", "MODEL_CONTEXT_LENGTH")
# What .env can have for one separate account (scripts/accounts.py), each with its name behind it: PORT_WIFE=9132.
# PHONE_ also for people without an account.
ACCOUNT_KEYS = ("LOGIN_PASSWORD", "SESSION_SECRET", "PORT", "HERMES_DIGEST", "HOLD", "ALLOW", "PHONE", "SIGNAL_SERVICE",
                "BOT_PHONE", "BOT_GROUP", *MODEL_KEYS)
VM_ADDRESS = "10.77.0.2"  # of the VM that vm.py makes; only the machine it runs on can open it
LINUX_DISKS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "bcachefs"}


def helper(*options: str, script: str, args: tuple[str, ...] = ()) -> str:
    """Run a small shell script in a throwaway container: this script may itself run in one, and then sees
    neither this machine's network nor its folders."""
    image = f"caddy:{read_env().get('CADDY_TAG') or '2-alpine'}"
    if docker("image", "inspect", image, check=False).returncode != 0:
        docker("pull", image)
    return text(docker("run", "--rm", *options, "--entrypoint", "sh", image, "-c", script, "sh", *args, check=False, answers=True))


def address_kind(address: str) -> str:
    ip = ipaddress.ip_address(address)
    if any(ip in ipaddress.ip_network(net) for net in ("100.64.0.0/10", "fd7a:115c:a1e0::/48")):
        return "Tailscale"
    return "loopback" if ip.is_loopback or ip.is_unspecified else "home network" if ip.is_private else "public"


def machine_addresses() -> dict[str, list[str]]:
    """This machine's IPv4 addresses by kind, the one it reaches the internet from first."""
    out = helper("--network", "host", script="ip -4 route get 1.1.1.1 2>/dev/null; ip -4 -o addr")
    kinds: dict[str, list[str]] = {}
    for interface, ip in [("", ip) for ip in re.findall(r" src ([0-9.]+)", out)] + re.findall(
            r"^\d+: (\S+) +inet ([0-9.]+)", out, re.M):
        if not re.match("docker|br-|veth|virbr|lxc|lxd|incus|podman|cni", interface) and ip not in kinds.setdefault(address_kind(ip), []):
            kinds[address_kind(ip)].append(ip)
    kinds.pop("loopback", None)
    return kinds


def who_answers(*urls: str) -> dict[str, str]:
    """For each address: the ID of the stack that answers there, "other" for anything else, "" for nothing."""
    out = helper("--network", "host", args=urls, script="""for u; do
        (printf '%s %s\\n' "$u" "$(curl -s --noproxy '*' -m 8 -w ' %{http_code}' "$u/_family/id" | tr -d '\\n' | tail -c 60)") &
        done; wait""")
    found = {}
    for url, answer, code in re.findall(r"^(\S+) (.*?) ?(\d{3})$", out, re.M):
        found[url] = "" if code == "000" else answer if re.fullmatch("[0-9a-f]{32}", answer) else "other"
    return {url: found.get(url, "") for url in urls}


def tailscale(question: str, *command: str) -> dict | None:
    """What this machine's Tailscale answers to a command, or None without Tailscale. When its command isn't here
    (this script can run in a container), its socket is asked the same question."""
    try:
        return json.loads(subprocess.run(["tailscale", *command], capture_output=True, timeout=10).stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        said = helper("--mount", "type=bind,src=/var/run/tailscale,dst=/ts,readonly", args=(question,),
                      script='curl -s -m 8 --unix-socket /ts/tailscaled.sock "http://local-tailscaled.sock/localapi/v0/$1"').strip()
        return {} if said == "null" else last_json(re.sub(r"\s*\n\s*", " ", said), None)


def https_addresses(env: dict[str, str]) -> list[dict] | None:
    """The https addresses that Tailscale on this machine forwards to the family Webapp; None: can't tell."""
    config = tailscale("serve-config", "serve", "status", "--json")
    if config is None:
        return None
    found = []
    for service, part in [("", config), *(config.get("Services") or {}).items()]:
        for address, web in (part.get("Web") or {}).items():
            host, _, port = address.rpartition(":")
            target = str(((web.get("Handlers") or {}).get("/") or {}).get("Proxy", "")).rstrip("/")
            if f"//{VM_ADDRESS}:" in target and port == "8443":  # vm.py's, for a look at a trial copy
                continue
            if (part.get("TCP") or {}).get(port, {}).get("HTTPS") and target.endswith(f":{env.get('WEBAPP_PORT') or 9121}"):
                found.append({"url": f"https://{host}" + ("" if port == "443" else f":{port}"), "service": service, "target": target})
    if found:
        tags = ((tailscale("status?peers=false", "status", "--json", "--peers=false") or {}).get("Self") or {}).get("Tags") or []
        found[0]["tags"] = tags
    return found


def network_shares(folder: Path) -> list[str]:
    """Names of the Samba shares (CasaOS makes them open to the whole home network) that include this folder."""
    config = helper("--mount", "type=bind,src=/etc/samba,dst=/samba,readonly", script="cat /samba/*.conf 2>/dev/null")
    shares = []
    for name, body in re.findall(r"^\s*\[([^\]]+)\]([^\[]*)", config, re.M):
        path = re.search(r"^\s*path\s*=\s*(/.*?)\s*$", body, re.M)
        if path and folder.is_relative_to(path[1]):
            shares.append(name)
    return shares


def ports_in_use() -> set[int]:
    return {int(p) for p in re.findall(r"^tcp\s.*?:(\d+)\s", helper("--network", "host", script="netstat -tln"), re.M)}


def fit_addresses(env: dict[str, str]) -> dict[str, str]:
    """What to change in these settings where they name an address this machine doesn't have."""
    here, change = machine_addresses(), {}
    wanted = {key: env[key] for key in ("BIND_IP", "FAMILY_BIND", "ADMIN_BIND") if env.get(key)}
    if VM_ADDRESS in sum(here.values(), []):
        change = {key: VM_ADDRESS for key in {"BIND_IP", *wanted} if wanted.get(key) != VM_ADDRESS}
        if change:
            say(f"  address: {VM_ADDRESS}, this VM's own. Only the machine it runs on can open it, and Tailscale there leads the\n"
                "    family to it")
        wanted = {}
    kinds = {key: address_kind(value) for key, value in wanted.items()}
    while "Tailscale" in kinds.values() and "Tailscale" not in here and sys.stdin.isatty():
        if input("  The family reaches Hermes over Tailscale, and this machine has no Tailscale address. Set it up now\n"
                 "  (https://tailscale.com/download/linux, then `sudo tailscale up`) and press Enter to look again,\n"
                 "  or type `skip`: ").strip().lower() == "skip":
            break
        here = machine_addresses()
    for key, old in wanted.items():
        if kinds[key] == "loopback" or old in sum(here.values(), []):
            continue
        change[key] = new = here[kinds[key]][0] if kinds[key] in here and kinds[key] != "public" else "127.0.0.1"
        if new == "127.0.0.1":
            say(f"  address: no {kinds[key]} address here, so for now only this machine itself can open the Webapp. Put the\n"
                f"    address to use in {key} in .env and run `{CMD} apply`. (It was {old}.)")
        else:
            say(f"  address: {new}, this machine's {kinds[key]} address (it was {old})")
    door = {**wanted, **change}
    if "public" in here and (door.get("FAMILY_BIND") or door.get("BIND_IP") or "0.0.0.0") == "0.0.0.0":
        change["FAMILY_BIND"] = new = (here.get("Tailscale") or here.get("home network") or ["127.0.0.1"])[0]
        say(f"  address: {new} only, because this machine is directly on the internet ({here['public'][0]}); FAMILY_BIND in .env")
    return change


def fit_ports(env: dict[str, str]) -> dict[str, str]:
    """Other ports for this stack where something else on this machine uses them."""
    change = {}
    if "net" not in running_services():  # otherwise the ports are in use by this very stack
        taken = ports_in_use()
        for key, default in (("FAMILY_PORT", 8080), ("WEBAPP_PORT", 9121), ("ADMIN_PORT", 9120)):
            port = old = int(env.get(key) or default)
            while port in taken:
                port += 1
            taken.add(port)
            if port != old:
                change[key] = str(port)
                say(f"  port: {port} instead of {old}, which something else on this machine uses ({key} in .env)")
    return change


def data_folder_problem(folder: Path) -> str:
    """Why Docker can't keep the data in this folder; "" when it can."""
    if not re.fullmatch(r"/[\w./ @+-]+", str(folder)):
        return "its path has characters Docker can't use"
    name = "hermes-family-probe"
    marker = folder / f".probe-{secrets.token_hex(8)}"
    marker.touch()
    docker("volume", "create", "-o", "type=none", "-o", "o=bind", "-o", f"device={folder}", name, check=False)
    seen = helper("-v", f"{name}:/probe:ro", script="ls -A /probe; grep ' /probe ' /proc/self/mountinfo")
    docker("volume", "rm", name, check=False)
    marker.unlink()
    disk = re.search(r" /probe .* - (\S+) ", seen)
    if marker.name not in seen or not disk:
        return "Docker doesn't see this folder"
    if disk[1] not in LINUX_DISKS:
        return f"it is on a {disk[1]} disk, where databases and Docker's own files are not safe"
    return ""


def on_docker_desktop() -> bool:
    """There, containers run in a VM: they see neither this machine's network nor a disk that is fit for databases."""
    return "Docker Desktop" in text(docker("info", "--format", "{{.OperatingSystem}}"))


def choose_storage(docker_storage: bool) -> tuple[dict[str, str | None], list[str]]:
    """Where a new stack keeps its data: DATA_DIR for .env, and the compose files that go with it."""
    if not docker_storage and on_docker_desktop():
        say("  data: in Docker Desktop's own storage (it can't keep databases in a folder of this machine)")
        docker_storage = True
    files = [f for f in compose_files(read_env()) if f != DATA_DIR_FILE]
    if docker_storage:
        return {"DATA_DIR": None}, files
    folder = ROOT / "data"
    folder.mkdir(mode=0o700, exist_ok=True)
    folder.chmod(0o700)  # nobody else on this machine gets to the files below
    if problem := data_folder_problem(folder):
        die(f"the data can't be kept in {ROOT}: {problem}.\nUse a folder on a normal Linux disk (ext4, xfs, btrfs), "
            "or add --docker-storage to keep the data in Docker's own storage.")
    if helper("-v", f"{folder}:/data:ro", script="ls -A /data/hermes-data 2>/dev/null").strip():
        die(f"{folder} already holds a family's data, though Docker has no record of it. To use that data, run\n"
            f"`{CMD} apply` here; to restore over it, do that first. Or move it away and try again.")
    # As Docker makes its own volumes. Nobody else can get to them: the folder around them is private.
    helper("-v", f"{folder}:/data", script='cd /data && mkdir -p "$@" && chmod 755 "$@"', args=DATA_FOLDERS)
    say(f"  data: {folder}")
    return {"DATA_DIR": str(folder)}, [files[0], DATA_DIR_FILE, *files[1:]]


def other_folder(label: str) -> str:
    """Another folder on this machine that containers with this label were set up from; "" when there is none."""
    rows = text(docker("ps", "-a", "--filter", f"label={label}", "--format", '{{.Label "com.docker.compose.project.working_dir"}}'))
    for folder in {line.strip() for line in rows.splitlines()} - {"", "/work", str(ROOT)}:
        if helper("--mount", f"type=bind,src={folder},dst=/a,readonly", "--mount", f"type=bind,src={ROOT},dst=/b,readonly",
                  script="[ /a -ef /b ] && echo same").strip() != "same":  # through a link it has another name
            return folder
    return ""


def refuse_other_stack() -> None:
    """Only one hermes-family can run on a machine; stop before touching one from another folder."""
    if folder := other_folder("com.docker.compose.project=hermes-family"):
        die(f"this machine already has a hermes-family stack, set up from {folder}. Restore into that folder, or\n"
            f"remove that stack first. This deletes its chats and files:\n    cd {shlex.quote(folder)} && docker compose down -v\n"
            "and then the data/ folder in there, if it has one.")


def disk(*mount: str, folder: str = "/") -> tuple[int, int]:
    """(size, free) in bytes of the disk behind a folder, as a container sees it."""
    row = re.findall(r"^\S+ +(\d+) +\d+ +(\d+) ", helper(*mount, script=f"df -kP {folder}"), re.M)
    return (int(row[-1][0]) * 1024, int(row[-1][1]) * 1024) if row else (0, 0)


def check_space(data: int, hermes: list[str], data_dir: str | None, sandboxes: bool = False) -> None:
    """`hermes`: the images that this needs; only what isn't here yet takes space. `sandboxes`: their image, which is with the data."""
    images = sum(7_500_000_000 for image in dict.fromkeys(hermes) if docker("image", "inspect", image, check=False).returncode != 0)
    data += 5_000_000_000 if sandboxes else 0
    docker_disk = disk()
    data_disk = disk("-v", f"{data_dir}:/data:ro", folder="/data") if data_dir else docker_disk
    needs = [(docker_disk, images + data)] if data_disk == docker_disk else [(docker_disk, images), (data_disk, data)]
    for (size, free), need in needs:
        if size and free < need + LOW_DISK:
            die(f"not enough disk space: this needs about {(need + LOW_DISK) / 1e9:.0f} GB free and there are {free / 1e9:.0f} GB "
                f"({'in ' + data_dir if data_dir and need == data else 'where Docker keeps its data'})")


def settings_from(theirs: str, ours: dict[str, str | None]) -> str:
    """The backup's .env with this machine's own values for whatever belongs to the machine. Each key ends up
    there once: Compose would use the last of two, and accepts forms that are easy to miss."""
    lines, seen = [], set()
    raw = {found[1]: found[2].strip() for line in lines_of(theirs) if (found := ENV_LINE.match(line))}
    for line in lines_of(theirs):
        key = found[1] if (found := ENV_LINE.match(line)) else None
        if key is None:
            lines.append(line)
        elif key not in seen and key not in ours and (key == "COMPOSE_PROFILES" or not key.startswith(("COMPOSE_", "DOCKER_"))):
            lines.append(f"{key}={raw[key]}")
        elif key not in seen and ours.get(key) is not None:
            lines.append(f"{key}={ours[key]}")
        seen.add(key)
    return "\n".join([*lines, *[f"{k}={v}" for k, v in ours.items() if k not in seen and v is not None]]) + "\n"


def of_accounts(env: dict[str, str]) -> dict[str, str]:
    """The lines of .env that belong to the separate accounts of this folder, if there are any."""
    names = [key[5:] for key in env if key.startswith("PORT_")]
    own = {f"{key}_{name}" for key in ACCOUNT_KEYS for name in names} | {"ACCOUNTS_DIR", "ACCOUNT_MEMORY"}
    return {key: value for key, value in env.items() if names and (key in own or key.startswith("PHONE_"))}


def of_other_accounts(theirs: dict[str, str], ours: dict[str, str]) -> list[str]:
    """What a backup's .env says about separate accounts that were in that folder. Their data is not in it, so these lines stay
    out: a port alone would pass for an account here. But the passwords are the shared family's too, and the list of people is
    worth having, as long as there is none here (`ours`: the lines of the accounts that are here)."""
    lines = [key for key in of_accounts(theirs) if not key.startswith(("LOGIN_PASSWORD_", "PHONE_"))]
    return [*lines, *(key for key in theirs if ours and key.startswith("PHONE_"))]


# --- restore -------------------------------------------------------------------


def version_number(version: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", version)[:3]]


def hermes_image(wanted: dict, tag: str, variant: str = "") -> str:
    """The image with the Hermes version a backup was made with, or that of the tag: these compose files need Hermes 1.0.
    An older kind of backup has no digest, but each version has its own tag."""
    name, version, digest = "nousresearch/hermes-agent", wanted.get("version", "unknown"), wanted.get("digest", "")
    if version_number(version) < [1]:
        return f"{name}:{tag}{variant}"
    return f"{name}@{digest}" if re.fullmatch("sha256:[0-9a-f]{64}", digest) else f"{name}:v{version}{variant}"


def get_hermes(wanted: dict, tag: str, variant: str = "") -> str:
    """Download the Hermes version a backup was made with. Returns HERMES_DIGEST for .env ("" = whatever the tag
    gives). `variant`: "-desktop" for the image with a Screen, of which `wanted` then has no digest."""
    name, version, digest = "nousresearch/hermes-agent", wanted.get("version", "unknown"), wanted.get("digest", "")
    exact = hermes_image(wanted, tag, variant)
    tag += variant
    if version_number(version) >= [1]:
        say(f"getting Hermes {version}, the version in the backup...")
        if (docker("image", "inspect", exact, check=False).returncode == 0
                or docker("pull", exact, quiet=False, check=False).returncode == 0):
            known = last_json(text(docker("image", "inspect", "-f", "{{json .RepoDigests}}", exact, check=False)), [])
            if digest := digest or next((d.partition("@")[2] for d in known if d.startswith(name + "@")), ""):
                return f"@{digest}"
        say(f"  exactly that Hermes {version} can't be downloaded; taking `{tag}` instead")
    if docker("image", "inspect", f"{name}:{tag}", check=False).returncode != 0:
        say(f"getting Hermes (`{tag}`)...")
        if docker("pull", f"{name}:{tag}", quiet=False, check=False).returncode != 0:
            die("could not download Hermes; nothing was changed")
    found = re.search(r"v(\d+\.\d+\.\d+)", text(docker("run", "--rm", "--entrypoint", "hermes", f"{name}:{tag}", "--version", check=False)))
    if found and version_number(found[1]) < version_number(version):
        die(f"`{tag}` is Hermes {found[1]}, older than the {version} this data is from, and an older Hermes can't open it.\n"
            "Nothing was changed. Set a newer HERMES_TAG in .env and try again.")
    if found and version_number(version) and found[1] != version:
        say(f"  this also updates Hermes, from {version} to {found[1]}")
    return ""


def unpack(backup: Backup, member: str, label: str, *command: str) -> None:
    """Feed one member of the backup to `docker <command>`."""
    with backup.open(member) as source, tempfile.TemporaryFile() as said:
        proc = subprocess.Popen(["docker", *command], cwd=ROOT, stdin=subprocess.PIPE, stdout=said, stderr=said)
        try:
            for piece in chunks(source, label):
                proc.stdin.write(piece)
            proc.stdin.close()
            code = proc.wait()
        except BrokenPipeError:
            code = proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        said.seek(0)
        if code != 0:
            die(f"unpacking the {label} failed:\n{said.read().decode(errors='replace').strip()[-1000:]}")


def data_differences(wanted: dict[str, dict], found: dict[str, dict]) -> list[str]:
    out = []
    for bot, w in wanted.items():
        f = found.get(bot)
        if f is None:
            out.append(f"{bot_label(bot)} is missing")
        elif w["intact"] and not f["intact"]:
            out.append(f"{bot_label(bot)}'s chat database is damaged")
        else:
            out += [f"{bot_label(bot)} has {f[what]} of {w[what]} {what}" for what in ("chats", "messages", "routines")
                    if f[what] != w[what]]
    return out


def used_since(restored: dict) -> list[str]:
    """What people wrote on a copy on hold since it was restored, or since its final backup."""
    then, found = restored.get("bots") or {}, []
    for bot, now in count_data().items():
        if not now["intact"]:
            found.append(f"{bot_label(bot)}: unknown, its chats can't be read")
        elif (new := now["messages"] - then.get(bot, {}).get("messages", 0)) > 0:
            found.append(f"{bot_label(bot)}: {new} message{'s' * (new != 1)}")
    return found


def read_restored() -> dict:
    try:
        return json.loads(RESTORED_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def finish_restore() -> str:
    """The command that a restore needs which was cut off here, by a power cut for example; or nothing."""
    file = read_restored().get("restoring")
    return f"{CMD} restore {shlex.quote(file)} {ACCOUNT.get('ACCOUNT', '')}".rstrip() if file else ""


def refuse_unfinished() -> None:
    """Half of a backup must never start."""
    if again := finish_restore():
        die(f"a restore was cut off here, so the data is not complete. Run it again:\n    {again}")


def note_unfinished(file: str | None) -> None:
    """Until `settle`, or until everything is as it was before."""
    left = {key: value for key, value in read_restored().items() if key != "restoring"}
    write_private(RESTORED_FILE, json.dumps({**left, **({"restoring": file} if file else {})}, indent=1))


def undo_swap(folders: list[str]) -> bool:
    return all([docker("exec", "-u", "0", data_tools_name(), "/opt/hermes/.venv/bin/python", "-c", SWAP, "out", folder,
                       check=False).returncode == 0 for folder in folders])


def find_settings(backup: Backup) -> tuple[str, str]:
    """(.env, family.toml) that belong to a backup: inside it, or for the older kind beside it or here."""
    if backup.tar:
        return backup.read("env"), backup.read("family.toml")
    for folder in (backup.path.parent, backup.path.parent.parent, ROOT):
        env, family = folder / ".env", folder / "family.toml"
        if family.is_file() and env.is_file() and "ADMIN_PASSWORD" in parse_env(lines_of(env.read_text(encoding="utf-8"))):
            say(f"  this older kind of backup has no settings in it; using .env and family.toml from {folder}")
            return env.read_text(encoding="utf-8"), family.read_text(encoding="utf-8")
    die(f"{backup.path.name} is an older kind of backup, without .env and family.toml. Copy both from the old machine's\n"
        f"hermes-family folder to {backup.path.parent} and try again. If they are gone: `{CMD} init` here makes new\n"
        "logins (use the same names for the members), then try again.")


def cmd_restore(args: argparse.Namespace) -> None:
    survive_hangup()
    backup = Backup(Path(args.file).expanduser().resolve())
    old, env, tried = backup.manifest, read_env(), read_restored()
    docker("version")
    refuse_if_busy()
    refuse_other_stack()
    installed = DATA_VOLUME in text(docker("volume", "ls", "-q", answers=True)).split()
    if installed and "ADMIN_PASSWORD" not in env:
        die(f"this machine already holds a family's data (Docker volume {DATA_VOLUME}), and this folder has no .env\n"
            f"for it. Restore from the folder it was set up in, or put its .env back here; if it isn't needed any more,\n"
            "delete it: docker volume rm " + " ".join(f"hermes-family_{v}" for v in (*DATA_FOLDERS, "sandbox-daemon", "sandbox-run")))
    live = installed and not held(env)
    # Only a backup of this very stack goes back into a live one as it is. Anything else may still be running
    # somewhere, so it starts on hold; so does a backup made on hold, with its Routines paused. An older kind of
    # backup doesn't say where it is from.
    ours = bool(backup.tar) and old.get("stack_id") == env.get("STACK_ID")
    hold = not live or not ours or bool(old.get("held"))
    new_env, new_family = find_settings(backup) if hold or args.settings else ("", "")

    say(f"\n{old['when']}: {old['summary']}" + (f", from {old['made_on']}" if "made_on" in old else "")
        + (" (final)" if old.get("final") else ""))
    if shares := network_shares(ROOT):
        say(f"  warning: this folder is inside the network share {', '.join(shares)}. Whoever can open that share can read the\n"
            "    family's chats and passwords. Better stop sharing it, or use a folder outside it.")
        if not args.yes and not ask_yes("  Go on anyway?", False):
            die("cancelled, nothing was changed")
    if live:
        say("\nThis machine's stack is live. Everything in it is replaced by the backup"
            + (" and then stays on hold, because " + ("it was on hold when this backup was made" if ours else
               "the backup is from another stack" if backup.tar else
               "this older kind of backup doesn't say which machine it is from") if hold else "")
            + (".\n--no-backup: what it holds now is lost." if args.no_backup else ".\nWhat it holds now is saved to backups/ first."))
        if not args.yes and input("Type 'restore' to continue: ").strip() != "restore":
            die("cancelled, nothing was changed")
    elif installed:
        with data_tools():
            used = used_since(tried)
        if used:
            say("\nWritten here since it was restored or backed up, and gone after this:\n  " + "\n  ".join(used))
            if not args.yes and not ask_yes("Go on?", False):
                die("cancelled, nothing was changed")
    say("checking the backup...")
    backup.check()

    storage, files = ({}, compose_files(env)) if installed else choose_storage(args.docker_storage)
    size = int(old.get("bytes") or backup.path.stat().st_size * 3)
    theirs = parse_env(lines_of(new_env))
    wanted = old.get("hermes", {}), theirs.get("HERMES_TAG") or env.get("HERMES_TAG") or "latest"
    check_space(size, [hermes_image(*wanted)], storage.get("DATA_DIR") or env.get("DATA_DIR"), sandboxes=not installed)
    digest = get_hermes(*wanted)
    settings: dict[str, str | None] = {"HERMES_DIGEST": digest or None}
    if new_env:
        mine = {k: env.get(k) for k in MACHINE_KEYS if installed} | storage
        # An address that was only a stand-in (this machine alone) is worked out again from the backup's.
        for key in ("BIND_IP", "FAMILY_BIND", "ADMIN_BIND", "FAMILY_PORT", "WEBAPP_PORT", "ADMIN_PORT"):
            if mine.get(key) in (None, "", "127.0.0.1") and not (installed and theirs.get(key) == VM_ADDRESS):
                mine[key] = theirs.get(key)
        known = {k: v for k, v in mine.items() if v}
        mine |= fit_addresses(known) | fit_ports(known)
        mine["STACK_ID"] = env["STACK_ID"] if installed and "STACK_ID" in env else secrets.token_hex(16)
        accounts = of_accounts(env)
        settings = {**dict.fromkeys(MACHINE_KEYS), **mine, **settings, **dict.fromkeys(of_other_accounts(theirs, accounts)), **accounts}
    before = (ENV_FILE.read_text(encoding="utf-8"), FAMILY_FILE.read_text(encoding="utf-8")) if ENV_FILE.exists() else None

    def use_settings() -> None:
        if new_env:
            if before and before != (new_env, new_family):
                kept = ROOT / "backups" / f"settings-before-{dt.datetime.now():%Y%m%d-%H%M%S}"
                kept.mkdir(mode=0o700, parents=True)
                for name, content in zip((".env", "family.toml"), before):
                    write_private(kept / name, content)
            write_private(ENV_FILE, settings_from(new_env, settings))
            if of_accounts(env):  # family.toml is theirs too, and they may have changed it since
                here = load_family(require_members=False)["member"]
                write_members([*here, *[m for m in tomllib.loads(new_family).get("member", []) if m["name"] not in [h["name"] for h in here]]])
            else:
                write_private(FAMILY_FILE, new_family)
        else:
            set_env(settings)
        use_compose_files([*[f for f in files if f != HOLD_FILE], *([HOLD_FILE] if hold else [])])

    restored = {"backup": backup.path.name, "restored_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "manifest": old, "same": "bots" in old,
                "old_addresses": old.get("addresses") or [a for a in (theirs.get("BIND_IP"),) if a],
                "old_port": theirs.get("WEBAPP_PORT") or "9121"}
    replaced, was_running, in_place = None, "gateway" in running_services(), False

    def settle(found: dict[str, dict]) -> None:  # the data is in: from here on nothing is undone
        nonlocal in_place
        if installed:
            use_settings()
        restored["bots"] = found
        write_private(RESTORED_FILE, json.dumps(restored, indent=1))
        in_place = True

    if live and not args.no_backup:
        say("\nsaving what is here now...")
        replaced, _ = make_backup(restart=False)
    try:
        if replaced:
            say(f"  {replaced}")
            Backup(replaced).check()
            check_space(size, [], env.get("DATA_DIR"))  # with what is left now
        if not installed:
            use_settings()   # on hold and with the data in its place, before Docker creates anything
            note_unfinished(str(backup.path))
        elif hold:
            set_hold(True)
        say("\nunpacking...")
        compose("up", "-d", "--build", "--wait", "sandbox-host")
        with data_tools():
            put_data_in(backup, settle)
        say(f"  arrived: {totals(restored['bots'])}" + (", the same as in the backup" if "bots" in old else ""))
        say("")
        apply_family(args)
    except BaseException:
        if in_place:
            say(f"\nThe backup's data is in place, but starting everything did not finish. To go on:\n    {from_outside('apply')}")
        elif installed and read_restored().get("restoring"):
            say("\nNot everything could be put back, so Hermes stays off. To go on, run the same command again.")
        elif installed:
            with uninterrupted():
                for file, content in zip((ENV_FILE, FAMILY_FILE), before):
                    write_private(file, content)
                say("\nnothing was replaced." + (" Starting Hermes again..." if was_running else ""))
                if was_running:
                    compose("up", "-d", "--no-recreate", quiet=False, check=False)
        raise
    ok = check_everything()
    restored["bots"] = last_json(gateway_python(COUNT, answers=True), restored["bots"])  # later messages are people's own
    write_private(RESTORED_FILE, json.dumps(restored, indent=1))
    webapp, go_live, in_vm = addresses(read_env())[1], from_outside("go-live"), read_env().get("BIND_IP") == VM_ADDRESS
    again = "`sudo hermes-vm move`" if in_vm else "move.sh"
    if not hold:
        say("\nRestored, and live." + (f" What it replaced is in {replaced}" if replaced else ""))
    elif old.get("final"):
        say(f"\nEverything is here, on hold. Look around at {webapp}, then turn it on:\n    {go_live}")
    else:
        say(f"\nThis is a trial copy at {webapp}. The old machine stays the real one: chats here are replaced later.\n"
            f"When it looks right, move for good: run {again} again and choose `f`, the final backup. (By hand: `./family\n"
            "backup --final` on the old machine, then restore that file here.) After that, or right now if the old\n"
            f"machine is gone for good:\n    {go_live}")
    if hold and in_vm:
        say("Only the machine the VM runs on can open that address. `sudo hermes-vm check` there shows how to look at it from\n"
            "another device.")
    if not ok:
        sys.exit(1)


def put_data_in(backup: Backup, settle) -> None:
    """Unpack beside the current data, compare, and only then swap. `settle` gets what every bot has now and makes
    it final; whatever goes wrong before that, everything is put back as it was."""
    folders = {member: DATA_SETS[member] for member in DATA_SETS if member in backup.files}
    running: list[str] = []
    cut_off = read_restored().get("restoring")
    tidy()
    try:
        for member, (folder, label) in folders.items():
            in_tools("sh", "-c", 'mkdir "$1/.restore" "$1/.restore/new" && chmod 700 "$1/.restore" && cd "$1/.restore/new" &&'
                                 ' chown --reference="$1" . && chmod --reference="$1" .', "sh", folder)
            unpack(backup, member, label, "exec", "-i", data_tools_name(), "tar", "-C", f"{folder}/.restore/new",
                   "--numeric-owner", "-xpzf", "-")
        if backup.tar:
            sandbox_host_sh('rm -rf "$1"; mkdir -p "$1" && chmod 700 "$1"', ARRIVED)
            unpack(backup, "browsers.tar.gz", "browser logins and downloads", "compose", "exec", "-T", "sandbox-host",
                   "tar", "-C", ARRIVED, "-xzf", "-")
        close_browsers([cid for cid, _ in sandboxes("running")])
        compose("stop", "door", "gateway", "door-auth", *(["signal"] if signal_enabled(read_env()) else []), check=False)
        unpause_sandboxes()
        running = [cid for cid, _ in sandboxes("running")]
        if boxes := [cid for cid, _ in sandboxes()]:
            sandbox_docker("stop", "-t", "15", *boxes)
        note_unfinished(str(backup.path))
        for folder, _ in folders.values():
            tools_python(SWAP, "in", folder)
        found = count_data()
        if problems := data_differences(backup.manifest.get("bots") or {}, found):
            die("the data that arrived is not what the backup says:\n  " + "\n  ".join(problems))
        if boxes and not backup.tar:  # an older kind of backup, without browser logins: keep those that are here
            collect_browsers(CARRYOVER, desktop_user(tools_python(DESKTOP_USER, user="10000:10000", check=False)))
        with uninterrupted():
            if boxes and sandbox_docker("rm", "-f", *boxes).returncode != 0 and sandboxes():
                die("a bot's sandbox could not be removed, and it would go on using the old files")
            settle(found)
            if backup.tar and (moved := sandbox_host_sh('rm -rf "$2" && mv "$1" "$2" && echo ok', ARRIVED, CARRYOVER)) != "ok":
                say(f"  warning: the browser logins and downloads of the backup can't be put back: {moved or 'no answer'}")
    except BaseException:
        with uninterrupted():
            if undo_swap([folder for folder, _ in folders.values()]):
                note_unfinished(cut_off)
            sandbox_host_sh('rm -rf "$1"', ARRIVED)
            if running:
                sandbox_docker("start", *running)
        raise
    tidy()


# --- going live ----------------------------------------------------------------


def switched_off() -> str:
    """Says so when a final backup turned this machine off for good."""
    backup = read_restored().get("final_backup")
    what, name = ("this account", f" {ACCOUNT['ACCOUNT']}") if ACCOUNT else ("this machine", "")
    return f"The final backup {backup} switched {what} off; leave it off. To come back to it: {CMD} go-live{name}" if (
        backup and held(read_env())) else ""


def refuse_on_hold() -> None:
    if held(read_env()):
        die(f"this copy is on hold, so Signal is off here. `{CMD} go-live` ends that.")


def confirm(question: str, word: str) -> None:
    if input(f"{question}\nType '{word}' to continue: ").strip() != word:
        die("cancelled, nothing was changed")


def other_machine(restored: dict, own_id: str) -> str:
    """Where Hermes still answers on the machine that a backup came from; "" when it doesn't."""
    here = sum(machine_addresses().values(), [])
    port = restored.get("old_port") or "9121"
    old = [f"http://{ip}:{port}" for ip in restored.get("old_addresses") or [] if ip not in here]
    shared = [route["url"] for route in ((restored.get("manifest") or {}).get("https") or []) + (https_addresses(read_env()) or [])]
    answers = who_answers(*old, *dict.fromkeys(shared))
    # An https address can lead to anything that is up; only another family's ID there means the other machine.
    return next((url for url, who in answers.items() if who not in ("", own_id) and (who != "other" or url in old)), "")


STILL_ON = """It must be off first: Signal loses messages and every
Routine runs twice when both are live. On that machine run:
    {back_up}
It keeps that machine off. Then restore that file here, so nothing is left behind, or run this again to go live
without its newest chats. (If something else answers there: --force.)"""


def confirm_takeover(restored: dict, back_up: str = "./family backup --final") -> None:
    """For a copy that isn't from a final backup: newer chats may be on the other machine, and it may still be on."""
    if restored.get("final_backup"):
        say(f"\nThis machine was switched off by a final backup ({restored['final_backup']}). If the other machine went live\n"
            f"since, its newer chats are only there. Turn it off with `{back_up}` there, and restore that file\n"
            "here to bring them along.")
    elif restored.get("manifest"):
        say(f"\nThe backup this copy was made from ({restored.get('backup')}) is not a final one: whatever happened on the old\n"
            f"machine after it is not here, and that machine may still be on. Turn it off with `{back_up}` there,\n"
            "and restore that file here to bring everything along.")
    confirm("\nIs the other machine off, and should this one take over with what it has?", "go live")


def resume_everything(final: bool, force: bool) -> dict[str, dict]:
    """Undo the hold in every bot's data, while Hermes is off. What each bot had waiting."""
    with data_tools():
        tidy()
        # After a final backup, a Routine that was missed during the move still runs, late. Otherwise the other
        # machine ran it already: skip those, also the ones that were never paused here (going back).
        if not final:
            in_tools("family-hold", check=False)
        done = last_json(in_tools("family-hold", "resume", *([] if final else ["--skip-missed"]), check=False), {})
    failed = {bot: r["error"] for bot, r in done.items() if "error" in r}
    if (failed or not done) and not force:
        die("not everything could be turned on again:\n  " + ("\n  ".join(f"{bot_label(b)}: {e}" for b, e in failed.items())
            or "no answer") + "\nThis copy stays on hold. Add --force to go live without these.")
    return done


def tell_resumed(done: dict[str, dict], final: bool) -> None:
    for bot, result in done.items():
        for name, due in result.get("late", []):
            say(f"  {bot_label(bot)}: '{name}' was due {clock(due)}, during the move; it runs now")
        for name, due in result.get("skipped", []):
            say(f"  {bot_label(bot)}: '{name}' was due {clock(due)}; skipped, it runs again at its next time")
        for name, due in result.get("over", []):
            say(f"  {bot_label(bot)}: '{name}' was meant for {clock(due)}, once; it does not come again here")
        if count := result.get("messages"):
            say(f"  {bot_label(bot)}: {count} message{'s were' if count > 1 else ' was'} still waiting for an answer when the backup was made; "
                + ("the bot answers now" if final else "the other machine had them, so the bot doesn't answer them here"))
        if result.get("sign_ins") and not final:
            say(f"  {bot_label(bot)}: a service or model that needs a web sign-in may ask for it again, because the other machine\n"
                "    has renewed it since")


def cmd_go_live(args: argparse.Namespace) -> None:
    survive_hangup()
    refuse_if_busy()
    refuse_unfinished()
    env, restored = read_env(), read_restored()
    if not held(env):
        say("This machine is live already. Checking it:\n")
        sys.exit(0 if check_everything() else 1)
    refuse_beside_accounts()
    manifest = restored.get("manifest") or {}
    final = bool(manifest.get("final")) and not restored.get("went_live")

    say("looking for the other machine...")
    if (url := other_machine(restored, env.get("STACK_ID", ""))) and not args.force:
        die(f"Hermes still answers on the other machine ({url}). " + STILL_ON.format(back_up="./family backup --final"))
    if not final and not args.force:
        confirm_takeover(restored)

    say("turning everything on...")
    compose("stop", "door", "gateway", "door-auth", check=False)
    try:
        done = resume_everything(final, args.force)
        set_hold(False)
    finally:
        with uninterrupted():
            compose("up", "-d", "--build", "--remove-orphans", quiet=False, check=False)
    restored["went_live"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    write_private(RESTORED_FILE, json.dumps(restored, indent=1))
    wait_for_gateway()
    configure_signal(env)
    tell_resumed(done, final)
    say("")
    ok = check_everything()
    say("\nThis machine is live." if ok else "\nThis machine is live, with the problems above.")
    if manifest:
        back = "`sudo hermes-vm backup --final`" if env.get("BIND_IP") == VM_ADDRESS else f"`{CMD} backup --final` here"
        say(f"The way back: {back}, which also keeps this machine off, then `{CMD} go-live` on the\n"
            "old one. To take along what was said here, restore that file there before you go live.\n"
            "Keep the old machine's copy for a week or two. After that delete it, because it still holds the family's keys and\n"
            "chats: `docker compose down -v` in its folder, then the folder itself. The same goes for the files in backups/.")
    sys.exit(0 if ok else 1)


def clock(when: str) -> str:
    try:
        return f"{dt.datetime.fromisoformat(when).astimezone():%d %b %H:%M}"
    except (TypeError, ValueError):
        return "earlier"


# --- the checklist -------------------------------------------------------------
#
# Each check below gives rows: (state, what, lines of advice...). The states: ok, fail, held (off on purpose
# until go-live), you (a step only a person can do) and skip.

CHECKS = ROOT / "scripts" / "checks"  # what runs inside the gateway
ASK = "Health check. Reply with the word OK and nothing else."
# Prints "<bot> <chat> <answered or silent>" for every chat a check made (question $1), also one that was cut off.
# "answered" counts since time $2: Docker can lose what a chat printed, but not what is in the bot's database.
OWN_CHATS = r"""
import glob, os, re, sqlite3, sys
for home in ["/opt/data", *glob.glob("/opt/data/profiles/*")]:
    if os.path.exists(home + "/state.db"):
        db = sqlite3.connect(f"file:{home}/state.db?mode=ro", uri=True, timeout=20)
        for chat, started in db.execute("select id, started_at from sessions where source = 'tool' and id in"
                                        " (select session_id from messages where role = 'user' and content = ?)", sys.argv[1:2]).fetchall():
            said = db.execute("select content from messages where role = 'assistant' and session_id = ?", (chat,)).fetchall()
            fine = float(started or 0) > float(sys.argv[2]) and re.search(r"\bOK\b", str(said), re.I)
            print("default" if home == "/opt/data" else os.path.basename(home), chat, "answered" if fine else "silent")
"""
LOST = "no proper reply (nothing came back)"


def check_script(name: str | Path, bot: str = "default", stdin: dict | None = None, timeout: int = 200) -> dict:
    home = "/opt/data" if bot == "default" else f"/opt/data/profiles/{bot}"
    out = text(compose("exec", "-T", "-u", "hermes", "-e", f"HERMES_HOME={home}", "-w", "/opt/hermes", "gateway",
                       "/opt/hermes/.venv/bin/python", "-c", (CHECKS / name).read_text(encoding="utf-8"),
                       stdin=json.dumps(stdin).encode() if stdin else None, check=False, timeout=timeout, answers=True))
    lines = out.strip().splitlines()
    return last_json(out, {}) or {"error": without_secrets(lines[-1][:200] if lines else "no answer")}


def names(bots) -> str:
    bots = [bot_label(b) for b in sorted(bots, key=lambda b: (b != "default", b))]
    return bots[0] if len(bots) == 1 else ", ".join(bots[:-1]) + " and " + bots[-1]


def check_machine(env: dict[str, str]):
    info = last_json(text(docker("info", "--format", "{{json .}}")), {})
    memory = info["MemTotal"] / 1e9
    disks = [(disk()[1], "The disk with Docker's data")]
    if folder := env.get("DATA_DIR"):
        disks.append((disk("-v", f"{folder}:/data:ro", folder="/data")[1], f"The disk with {folder}"))
    free, which = min(disks)
    state = "fail" if free < 2e9 else "ok"
    advice = [f"{which} is nearly full: {free / 1e9:.1f} GB free."] if state == "fail" else []
    if memory < 6:
        advice.append("Little memory: with several bots' Screens open at once it can run out (8 GB is comfortable).")
    yield (state, f"Machine: {info['NCPU']} CPUs, {memory:.0f} GB memory, {free / 1e9:.0f} GB of disk free, "
                  f"Docker {info['ServerVersion']}", *advice)


def check_services(env: dict[str, str], restored: dict):
    expected = services(compose("config", "--services", answers=True)) - ({"signal"} if held(env) else set())
    deadline = time.time() + 120
    while True:
        rows = re.findall(r"^([a-z0-9-]+) (\w+) (\w*)$", text(compose(
            "ps", "-a", "--format", "{{.Service}} {{.State}} {{.Health}}", check=False)), re.M)
        if time.time() > deadline or not any(health == "starting" for _, _, health in rows):
            break
        time.sleep(2)
    good = {service for service, state, health in rows if state == "running" and health in ("", "healthy")}
    if bad := sorted(expected - good):
        yield ("fail", f"Services: {', '.join(bad)} not running", f"Start them: {CMD} apply",
               f"If that doesn't help, see what is wrong: {by_hand('logs --tail 30 ' + bad[0])}")
    if "gateway" not in good:
        return
    now = str(last_json(text(compose("exec", "-T", "gateway", "sh", "-c", "tr -d '\\n' < /opt/data/gateway_state.json",
                                     check=False, answers=True)), {}).get("code_version") or "unknown")
    wanted = ((restored.get("manifest") or {}).get("hermes") or {}).get("version")
    if wanted and version_number(now) < version_number(wanted):
        yield ("fail", f"Hermes {now} is older than the {wanted} this data is from", f"Update it: {CMD} update")
    elif not bad:
        yield ("ok", f"All {len(expected)} services running, Hermes {now}"
                     + (", the same version as the backup" if now == wanted else ""))


def check_data(restored: dict):
    bots = last_json(gateway_python(COUNT, timeout=300, answers=True), {})
    if not bots:
        yield ("fail", "Chats and Routines could not be read")
    elif damaged := [b for b, n in bots.items() if not n["intact"]]:
        yield ("fail", f"The chat database of {names(damaged)} is damaged", "Restore a backup, or ask for help before using it.")
    elif restored.get("same"):
        yield ("ok", f"Bots, chats and Routines matched the backup of {restored['manifest']['when']}; now {totals(bots)}")
    else:
        yield ("ok", f"Data intact: {totals(bots)}")


def no_way_to(server: str) -> str:
    """What to do when a bot gets no connection to its model server."""
    if re.match(r"localhost:|127\.|\[::1\]", server):
        return " There, that address is the container itself. Use the one that this machine has in the network."
    in_vm = read_env().get("BIND_IP") == VM_ADDRESS
    if not ACCOUNT:
        return (" On your own network? Then on the machine the VM runs on: sudo hermes-vm allow ADDRESS:PORT" if in_vm
                else " Does it only let the old machine in?")
    if server in ACCOUNT["ACCOUNT_ALLOW"].split(","):
        return (f" This account may reach it. Does the VM? On the machine it runs on: sudo hermes-vm allow {server}" if in_vm
                else " This account may reach it, so look at the server itself.")
    return (f" On your own network? An account only reaches the internet until you open an address for it: {CMD} allow {ACCOUNT['ACCOUNT']} {server}"
            + (f", and on the machine the VM runs on: sudo hermes-vm allow {server}" if in_vm else ""))


def check_models(bots: list[str]) -> tuple[list[tuple], set[str]]:
    """Rows about the model servers, and the bots that can't get an answer from theirs."""
    with ThreadPoolExecutor(4) as pool:
        answers = dict(zip(bots, pool.map(lambda b: profile_model(b, "probe"), bots)))
    rows, dead, servers = [], set(), {}
    for bot, a in answers.items():
        said, url = a.get("server_error") or a.get("error") or "", a.get("url") or ""
        host = re.sub(r"^https?://([^/]+).*", r"\1", url) or a.get("provider") or "?"
        if ACCOUNT and url and ":" not in host:  # as its firewall wants it
            host += ":443" if url.startswith("https") else ":80"
        code = (re.search(r"HTTP Error (\d+)", said) or ["", ""])[1]
        problem = ("no model is set" if not a.get("model") and not a.get("error")
                   else "" if code in ("401", "403", "404", "405")  # it is there; whether it works, the replies tell
                   else f"it answers with error {code}. Is the model running behind it?" if code
                   else "its name can't be found from this machine" if re.search("Name or service|resolution|getaddrinfo", said)
                   else f"no connection from this machine ({re.sub('^URLError: |<urlopen error |>$', '', said)[:80]})" if said else "")
        servers.setdefault((host, problem), []).append(bot)
        if problem:
            dead.add(bot)
    for (host, problem), users in servers.items():
        if problem:
            rows.append(("fail", f"Model server {host}: {problem}", f"Used by {names(users)}."
                         + (no_way_to(host) if "no connection" in problem else "")))
    if good := sorted({host for host, problem in servers if not problem}):
        rows.append(("ok", f"Model server answers from this machine ({', '.join(good)})"))
    return rows, dead


SLOW = "no reply within 3 minutes"


def ask_bot(bot: str) -> str:
    """Have a bot answer once. "" or what went wrong."""
    scope = [] if bot == "default" else ["-p", bot]
    done = compose("exec", "-T", "gateway", "hermes", *scope, "chat", "-Q", "-q", ASK, "--source", "tool",
                   check=False, timeout=180)
    if done.returncode == 124:
        return SLOW
    said = " ".join(re.sub(r"^session_id:.*$", "", text(done), flags=re.M).split())
    if re.search(r"\bOK\b", said, re.I):
        return ""
    if not said and done.returncode == 0:
        return LOST
    return f"no proper reply ({without_secrets(said)[-160:] or f'exit code {done.returncode}'})"


def check_bots(bots: list[str], dead: set[str], signed_in: set[str], restored: dict, script: str, told: dict | None,
               silent: set[str]):
    """`silent` gets the bots that should reply and don't."""
    had_logins, since = set((restored.get("manifest") or {}).get("browsers") or []), time.time() - 60
    waiting, replies, sight = set() if ACCOUNT else set(saved_browser_profiles()), {}, {}

    def one(bot: str) -> list[str]:
        reply = replies[bot] = ask_bot(bot) if bot not in dead | signed_in else ""
        problems, r = [reply] if reply else [], check_script(script, bot, told, timeout=300)
        if "error" in r:
            return [*problems, f"its {'terminal' if ACCOUNT else 'sandbox'} could not be checked ({r['error']})"]
        problems += [f"{what}: {r[key]}" for key, what in (("sandbox", "sandbox"), ("terminal", "terminal"), ("files", "files"),
                                                           ("screen", "Screen"), ("locks", "settings"))
                     if r.get(key, "ok") not in ("ok", "not checked")]
        if not ACCOUNT:
            sight[bot] = profile_model(bot, "known", MODEL_EYES)
        if (click := r.get("click", "ok")) not in ("ok", "not checked"):
            problems.append(f"its click tool does not start ({click}); this may help: {CMD} apply")
        if bot in waiting:
            problems.append(f"its browser logins from the backup are not back in place yet; this does it: {CMD} apply")
        elif bot in had_logins and r["browser_profile"] is False:
            problems.append("its browser logins from the backup are missing")
        return problems

    with ThreadPoolExecutor(3) as pool:  # starting a bot's Screen and browser is heavy work for a small machine
        found = dict(zip(bots, pool.map(one, bots)))
        chats = re.findall(r"^(\S+) (\S+) (answered|silent)$", gateway_python(OWN_CHATS, ASK, str(since), answers=True), re.M)
        list(pool.map(lambda chat: hermes(chat[0], "sessions", "delete", chat[1], "--yes", check=False), chats))
    answered = {bot for bot, _, state in chats if state == "answered"}
    found = {bot: [p for p in problems if p != LOST or bot not in answered] for bot, problems in found.items()}
    silent.update(bot for bot in bots if replies.get(bot) in found[bot])
    for bot, problems in found.items():
        if problems == [SLOW]:
            yield ("you", f"{bot_label(bot)}: {SLOW}, though its model server answers. The model can be busy or loading",
                   f"Ask it something in the Webapp, or look again later: {CMD} check")
        elif problems:
            yield ("fail", f"{bot_label(bot)}: {problems[0]}", *problems[1:])
    good = [b for b in bots if not found[b]]
    talking = [b for b in good if b not in dead | signed_in]
    if talking:
        logins = " and has its browser logins" if had_logins & set(talking) else ""
        screen = "its Screen" if ACCOUNT else "its Screen and click tool"
        yield ("ok", f"Each bot replies, opens its files{',' if logins else ' and'} starts {screen}{logins} ({names(talking)})")
    if quiet := [b for b in good if b in dead]:
        yield ("skip", f"Files and Screens work ({names(quiet)}); replies need the model server first")
    if waiting := [b for b in good if b in signed_in]:
        yield ("held", f"Files and Screens work ({names(waiting)}); replies wait for go-live, with the web sign-in of their model")
    for still_open, advice in ((True, f"{CMD} apply finds out whether it reads pictures. If it does, it gets to see the Screen itself."),
                               (False, "Hermes knows that it reads no pictures, or the bot's config.yaml says so (supports_vision, "
                                       "image_input_mode or auxiliary.vision), or apply can't ask this kind of model server.")):
        if blind := [b for b in good if sight.get(b, {}).get("shown") is False and sight[b]["open"] is still_open]:
            yield ("you", f"The model of {names(blind)} only gets a description of its Screen, so it can hardly click there "
                   "outside the browser", advice)


def check_approvals(bots: list[str]):
    """With "smart", a bot's own model judges risky commands. When it gives no verdict, Hermes asks a person every time."""
    wanted = approvals(load_family(require_members=False)["defaults"]).get("mode")
    with ThreadPoolExecutor(3) as pool:
        found = dict(zip(bots, pool.map(lambda bot: check_script("approvals.py", bot), bots)))
    rows = {}
    for bot, r in found.items():
        mode, said, why = r.get("mode"), r.get("answer"), r.get("why", "")
        if not mode or "error" in r:
            row = ("skip", "Risky commands: this check could not see who approves them", without_secrets(r.get("error", "no answer")))
        elif wanted and mode != wanted:
            row = ("you", f'Risky commands: approvals are "{mode}" instead of "{wanted}"', f"This sets it back: {CMD} apply")
        elif mode == "off":
            row = ("ok", "Risky commands run without asking anybody, as set")
        elif mode == "manual":
            row = ("ok", "Risky commands wait until a person approves them, as set")
        elif (said or "").upper() in ("APPROVE", "DENY", "ESCALATE"):
            row = ("ok", "Risky commands are judged by the bot's model first, and it gives a verdict")
        else:
            advice = ["Its answer is empty: it was still thinking when the answer had to be there." if said == "" else
                      f'It should answer with one word and said "{said}".' if said else without_secrets(why) or "No answer came.",
                      "Another model of the same server can judge them, one that answers without thinking. To name it, put",
                      f'approvals_model = "..." under [defaults] in family.toml, then {CMD} apply']
            if said is None and "reasoning_effort" in why:  # vLLM up to 0.17 says so, whatever the model
                advice = ["Hermes wants an answer without thinking, and the model server refuses to switch thinking off.",
                          "Update the model server. vLLM can do that since version 0.22."]
            row = ("you", "Risky commands: the bot's model gives no verdict, so Hermes asks a person about each one", *advice)
        rows.setdefault(row, []).append(bot)
    for (state, what, *advice), users in rows.items():
        yield (state, f"{what} ({names(users)})", *advice)


def check_doors(env: dict[str, str], bots: list[str]):
    try:
        family = load_family(require_members=False)
    except (Exception, SystemExit) as e:
        yield ("fail", "family.toml can't be read, so no member's sign-in is checked", str(e)[:400])
        family = {"hub": {}, "member": [], "more": []}
    members = [m["name"] for m in family["member"]]
    family["more"] = new_bots("list", family).get("more") or []
    mine = {name: bot for name, bot in messaging(family, env).items() if bot["profile"] in bots}
    r = check_script("doors.py", stdin={
        "a2a_port": A2A_PORT, "wait": 60,
        "members": [{"name": m, "password": env.get(env_key("LOGIN_PASSWORD", m))} for m in members],
        "bots": [{"name": name, **{key: bot[key] for key in ("token", "profile", "extra")}} for name, bot in mine.items()]})
    if "error" in r:
        yield ("fail", f"Sign-in could not be checked ({r['error']})")
        return
    if bad := {m: a["say"] for m, a in r["members"].items() if not a["ok"]}:
        yield ("fail", "Sign-in: " + "; ".join(f"{m}: {why}" for m, why in bad.items()))
    elif members:
        yield ("ok", f"Each member can sign in and lands on their own bot ({names(members)})")
    if bad := {b: a["say"] for b, a in r["bots"].items() if not a["ok"]}:
        yield ("fail", "Messages between bots: " + "; ".join(f"{b}: {why}" for b, why in bad.items()))
    elif len(r["bots"]) > 1:
        yield ("ok", "Bots can message each other")
    if r["new"]:
        yield ("you", f"The other bots don't know {names(mine[b]['profile'] for b in r['new'])} yet (made since the last apply)",
               f"This tells them: {CMD} apply")


def check_new_bots():
    said = new_bots("rehearse", load_family(require_members=False))
    if (problem := said.get("rehearsal") or said.get("error") or "no answer") == "ok":
        yield ("ok", "A bot that somebody makes in the Webapp gets into that person's section, with the family's setup")
    else:
        yield ("you", "A bot that somebody makes in the Webapp doesn't get the family's setup by itself", without_secrets(problem),
               f"This gives it to them afterwards: {CMD} apply")


def check_autonomy(env: dict[str, str], live: dict):
    begun, patience = time.monotonic(), {"starting": 180, "not running": 60}
    # It tries one app after the other, up to 45 s each. And just after a restart it has not said yet that it runs.
    while time.monotonic() < begun + patience.get(live.get("gateway"), 0):
        time.sleep(5)
        live = check_script("live.py")
    if "error" in live or live.get("gateway") not in ("running", "degraded", "starting"):  # degraded: an app is off
        yield ("fail", f"Signal and Routines could not be checked ({live.get('error') or live.get('gateway')})")
        return
    if live["all_paused"]:
        yield ("fail", "Hermes is paused: no bot answers and no Routine runs", f"End that: {by_hand('exec gateway hermes resume')}")
    bots, on = live["bots"], live["routines_on"] + live["timers_on"]
    paused = sum(b["routines"].get("held", 0) for b in bots.values())
    broken = [b for b, i in bots.items() if "error" in i or "error" in i["routines"]]
    if held(env):
        if live["messaging_on"] or live["stray_locks"]:
            yield ("fail", "A messaging app is on, though this copy is on hold: "
                   + ", ".join(live["messaging_on"] or live["stray_locks"]), f"Stop this copy until that is solved: {by_hand('stop gateway')}")
        else:
            yield ("held", f"Signal and Routines: off until `{CMD} go-live`"
                   + (f" ({paused} Routine{'s' * (paused != 1)} paused)" if paused else ""),
                   *([f"{on} made on this copy since it started, and running."] if on else []))
        if aside := [f"{bot_label(b)}: {', '.join(i['set_aside'])}" for b, i in bots.items() if i["set_aside"]]:
            yield ("held", f"Web sign-ins: set aside until `{CMD} go-live` ({'; '.join(aside)})",
                   "They renew themselves, and when two machines renew the same one, it can end for both.")
    elif live["gateway"] == "starting":
        yield ("you", "Hermes is still connecting the messaging apps", f"Look again in a few minutes: {CMD} check")
    else:
        off = r"fail|fatal|not running|disconnected|retrying|paused"
        states = {f"{bot_label(b)}'s {app}": state for b, i in bots.items() for app, state in i["messaging"].items()}
        if signal_enabled(env):  # Hermes calls itself connected as soon as the service answers
            answer = signal_rpc("listAccounts", timeout=20)
            known = {a.get("number") for a in answer.get("result") or []}
            if "result" not in answer and (deaf := [app for app in states if app.endswith("'s signal")]):
                for app in deaf:
                    del states[app]
                yield ("fail", "The signal service runs, but gives no answer about its accounts",
                       f"Restart it: {by_hand('restart signal')}. Then: {CMD} signal status")
            for bot, settings in signal_profiles().items() if "result" in answer else ():
                if settings.get("SIGNAL_ACCOUNT") and settings["SIGNAL_ACCOUNT"] not in known:
                    states.pop(f"{bot_label(bot)}'s signal", None)
                    yield ("fail", f"{bot_label(bot)}: Signal account {masked(settings['SIGNAL_ACCOUNT'])} is not in the signal service, "
                                   "so no message reaches this bot", f"Link it: {CMD} signal link {bot_label(bot)}")
        for app, state in states.items():
            if re.match(off, state):
                yield ("fail", f"{app} is not connected ({state})", *([f"See `{CMD} signal status`."] if "signal" in app else []))
        up = [app for app, state in states.items() if state == "connected"]
        rest = [f"{app} is on, but doesn't say whether it is connected" for app, state in states.items()
                if state != "connected" and not re.match(off, state)]
        if not live["all_paused"]:
            yield ("ok", (f"Connected: {', '.join(up)}. " if up else "") + f"Routines and timers on: {on}", *rest)
        if paused:
            yield ("you", f"{paused} Routine{'s are' if paused != 1 else ' is'} still paused by a move", "Turn them on in the Webapp, under Routines.")
    if broken:
        yield ("fail", f"Settings of {names(broken)} can't be read (config.yaml or its Routines)")


def check_address(env: dict[str, str], restored: dict):
    door, webapp, _ = addresses(env)
    own_id, port = env.get("STACK_ID", ""), env.get("WEBAPP_PORT") or "9121"
    ip = env.get("FAMILY_BIND") or env.get("BIND_IP") or "0.0.0.0"
    target = f"http://{ip if ip != '0.0.0.0' else '127.0.0.1'}:{port}"
    manifest = restored.get("manifest") or {}
    routes, before = https_addresses(env) or [], manifest.get("https") or []
    answers = who_answers(target, *[r["url"] for r in routes or before])
    # A stack that was started before it had its ID answers too, but can't say who it is.
    nameless = text(compose("exec", "-T", "door-auth", "sh", "-c", "echo id=$STACK_ID", check=False, answers=True)).strip() == "id="
    if answers[target] == own_id != "" or nameless and answers[target] == "other":
        yield ("ok", f"The Webapp answers at {webapp}")
    elif answers[target]:
        yield ("fail", f"Something else, or this stack from before an update, answers at {webapp}", f"Run {CMD} apply")
    else:
        yield ("fail", f"The Webapp does not answer at {webapp}", f"Is {ip} still this machine's address (BIND_IP in .env)?")
    yield from check_reboot(ip)
    if ip == VM_ADDRESS:  # Tailscale runs outside the VM, and the firewall there keeps the VM away from it
        for route in before:
            if held(env) and not manifest.get("final"):
                yield ("held", f"{route['url']} stays with the old machine until you move for good")
            else:
                yield ("you", f"{route['url']} can't be tried from inside the VM. On the machine it runs on, `sudo hermes-vm check` does that.",
                       "If it doesn't lead here yet:", *move_https(route, target, "the machine the VM runs on"))
        return
    for route in routes or before:
        who, service = answers[route["url"]], route["service"]
        if f"//{VM_ADDRESS}:" in route.get("target", "") and routes:
            where = f"--service={service}" if service else "--bg"
            yield ("you", f"{route['url']} still leads to the VM. To bring it back:", f"sudo tailscale serve {where} --https=443 {target}")
        elif who == own_id != "":
            yield ("ok", f"{route['url']} leads here. Open it once on a phone too")
        elif nameless and who == "other":
            yield ("skip", f"{route['url']} answers. Whether it leads here can be told after the next `{CMD} apply`")
        elif not routes and held(env) and not manifest.get("final"):
            yield ("held", f"{route['url']} stays with the old machine until you move for good")
        elif not routes:
            yield ("you", f"{route['url']} has to be moved to this machine", *move_https(route, target))
        elif re.fullmatch("[0-9a-f]{32}", who):
            yield ("you", f"{route['url']} still leads to the other machine", *move_https(route, target))
        elif service:
            yield ("you", f"{route['url']} gives no answer on this machine yet",
                   f"Approve this machine for it: https://login.tailscale.com/admin/services > {service.removeprefix('svc:')}.",
                   f"Moved back from another machine? There: sudo tailscale serve drain {service}",
                   f"                                 here:  sudo tailscale serve advertise {service}",
                   "If that is done, try the address on a phone: older Tailscale versions can't open their own services.")
        else:
            yield ("you", f"{route['url']} gives no answer from this machine; try it on a phone")


def check_reboot(ip: str):
    """Docker can't open a Tailscale address that isn't there yet, and after a reboot it often starts first."""
    if address_kind(ip) == "Tailscale" and helper("--network", "host", script="cat /proc/sys/net/ipv4/ip_nonlocal_bind").strip() == "0":
        yield ("you", "Reboots: Docker can start before Tailscale has its address, and Hermes then stays off. To rule that out, once:",
               "echo net.ipv4.ip_nonlocal_bind=1 | sudo tee /etc/sysctl.d/99-hermes-family.conf && sudo sysctl --system")


def move_https(route: dict, target: str, here: str = "this machine") -> list[str]:
    if not route["service"]:
        change = "contains the old machine's name, so it changes" if here == "this machine" else (
            "has a machine's name in it, so it changes if that is another machine than before")
        return [f"This address {change}. On {here}:",
                f"    sudo tailscale serve --bg --https=443 {target}"]
    name = route["service"].removeprefix("svc:")
    tags = ", ".join(route.get("tags") or []) or "the tag the old machine has"
    return [f"1. On the old machine:   sudo tailscale serve drain svc:{name}",
            f"2. In https://login.tailscale.com/admin/machines give {here} {tags}  (... > Edit ACL tags)",
            f"3. On {here + ':':<18} sudo tailscale serve --service=svc:{name} --https=443 {target}",
            f"4. In https://login.tailscale.com/admin/services open {name} and approve {here}"]


def check_private():
    if shares := network_shares(ROOT):
        yield ("you", f"This folder is in the network share {', '.join(shares)}: who can open that can read chats and passwords",
               "Stop sharing it, or move the folder out of it.")
    if os.name != "nt" and ENV_FILE.stat().st_mode & 0o077:
        yield ("you", "Every user of this machine can read the passwords in .env", f"chmod 600 {ENV_FILE}")


def rows_of(what: str, check, *args) -> list[tuple]:
    try:
        return list(check(*args))
    except (Exception, SystemExit) as e:  # one check that breaks must not hide the others
        return [("fail", f"{what}: this check broke off", without_secrets(f"{type(e).__name__}: {e}")[:400])]


def print_rows(rows) -> bool:
    """False when something in them doesn't work."""
    fine = True
    for state, what, *advice in rows:
        fine &= state != "fail"
        say(f"{f'[{state}]':<7} {what}")
        for line in advice:
            say(f"          {line}")
    return fine


def stack_checks(env: dict[str, str], restored: dict, bots: list[str], live: dict) -> list[tuple]:
    """What the shared stack has beside its bots: (what it is, the check, what that needs to know)."""
    return [("Sign-in", check_doors, env, bots), ("New bots", check_new_bots), ("Signal and Routines", check_autonomy, env, live),
            ("Address", check_address, env, restored), ("Private files", check_private)]


def check_everything(others=stack_checks, script: str = "bot.py", told: dict | None = None) -> bool:
    """Go through every moving part and print the checklist. False when something doesn't work. `script` looks at one
    bot from the inside, and gets `told`."""
    env, restored, fine = read_env(), read_restored(), []
    if again := finish_restore():
        return print_rows([("fail", "A restore was cut off here, so the data is not complete, and Hermes stays off", f"Run it again: {again}")])
    if (off := switched_off()) and "gateway" not in running_services():
        say(f"[held]  {off}")
        return True

    def show(rows) -> None:
        fine.append(print_rows(rows))

    with ThreadPoolExecutor(6) as pool:
        machine = pool.submit(rows_of, "Machine", check_machine, env) if not ACCOUNT else None  # one row for all accounts
        services = pool.submit(rows_of, "Services", check_services, env, restored)
        if machine:
            show(machine.result())
        show(services.result())
        if "gateway" not in running_services():
            show([("fail", "The rest can't be checked while the gateway is off", f"See why: {by_hand('logs --tail 30 gateway')}")])
            return False
        try:
            bots = sorted(list_profiles(), key=lambda b: (b != "default", b))
        except (Exception, SystemExit) as e:
            show([("fail", "Hermes doesn't say which bots there are", without_secrets(f"{type(e).__name__}: {e}")[:400])])
            return False
        live = check_script("live.py")
        # On hold the web sign-ins are set aside, so a bot whose model needs one can't reply yet.
        signed_in = {b for b, i in (live.get("bots") or {}).items() if i.get("model_set_aside")}
        data = pool.submit(rows_of, "Data", check_data, restored)
        waiting = [pool.submit(rows_of, *check) for check in others(env, restored, bots, live)]
        try:
            model_rows, dead = check_models([b for b in bots if b not in signed_in])
        except Exception as e:
            model_rows, dead = [("fail", f"Model server: this check broke off ({type(e).__name__})")], set()
        silent: set[str] = set()
        trying = pool.submit(rows_of, "Bots", check_bots, bots, dead, signed_in, restored, script, told, silent)
        show(data.result())
        show(model_rows)
        show(trying.result())
        if able := [b for b in bots if b not in dead | signed_in | silent]:  # after the replies: they load the model
            show(rows_of("Risky commands", check_approvals, able))
        for rows in waiting:
            show(rows.result())
    return all(fine)


def cmd_check(_: argparse.Namespace) -> None:
    refuse_if_busy()
    if "ADMIN_PASSWORD" not in read_env():
        die(f"nothing is set up in this folder yet. Start with `{CMD} init` or `{CMD} restore`.")
    sys.exit(0 if check_everything() else 1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("--no-prompt", action="store_true", help="keep family.toml as it is and only generate secrets")
    init.set_defaults(fn=cmd_init)
    for name, fn in (("apply", cmd_apply), ("status", cmd_status), ("logins", cmd_logins),
                     ("check", cmd_check), ("context", cmd_context)):
        sub.add_parser(name).set_defaults(fn=fn)
    update = sub.add_parser("update")
    update.add_argument("--sandboxes", action="store_true",
                        help="also move every bot's sandbox onto the new sandbox image")
    update.set_defaults(fn=cmd_update)
    signal = sub.add_parser("signal", help="Hermes's Signal channel (README, \"Signal\")")
    sig = signal.add_subparsers(dest="signal_command", required=True)
    sig.add_parser("status").set_defaults(fn=cmd_signal_status)
    groups = sig.add_parser("groups", help="list the Signal groups each bot is in, with their IDs")
    groups.add_argument("profile", nargs="?", help="only this bot (default: every bot with a Signal account)")
    groups.set_defaults(fn=cmd_signal_groups)
    link = sig.add_parser("link", help="link a Signal account to a profile with a QR code")
    link.add_argument("profile", help="the profile (bot) that answers on this account, e.g. hub")
    link.add_argument("--name", default="Hermes", help="the device name the phone shows (default: Hermes)")
    link.set_defaults(fn=cmd_signal_link)
    imp = sig.add_parser("import", help="move a signal-cli store a bot set up in its sandbox")
    imp.add_argument("profile", nargs="?", help="the profile that uses it (default: the sandbox's owner)")
    imp.add_argument("--from", dest="source", help="the store's folder, when there is more than one")
    imp.add_argument("--account", help="the number to use, when the store holds several")
    imp.set_defaults(fn=cmd_signal_import)
    backup = sub.add_parser("backup")
    backup.add_argument("--final", action="store_true", help="the last backup before moving: this machine then stays off")
    backup.set_defaults(fn=cmd_backup)
    restore = sub.add_parser("restore")
    restore.add_argument("file")
    restore.add_argument("--yes", action="store_true", help="skip the confirmation questions")
    restore.add_argument("--settings", action="store_true", help="also bring back .env and family.toml from the backup")
    restore.add_argument("--no-backup", action="store_true", help="don't first save what is replaced")
    restore.add_argument("--docker-storage", action="store_true",
                         help="new machine: keep the data in Docker's own storage instead of in this folder")
    restore.set_defaults(fn=cmd_restore)
    live = sub.add_parser("go-live")
    live.add_argument("--force", action="store_true", help="also when the other machine seems to be on")
    live.set_defaults(fn=cmd_go_live)
    args = parser.parse_args()
    if args.command not in ("init", "restore"):
        refuse_without_stack()
    try:
        args.fn(args)
    except EOFError:
        die("this needs an answer from you: run it in a terminal (over SSH: ssh -t)")
    except KeyboardInterrupt:
        sys.exit("\nstopped")


if __name__ == "__main__":
    main()
