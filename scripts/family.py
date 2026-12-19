#!/usr/bin/env python3
"""Build and maintain the hermes-family deployment from family.toml.

    ./family init       ask who is in the family; write family.toml and .env
    ./family apply      start the stack and (re)apply family.toml
    ./family status     show services, profiles and addresses
    ./family logins     print every login and password
    ./family update     pull newer official images, then apply
                        (--sandboxes: also move every bot's sandbox onto the new sandbox image)
    ./family context    re-pin MODEL_CONTEXT_LENGTH for every profile (quick)
    ./family backup     save all Hermes state to backups/
    ./family restore F  replace all Hermes state from a backup

Start it through the launchers (`./family`, or `.\family.ps1` in PowerShell):
they find a Python 3.11+ on this machine or run this file in a container.
Standard library only; needs Docker with the Compose plugin.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import time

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
A2A_PORT = 9900
FIRST_DASHBOARD_PORT = 9201
CMD = os.environ.get("FAMILY_CMD", "python scripts/family.py")  # how the user started us, for hints
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
RESERVED = {"default", "hub", "admin", "hermes"}


# --- small helpers ----------------------------------------------------------


def say(msg: str) -> None:
    print(msg, flush=True)


def die(msg: str) -> None:
    sys.exit(f"error: {msg}")


def compose(*args: str, stdin: bytes | None = None, check: bool = True, quiet: bool = True,
            timeout: int | None = None) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(
            ["docker", "compose", *args], cwd=ROOT, input=stdin, timeout=timeout,
            stdout=subprocess.PIPE if quiet else None, stderr=subprocess.STDOUT if quiet else None,
        )
    except subprocess.TimeoutExpired:
        proc = subprocess.CompletedProcess(args, 124, b"timed out", b"")
    if check and proc.returncode != 0:
        out = (proc.stdout or b"").decode(errors="replace").strip()
        die(f"`docker compose {' '.join(args)}` failed:\n{out}")
    return proc


def text(proc: subprocess.CompletedProcess) -> str:
    return (proc.stdout or b"").decode(errors="replace")


def hermes(profile: str, *args: str, check: bool = True) -> str:
    """Run `hermes` inside the gateway as its unprivileged user."""
    scope = [] if profile == "default" else ["-p", profile]
    return text(compose("exec", "-T", "gateway", "hermes", *scope, *args, check=check))


def write_in_gateway(path: str, content: str, *, as_root: bool = False) -> None:
    user = "0" if as_root else "hermes"
    compose("exec", "-T", "-u", user, "gateway", "sh", "-c", f'cat > "{path}"', stdin=content.encode())


def env_key(prefix: str, name: str) -> str:
    return f"{prefix}_{name.upper().replace('-', '_')}"


def read_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip()
    return values


def append_env(new: dict[str, str], header: str | None = None) -> None:
    lines = ([f"\n# {header}"] if header else []) + [f"{k}={v}" for k, v in new.items()]
    with ENV_FILE.open("a", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def set_env(values: dict[str, str]) -> None:
    """Set keys in .env, replacing a line that already defines one."""
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    left = dict(values)
    for i, line in enumerate(lines):
        key = line.partition("=")[0].strip()
        if key in left and not line.lstrip().startswith("#"):
            lines[i] = f"{key}={left.pop(key)}"
    lines += [f"{k}={v}" for k, v in left.items()]
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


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
    if ENV_FILE.exists() and "BIND_IP" not in read_env():
        with ENV_FILE.open("a", encoding="utf-8", newline="\n") as f:
            f.write(BIND_NOTE)
    if ENV_FILE.exists() and "MODEL_BASE_URL" not in read_env():
        with ENV_FILE.open("a", encoding="utf-8", newline="\n") as f:
            f.write(MODEL_NOTE)
    if ENV_FILE.exists() and "MODEL_CONTEXT_LENGTH" not in read_env():
        with ENV_FILE.open("a", encoding="utf-8", newline="\n") as f:
            f.write(CONTEXT_NOTE)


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
    family.setdefault("defaults", {})
    family.setdefault("hub", {})
    return family


# --- the init questions -----------------------------------------------------

PASSWORD_RE = re.compile(r"^[A-Za-z0-9._~!@%^*+=:,/?-]{8,}$")
MEMBERS_NOTE = """# One block per person, written by the `init` command (you can also
# edit by hand). `name` is both the profile name and the login name at the
# family door. Optional per member: soul = \"\"\"...\"\"\" replaces the default
# SOUL.md (the bot's personality and rules).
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

    say("\nWho is in the family? Each person gets their own bot, sandbox and login.")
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
    if ask_yes("Choose your own admin password? (otherwise one is generated)", False):
        if password := ask_password("admin"):
            passwords["ADMIN_PASSWORD"] = password
    return passwords


# --- commands ---------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> None:
    interactive = sys.stdin.isatty() and not getattr(args, "no_prompt", False)
    chosen = prompt_family() if interactive else {}
    if not ENV_FILE.exists():
        ENV_FILE.write_text("# Generated by scripts/family.py. Keep this file private; never commit it.\n",
                            encoding="utf-8", newline="\n")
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


def profile_model(name: str, mode: str) -> dict:
    home = "/opt/data" if name == "default" else f"/opt/data/profiles/{name}"
    r = compose("exec", "-T", "-u", "hermes", "-e", f"HERMES_HOME={home}", "-w", "/opt/hermes", "gateway",
                "/opt/hermes/.venv/bin/python", "-c", PROFILE_MODEL, mode, check=False)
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


def configure_context_length(name: str, env: dict[str, str]) -> None:
    """Pins the context window of the model this profile uses, as a per-model
    override, so a bot switched to another model is not given this window."""
    wanted = context_length_wanted(env)
    if not wanted:
        return
    label = "hub" if name == "default" else name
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
    escaped = model.replace(".", "\\.")
    hermes(name, "config", "set", f"model_overrides.{provider}.{escaped}.context_window", str(tokens))
    resolved = profile_model(name, "check").get("resolved")
    if resolved == tokens:
        say(f"  {label}: context window for {model} set to {tokens:,} tokens")
    else:
        say(f"  {label}: warning: set {model}'s context window to {tokens:,}, but Hermes still resolves "
            f"{resolved}; check `hermes config get model_overrides` for this profile")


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
"""


def family_setup(name: str, family: dict) -> str:
    """What every bot should know about this setup, plus the family's own instructions."""
    bots = {"default": family["hub"], **{m["name"]: m for m in family["member"]}}
    me = bots.get(name)
    label = lambda n: "hub" if n == "default" else n
    if me is None:
        who = f"You are {name}, a bot made in the Hermes Webapp, part of this family's Hermes."
    elif name == "default":
        who = f"You are {me.get('title', 'the hub')}, the family's shared assistant. {me.get('description', '')}"
    else:
        who = (f"You are {me.get('title', name)}, the bot of the family member who signs in as \"{name}\". "
               f"{me.get('description', '')}")
    roster = "\n".join(f"- {b.get('title', label(n))} ({label(n)}): {b.get('description', '').strip()}"
                       for n, b in bots.items() if n != name)
    reach = ("Message them with message_agent in your Bot Chat, or with the a2a tools (a2a_call) from any chat."
             if me is not None else "")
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
needs a login, a CAPTCHA or a decision, say so and ask them to take over your Screen.

## How the family uses Hermes
- They talk to you in the Hermes Webapp (also on their phones). Each member signs in and lands on
  their own bot, and everyone can see every bot.
- Routines (called Scheduled jobs in the classic look) run on their own and report back; you can create
  them with the cronjob tool. Files and pages you make show up in the Library (Artifacts).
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


def set_instructions(name: str, family: dict) -> None:
    home = "/opt/data" if name == "default" else f"/opt/data/profiles/{name}"
    result = compose("exec", "-T", "-u", "hermes", "gateway", "/opt/hermes/.venv/bin/python", "-c",
                     SET_INSTRUCTIONS, home, check=False, stdin=family_setup(name, family).encode())
    if result.returncode != 0:
        say(f"  {name}: family setup not written to SOUL.md "
            f"({text(result).strip().splitlines()[-1] if text(result).strip() else 'error'})")


def configure_profile(name: str, spec: dict, family: dict, env: dict[str, str], existing: set[str]) -> None:
    label = "hub (default profile)" if name == "default" else name
    if name not in existing:
        say(f"  {label}: creating profile")
        hermes("default", "profile", "create", name, "--clone", "--no-alias")
        # A clone copies the hub's .env; the hub's list of peer tokens is not for members.
        hermes(name, "config", "unset", "A2A_PEER_TOKENS", check=False)
    say(f"  {label}: applying settings")
    for key, value in profile_settings(family["defaults"]):
        hermes(name, "config", "set", key, value)
    for key, value in model_settings(env):
        hermes(name, "config", "set", key, value)
    configure_context_length(name, env)
    if spec.get("description"):
        hermes("default", "profile", "describe", name, "--text", spec["description"])

    home = "/opt/data" if name == "default" else f"/opt/data/profiles/{name}"
    if spec.get("soul"):
        write_in_gateway(f"{home}/SOUL.md", spec["soul"].strip() + "\n")
    set_instructions(name, family)
    # Bot Mode marker: gives the profile's "Bot Chat" the message_agent tool
    # and a roster of the other bots. Hermes has no CLI for this yet.
    compose("exec", "-T", "-u", "hermes", "gateway", "/opt/hermes/.venv/bin/python", "-c",
            MARK_BOT_MODE, home)

    # Agent-to-agent peers: every other bot, reached through the one gateway.
    me = "hub" if name == "default" else name
    token = env[env_key("BOT_TOKEN", me)]
    peers = {}
    for other in ["hub", *[m["name"] for m in family["member"]]]:
        if other == me:
            continue
        info = family["hub"] if other == "hub" else next(m for m in family["member"] if m["name"] == other)
        url = f"http://127.0.0.1:{A2A_PORT}" + ("" if other == "hub" else f"/{other}")
        peers[other] = {"url": url, "auth": {"type": "bearer", "token": token},
                        "description": info.get("description", "")}
    hermes(name, "config", "set", "a2a_agents", json.dumps(peers), "--force")
    for platform in family["defaults"].get("messaging_platforms", ["cli"]):
        hermes(name, "tools", "enable", "a2a", "--platform", platform, check=False)


def configure_hub_services(family: dict, env: dict[str, str]) -> None:
    say("  hub: agent-to-agent listener and admin Webapp")
    members = family["member"]
    served = {m["name"]: {"profile": m["name"], "name": m.get("title", m["name"]),
                          "description": m.get("description", "")} for m in members}
    hermes("default", "config", "set", "platforms.a2a",
           json.dumps({"enabled": True, "extra": {"port": A2A_PORT, "agents": served}}), "--force")
    tokens = ",".join(f"{n}:{env[env_key('BOT_TOKEN', n)]}" for n in ["hub", *served])
    hermes("default", "config", "set", "A2A_PEER_TOKENS", tokens)
    hermes("default", "config", "set", "A2A_AGENT_NAME", family["hub"].get("title", "Hub"))
    admin_url = addresses(env)[2].replace("<this machine>", "localhost")
    for key, value in (("webapp.enabled", "true"), ("webapp.host", "0.0.0.0"), ("webapp.port", "9120"),
                       ("webapp.public_url", admin_url)):
        hermes("default", "config", "set", key, value)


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
			reverse_proxy 127.0.0.1:9120 {
				header_up Host 127.0.0.1:9120
				header_up Origin http://127.0.0.1:9120
				header_up Authorization "Bearer %(token)s"
				header_up -X-Family-User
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
    deadline = time.time() + timeout
    while time.time() < deadline:
        if compose("exec", "-T", "gateway", "test", "-S", "/opt/data/gateway.sock", check=False).returncode == 0:
            return
        time.sleep(3)
    die("the gateway did not come up; see `docker compose logs gateway`")


def cmd_apply(args: argparse.Namespace) -> None:
    if not {"ADMIN_USERNAME", "ADMIN_PASSWORD", "ADMIN_SESSION_SECRET"} <= read_env().keys():
        cmd_init(args)
    family = load_family()
    ensure_bind_line()
    env = ensure_member_secrets(family)
    context_length_wanted(env)  # a malformed value stops apply before it changes anything

    say("starting services (the first run downloads several GB of images)...")
    compose("up", "-d", "--build", "--remove-orphans", quiet=False)
    wait_for_gateway()

    say("fetching the sandbox image into the private sandbox daemon...")
    pull = compose("exec", "-T", "-u", "hermes", "gateway", "docker", "pull", "-q", SANDBOX_IMAGE, check=False)
    if pull.returncode != 0:
        say(f"  warning: could not pull {SANDBOX_IMAGE} (it will be retried on a bot's first terminal use):\n"
            f"  {text(pull).strip().splitlines()[-1] if text(pull).strip() else ''}")

    say("applying family.toml...")
    existing = list_profiles()
    configure_profile("default", family["hub"], family, env, existing)
    for member in family["member"]:
        configure_profile(member["name"], member, family, env, existing)
    # Profiles made in the Webapp (not in family.toml) get the family
    # instructions and the context window too; nothing else about them changes.
    for other in sorted(existing - {"default", *(m["name"] for m in family["member"])}):
        set_instructions(other, family)
        configure_context_length(other, env)
    configure_hub_services(family, env)
    configure_signal(env)
    configure_door(family, env)

    say("restarting the gateway and door to pick everything up...")
    compose("restart", "gateway")
    wait_for_gateway()
    compose("up", "-d", "--force-recreate", "--no-deps", "door")

    say("opening each bot's permanent Bot Chat (needs a working model)...")
    failed = []
    for name in ["default", *[m["name"] for m in family["member"]]]:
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
    say("")
    cmd_status(args)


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


def list_profiles() -> set[str]:
    names = {p["name"] for p in json.loads(text(compose(
        "exec", "-T", "-u", "hermes", "gateway", "/opt/hermes/.venv/bin/python", "-c",
        "import json,os; d='/opt/data/profiles'; "
        "print(json.dumps([{'name': n} for n in (os.listdir(d) if os.path.isdir(d) else [])]))")).strip().splitlines()[-1])}
    return names | {"default"}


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


def gateway_python(script: str, *args: str, user: str = "hermes", stdin: bytes | None = None,
                   timeout: int | None = None) -> str:
    return text(compose("exec", "-T", "-u", user, "gateway", "/opt/hermes/.venv/bin/python", "-c", script, *args,
                        stdin=stdin, check=False, timeout=timeout))


def last_json(output: str, default):
    line = next((l for l in reversed(output.strip().splitlines()) if l[:1] in "{["), None)
    return json.loads(line) if line else default


def signal_enabled(env: dict[str, str]) -> bool:
    return "signal" in [p.strip() for p in env.get("COMPOSE_PROFILES", "").split(",")]


def signal_rpc(method: str, params: dict | None = None, timeout: int = 30) -> dict:
    out = gateway_python(SIGNAL_RPC, method, json.dumps(params or {}), str(timeout), timeout=timeout + 60)
    return last_json(out, {"error": {"message": out.strip()[-300:] or "no answer"}})


def signal_profiles() -> dict[str, dict[str, str]]:
    return last_json(gateway_python(SIGNAL_PROFILES), {})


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
    """Turn the service on and wait until it answers."""
    turn_on_signal()
    compose("up", "-d", "--build", "signal", quiet=False)
    deadline = time.time() + 120
    while time.time() < deadline:
        if "result" in signal_rpc("listAccounts", timeout=10):
            return
        time.sleep(3)
    last = text(compose("logs", "--tail", "1", "--no-log-prefix", "signal", check=False)).strip()
    die(f"the signal service did not start. Its last words: {last or '(none)'}\n"
        "Nothing in the bots' sandboxes was touched. See `docker compose logs signal` for more.")


def use_signal_account(profile: str, number: str) -> None:
    """Point a profile at the daemon. Unless the profile already says who may message it, only
    the account itself may (its Note to Self), so the bot never answers anyone else by surprise."""
    current = signal_profiles().get(profile, {})
    hermes(profile, "config", "set", "SIGNAL_ACCOUNT", number)
    hermes(profile, "config", "set", "SIGNAL_HTTP_URL", SIGNAL_URL)
    label = "hub" if profile == "default" else profile
    if not current.get("SIGNAL_ALLOWED_USERS") and current.get("SIGNAL_ALLOW_ALL_USERS", "").lower() not in (
            "1", "true", "yes", "on"):
        hermes(profile, "config", "set", "SIGNAL_ALLOWED_USERS", number)
        say(f"  {label}: answers Signal messages from {masked(number)} only (its Note to Self). To let others "
            f"message it, add their numbers to SIGNAL_ALLOWED_USERS in the Webapp (Settings > Messaging), "
            "comma-separated.")
    say(f"  {label}: Signal account {masked(number)}, through the signal service")


def configure_signal(env: dict[str, str]) -> None:
    """apply: every profile with a Signal account talks to the signal service."""
    if not signal_enabled(env):
        return
    answer = signal_rpc("listAccounts", timeout=20)
    held = {a.get("number") for a in answer.get("result") or []}
    for name, vals in signal_profiles().items():
        number, label = vals.get("SIGNAL_ACCOUNT"), "hub" if name == "default" else name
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
                "see `docker compose logs signal`")
        elif number not in held:
            say(f"  {label}: warning: Signal account {masked(number)} is not in the signal service, so no messages "
                f"reach this bot. Move it there with `{CMD} signal import`, or link it with "
                f"`{CMD} signal link {label}`.")


def restart_gateway_for_signal() -> None:
    say("restarting the gateway so it connects...")
    compose("restart", "gateway")
    wait_for_gateway()


def cmd_signal_status(_: argparse.Namespace) -> None:
    env = read_env()
    if not signal_enabled(env):
        say(f"The signal service is off. Turn it on by linking an account: `{CMD} signal link <profile>`,\n"
            f"or by moving one a bot set up in its sandbox: `{CMD} signal import`.")
    held = None
    if signal_enabled(env):
        compose("ps", "signal", "--format", "table {{.Service}}\t{{.Status}}", quiet=False)
        answer = signal_rpc("listAccounts", timeout=10)
        if "result" in answer:
            held = [a.get("number", "?") for a in answer["result"]]
            say(f"Accounts in the signal service: {', '.join(map(masked, held)) or 'none yet'}")
        else:
            say(f"The signal service did not answer: {answer['error'].get('message')}")
    for name, vals in signal_profiles().items():
        if vals.get("SIGNAL_ACCOUNT"):
            url, label = vals.get("SIGNAL_HTTP_URL", ""), "hub" if name == "default" else name
            if url != SIGNAL_URL:
                note = f"  <- uses {url or 'no URL'}; `{CMD} apply` points it at the service"
            elif held is not None and vals["SIGNAL_ACCOUNT"] not in held:
                note = (f"  <- not in the signal service, so nothing arrives: `{CMD} signal import` "
                        f"(or `{CMD} signal link {label}`)")
            else:
                note = "  (ok)" if held is not None else ""
            say(f"  {label}: {masked(vals['SIGNAL_ACCOUNT'])}{note}")
    for old in last_json(gateway_python(FIND_OLD_STORES, user="0"), []):
        say(f"Not moved yet: a signal-cli store in {old['profile']}'s sandbox "
            f"({', '.join(map(masked, old['numbers'])) or 'no account'}). Move it with `{CMD} signal import`.")


def cmd_signal_groups(args: argparse.Namespace) -> None:
    """The Signal groups each bot's account is in, with the IDs its Signal settings take."""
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
            say(f"  {group.get('name') or '(no name)'}" + (f"  [{', '.join(marks)}]" if marks else ""))
            say(f"    {gid}")
        missing = allowed - {"*"} - {g.get("id") for g in groups}
        if missing and groups:
            say(f"  allowed, but not a group this account is in: {', '.join(sorted(missing))}")
    say("\nTo let a bot answer in a group: in the Webapp, open that bot's Settings > Messaging > Signal and add\n"
        "the ID under \"Allowed group IDs\" (one entry per group, or * for every group); for its Routines to post\n"
        "there, set \"Home channel\" to group:<ID>. Then: docker compose restart gateway")


def cmd_signal_link(args: argparse.Namespace) -> None:
    profile = "default" if args.profile == "hub" else args.profile
    if profile not in list_profiles():
        die(f"no profile named {args.profile}")
    start_signal_service()
    answer = signal_rpc("startLink", timeout=60)
    uri = (answer.get("result") or {}).get("deviceLinkUri")
    if not uri:
        die(f"signal-cli could not start linking: {answer.get('error', {}).get('message')}")
    say("\nOn the phone that owns the Signal account: Signal > Settings > Linked devices > Link new device,"
        "\nthen scan this code (it expires after a few minutes):\n")
    compose("exec", "-T", "-u", "hermes", "gateway", "/opt/hermes/.venv/bin/python", "-c", QR,
            stdin=uri.encode(), quiet=False)
    say("waiting for the phone...")
    answer = signal_rpc("finishLink", {"deviceLinkUri": uri, "deviceName": args.name}, timeout=600)
    number = (answer.get("result") or {}).get("number")
    if not number:
        die(f"linking did not finish: {answer.get('error', {}).get('message')}")
    say(f"linked {masked(number)} as \"{args.name}\"")
    use_signal_account(profile, number)
    restart_gateway_for_signal()
    say(f"\nDone. Send the bot a message from Signal's Note to Self on that phone. `{CMD} signal status` shows "
        "the setup.")


def cmd_signal_import(args: argparse.Namespace) -> None:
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
    start_signal_service()  # builds the image and turns it on in .env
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
            die("signal-cli could not load the copied store (`docker compose logs signal` says why), so nothing "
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


def sandbox_docker(*args: str) -> subprocess.CompletedProcess:
    """Docker on the private daemon that holds every bot's sandbox container. Admin work goes to
    the daemon directly: the gateway's socket (sandbox-guard) refuses calls such as image prune."""
    return compose("exec", "-T", "sandbox-host", "docker", "-H", "unix:///run/dockerd/docker.sock", *args,
                   check=False)


def bot_label(profile: str) -> str:
    return "hub" if profile == "default" else profile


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


# A sandbox's browser keeps its profile (cookies, so its site logins) in the home folder of Hermes's
# desktop user inside the container, not in the kept /root or /workspace, so a rebuilt sandbox would
# start signed out of every site. Rebuilding carries the profile over through this folder on the
# sandbox daemon's own volume, which neither the gateway nor any bot can see and backups leave out.
CARRYOVER = "/var/lib/docker/family-browser-carryover"
PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

# sandbox-host shell: save the browser profile of stopped container $1 into $2 ($3 = desktop user).
SAVE_BROWSER = r"""
set -eu
D="docker -H unix:///run/dockerd/docker.sock"
cid=$1; dest=$2; user=$3
home=$($D cp "$cid:/etc/passwd" - 2>/dev/null | tar -xO 2>/dev/null | awk -F: -v u="$user" '$1 == u {print $6}')
if [ -z "$home" ] || [ "$home" = /root ]; then echo kept; exit 0; fi  # /root is a kept folder already
mkdir -p "$(dirname "$dest")"; chmod 700 "$(dirname "$dest")"
rm -rf "$dest.new"; mkdir "$dest.new"
if $D cp -a "$cid:$home/.hermes/bot-desktop/browser-profile" "$dest.new/browser-profile" >/dev/null 2>&1; then
  printf %s "$home" > "$dest.new/home"; rm -rf "$dest"; mv "$dest.new" "$dest"; echo saved
else
  rm -rf "$dest.new"; echo none  # this browser was never used; an older saved copy, if any, stays
fi
"""

# sandbox-host shell: put the profile saved in $2 into running container $1 for desktop user $3,
# unless its browser has been used there already (then that newer profile wins and the saved one
# stays where it is). The copy loses file ownership on the way, so it is handed back to the user.
RESTORE_BROWSER = r"""
set -eu
D="docker -H unix:///run/dockerd/docker.sock"
cid=$1; saved=$2; user=$3
home=$(cat "$saved/home"); parent="$home/.hermes/bot-desktop"; target="$parent/browser-profile"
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


def sandbox_host_sh(script: str, *args: str) -> str:
    """Run a shell script on sandbox-host; returns its last line of output."""
    out = text(compose("exec", "-T", "sandbox-host", "sh", "-c", script, "sh", *args, check=False, timeout=600))
    lines = out.strip().splitlines()
    return lines[-1] if lines else "error"


def saved_browser_profiles() -> list[str]:
    """Profiles whose browser profile was saved by an earlier rebuild and not put back yet."""
    out = text(compose("exec", "-T", "sandbox-host", "sh", "-c", f"ls {CARRYOVER} 2>/dev/null || true", check=False))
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
        return "browser logins carried over"
    if result == "in-use":
        return (f"kept the browser logins it has now (it was used after the rebuild); the older saved copy is\n"
                f"    on sandbox-host (delete it with: docker compose exec sandbox-host rm -r {CARRYOVER}/{profile})")
    return f"not put back ({result})"


def refresh_sandboxes(outdated: list[tuple[str, str]]) -> None:
    """Rebuild these sandboxes on the new image, carrying each browser's logins over."""
    if outdated:
        say(f"moving {', '.join(sorted(bot_label(p) for _, p in outdated))} onto the new sandbox image...")
    user = text(compose("exec", "-T", "-u", "hermes", "-w", "/opt/hermes", "gateway", "/opt/hermes/.venv/bin/python",
                        "-c", "from bots.desktop.sandbox_host import DESKTOP_USER as u; print(u)", check=False))
    user = (re.findall(r"^[a-z_][a-z0-9_-]*$", user, re.M) or ["pn"])[-1]
    if outdated:  # the browsers stop writing before their profiles are copied
        sandbox_docker("stop", "-t", "15", *(cid for cid, _ in outdated))
    removed: set[str] = set()
    for cid, profile in outdated:
        saved = sandbox_host_sh(SAVE_BROWSER, cid, f"{CARRYOVER}/{profile}", user)
        if saved not in ("saved", "none", "kept"):
            say(f"  {bot_label(profile)}: left on the old image, its browser profile could not be saved ({saved})")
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
            say(f"  {profile}: this bot no longer exists; its saved browser profile is in {CARRYOVER}/{profile}\n"
                f"    on sandbox-host (delete it with: docker compose exec sandbox-host rm -r {CARRYOVER}/{profile})")
    if retry:
        say(f"  A browser profile that was not put back is kept aside; `{CMD} update --sandboxes` tries again.")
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
    say("pulling the official images named in .env / compose.yaml...")
    compose("pull", "--ignore-buildable", quiet=False)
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
            "(/workspace, /root and browser logins are kept; anything left running in those sandboxes stops).")


def cmd_backup(_: argparse.Namespace) -> None:
    out_dir = ROOT / "backups"
    out_dir.mkdir(exist_ok=True)
    stamp = f"{dt.datetime.now():%Y%m%d-%H%M%S}"
    target = out_dir / f"hermes-data-{stamp}.tar.gz"
    # The Signal accounts live in their own volume, saved next to it under the same timestamp.
    archives = [(target, "gateway", "/opt/data")]
    if signal_enabled(read_env()):
        archives.append((out_dir / f"signal-data-{stamp}.tar.gz", "signal", SIGNAL_STORE))
    say("stopping Hermes briefly for a consistent copy...")
    compose("stop", "door", "gateway", *(["signal"] if len(archives) > 1 else []))
    try:
        for path, service, folder in archives:
            with path.open("wb") as f:
                proc = subprocess.run(
                    ["docker", "compose", "run", "--rm", "--no-deps", "-T", "--entrypoint", "tar", service,
                     "-C", folder, "-czf", "-", "."],
                    cwd=ROOT, stdout=f, stderr=subprocess.PIPE)
            if proc.returncode not in (0, 1):  # 1 = a file changed while reading; the archive is still complete
                path.unlink(missing_ok=True)
                die(f"backup failed: {proc.stderr.decode(errors='replace').strip()}")
    finally:
        compose("up", "-d", quiet=False)
    for path, _, _ in archives:
        say(f"saved {path} ({path.stat().st_size / 1e6:.1f} MB)")
    say("It contains API keys, chats" + (" and the Signal accounts' keys" if len(archives) > 1 else "") +
        f": store it safely.\nAlso keep {ENV_FILE.name} and family.toml; together they rebuild everything.")


def cmd_restore(args: argparse.Namespace) -> None:
    source = Path(args.file).resolve()
    if not source.exists():
        die(f"{source} not found")
    if not args.yes:
        answer = input(f"This REPLACES all Hermes state (profiles, keys, chats, memory) with {source.name}. "
                       "Type 'restore' to continue: ")
        if answer.strip() != "restore":
            die("cancelled")
    compose("up", "-d", "--build", "sandbox-host", "sandbox-guard", quiet=False)
    compose("stop", "door", "gateway", check=False)
    with source.open("rb") as f:
        proc = subprocess.run(
            ["docker", "compose", "run", "--rm", "--no-deps", "-T", "-u", "0", "--entrypoint", "sh", "gateway", "-c",
             "find /opt/data -mindepth 1 -maxdepth 1 -exec rm -rf {} + && tar -C /opt/data -xzf -"],
            cwd=ROOT, stdin=f, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        die(f"restore failed: {proc.stderr.decode(errors='replace').strip()}")
    signal_archive = source.with_name(source.name.replace("hermes-data-", "signal-data-", 1))
    if signal_archive != source and signal_archive.exists():
        turn_on_signal()
        compose("stop", "signal", check=False)
        with signal_archive.open("rb") as f:
            proc = subprocess.run(
                ["docker", "compose", "run", "--rm", "--no-deps", "-T", "-u", "0", "--cap-add", "CHOWN",
                 "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER", "--entrypoint", "sh", "signal", "-c",
                 f"find {SIGNAL_STORE} -mindepth 1 -delete && tar -C {SIGNAL_STORE} -xzf - "
                 f"&& chown -R 10000:10000 {SIGNAL_STORE}"],
                cwd=ROOT, stdin=f, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            die(f"restoring the Signal accounts failed: {proc.stderr.decode(errors='replace').strip()}")
        say(f"Signal accounts restored from {signal_archive.name}")
    say("state restored; re-applying family.toml...")
    cmd_apply(args)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("--no-prompt", action="store_true", help="keep family.toml as it is and only generate secrets")
    init.set_defaults(fn=cmd_init)
    for name, fn in (("apply", cmd_apply), ("status", cmd_status), ("logins", cmd_logins),
                     ("backup", cmd_backup), ("context", cmd_context)):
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
    restore = sub.add_parser("restore")
    restore.add_argument("file")
    restore.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    restore.set_defaults(fn=cmd_restore)
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
