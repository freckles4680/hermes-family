# Runs in an account's container as `hermes`, once for each bot, HERMES_HOME = that bot's home (scripts/accounts.py,
# `./accounts apply`). Gets as JSON on stdin how the bot should be:
#   settings   [[key, value], ...] as for `hermes config set`. Each is written when it is new, or when its value is another
#              one than the last time. So what someone chose in their Webapp stays, and a change in family.toml or .env
#              still gets there.
#   now        the same, but written in any case
#   profile    {"description": ..., "display_name": ...}
#   soul       the text that replaces SOUL.md, if family.toml has one
#   signal     who may write to the bot, see let_in()
# Prints one JSON line: {"changed": [keys], "dropped": [who may no longer write to it]}.
import hashlib, json, os, sys
from pathlib import Path

os.umask(0o077)
out, sys.stdout = sys.stdout, sys.stderr      # Hermes says on stdout what it sets
home = Path(os.environ["HERMES_HOME"])
notes_file = home / "accounts-apply.json"     # what the last run set; values only as fingerprints, because some are keys
want = json.load(sys.stdin)
try:
    notes = json.loads(notes_file.read_text())
except (OSError, ValueError):
    notes = {}
changed, dropped = [], []

from hermes_cli.config import get_env_value, read_raw_config, set_config_value, unset_config_value
from hermes_cli.profiles import read_profile_meta, write_profile_meta


def is_new(what, value):
    mark = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]
    before, notes[what] = notes.get(what), mark
    return before != mark


def write(key, value):
    set_config_value(key, value if isinstance(value, str) else json.dumps(value), force=True)
    changed.append(key)


def config(*path):
    found = read_raw_config()
    for key in path:
        found = found.get(key) if isinstance(found, dict) else None
    return found


def ids(value):
    return [i.strip() for i in value.split(",") if i.strip()] if isinstance(value, str) else [str(i) for i in value or []]


def let_in(want, moved):
    """Let these people write to the bot over Signal, and nobody any more that only an earlier run let in. What was set by
    hand stays, except when the bot `moved` to another number: then a list that was made for the old one no longer counts.
    `allowed`: the IDs of people who may write to it directly; `groups`: Signal groups in which everybody may; `admins`:
    its owner's IDs, for whom every slash command works, and `commands` those for everybody else; `chats`: what the bot is
    told about each chat; `home`: where Routines report, if nobody chose another place."""
    before = notes.get("signal") or {}

    def renewed(now, key, new):
        now = [] if moved else ids(now)
        return [i for i in now if i in new or i not in before.get(key, [])] + [i for i in new if i not in now]

    if moved:
        dropped.extend(i for i in ids(get_env_value("SIGNAL_ALLOWED_USERS")) if i not in {*before.get("allowed", []), *want["allowed"]})
        if get_env_value("SIGNAL_ALLOW_ALL_USERS"):
            unset_config_value("SIGNAL_ALLOW_ALL_USERS")
            changed.append("SIGNAL_ALLOW_ALL_USERS")
            dropped.append("everybody")
        from gateway.pairing import PairingStore
        approved = PairingStore()
        for someone in approved.list_approved("signal"):
            approved.revoke("signal", someone["user_id"])
            dropped.append(someone["user_id"])
    for name, key in (("SIGNAL_ALLOWED_USERS", "allowed"), ("SIGNAL_GROUP_ALLOWED_USERS", "groups")):
        now = get_env_value(name) or ""
        if (new := renewed(now, key, want[key])) != ids(now):
            write(name, ",".join(new)) if new else (unset_config_value(name), changed.append(name))
    now = get_env_value("SIGNAL_HOME_CHANNEL") or ""
    if now != want["home"] and (moved or now in ("", before.get("home"))):
        write("SIGNAL_HOME_CHANNEL", want["home"]) if want["home"] else (
            unset_config_value("SIGNAL_HOME_CHANNEL"), changed.append("SIGNAL_HOME_CHANNEL"))
    extra = config("platforms", "signal", "extra") or {}
    for name, key, new in (("allow_admin_from", "admins", want["admins"]), ("group_allow_admin_from", "admins", want["admins"]),
                           ("user_allowed_commands", "commands", want["commands"]),
                           ("group_user_allowed_commands", "commands", want["commands"]),
                           ("group_allowed_chats", "chats", [f"group:{group}" for group in want["groups"]])):
        if (new := renewed(extra.get(name), key, new)) != ids(extra.get(name)):
            write(f"platforms.signal.extra.{name}", new)
    now = config("platforms", "signal", "channel_overrides") or {}
    new = {chat: about for chat, about in now.items() if chat in want["chats"] or chat not in before.get("chats", [])}
    for chat, about in want["chats"].items():
        new[chat] = {**(new.get(chat) or {}), "system_prompt": about}
    if new != now:
        write("platforms.signal.channel_overrides", new)
    notes["signal"] = {"home": want["home"], **{key: list(want[key]) for key in ("allowed", "groups", "admins", "commands", "chats")}}


number = dict(want.get("now", [])).get("SIGNAL_ACCOUNT", "")
moved = bool(number) and number != get_env_value("SIGNAL_ACCOUNT")
for key, value in want.get("settings", []):
    if is_new(key, value):
        write(key, value)
for key, value in want.get("now", []):
    write(key, value)
if about := {key: value for key, value in (want.get("profile") or {}).items() if value and is_new(key, value)}:
    if any(read_profile_meta(home).get(key) != value.strip() for key, value in about.items()):
        write_profile_meta(home, **about)
        changed += about
if want.get("soul") and is_new("soul", want["soul"]):
    (home / "SOUL.md").write_text(want["soul"].strip() + "\n")
    changed.append("soul")
if "signal" in want:
    let_in(want["signal"], moved)
notes_file.write_text(json.dumps(notes, indent=1))
print(json.dumps({"changed": changed, "dropped": dropped}), file=out)
