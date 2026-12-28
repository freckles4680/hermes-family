"""Bots that people make in the Webapp: whose they are, and what they have to know.

Hermes doesn't note who makes a bot, and a new bot knows nothing about this setup. So in the gateway this runs as a small
plugin of Hermes (`new-bots` in compose.yaml). It puts a new bot into its maker's section of the Bots list, next to that
person's own bot, and gives it the family's setup before its first chat. When somebody deletes a bot, its sandbox goes too.
`./family apply` copies this file to /etc/family, with what it has to know in new_bots.json. It also runs it itself, for the
bots that are there already.
"""

import asyncio
import contextvars
import functools
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

log = logging.getLogger("family.new_bots")
signed_in = contextvars.ContextVar("signed_in", default="")  # who sent what Hermes is working on, as the door says
one_at_a_time = threading.Lock()


# --- the rules (nothing of Hermes in here, because scripts/accounts.py uses them too) ---


def own_bot(person: str) -> str:
    return "default" if person == "hub" else person


def has_sign_in(name: str, people) -> bool:
    """The hub's or a member's own bot. (Somebody may also call one of theirs "hub".)"""
    return name in map(own_bot, people)


def whose(bots: dict[str, dict], people) -> dict[str, str]:
    """Whose each bot without a sign-in is: the person's in whose section of the Bots list it is, or else its maker's. Empty
    when nobody knows. `people` are the members, and "hub" for the family as a whole."""
    def section(person: str) -> str:
        own = bots.get(own_bot(person), {})  # a new member's can still be in the section of whoever made it
        return own.get("section", "") if own.get("owner", "") in ("", person) else ""

    found = {}
    for name, bot in bots.items():
        if has_sign_in(name, people):
            continue
        here = [p for p in people if bot.get("section") and bot["section"] in (section(p), f"family-{p}")]
        noted = bot.get("owner", "") if bot.get("owner") in people else ""
        found[name] = here[0] if len(here) == 1 else noted
    return found


def sort(bots: dict[str, dict], people: dict[str, str], new: str = "") -> tuple[dict[str, str], set[str]]:
    """Puts each bot into the section of the person it belongs to. Only once, so what people change in the Bots list
    stays. As long as there are only the people's own bots, the list has no sections. Gives whose the others are, and which
    bots have changed."""
    def deserted(bot: dict) -> bool:  # the section of somebody who is no member any more
        return bot["section"].startswith("family-") and bot["section"].removeprefix("family-") not in people

    owners, changed = whose(bots, people), set()
    if not owners and not any(bot["owner"] for bot in bots.values()):
        return {}, changed
    settled = [bot for person in people if (bot := bots.get(own_bot(person))) and bot["owner"] == person]
    flat = bool(settled) and not any(bot["section"] for bot in settled)  # somebody took all sections out again
    for person, label in people.items():
        if (bot := bots.get(own_bot(person))) and bot["owner"] != person:
            if bot["owner"] or not bot["section"]:
                bot |= {"section": "", "called": ""} if flat else {"section": f"family-{person}", "called": label}
            bot["owner"] = person
            changed.add(own_bot(person))
    for name, person in owners.items():
        bot, person = bots[name], person or "hub"
        if name == new or deserted(bot) or not (bot["owner"] or bot["section"]):
            near = [bots.get(own_bot(person)) or {"section": f"family-{person}", "called": people[person]},
                    *(bots[other] for other, owner in owners.items() if owner == person and other != name)]
            place = next((b for b in near if b["section"] and not deserted(b)), {"section": "", "called": ""})
            bot |= {"section": place["section"], "called": place["called"]}
            changed.add(name)
        if bot["owner"] != person:
            bot["owner"] = person
            changed.add(name)
        owners[name] = person
    return owners, changed


def one_line(words: object, most: int = 300) -> str:
    """What somebody typed about a bot, as it goes into the setup text of the others."""
    return " ".join(str(words or "").replace("<!", "‹!").split())[:most]  # so that it can't end the marked block in SOUL.md


def title(name: str) -> str:
    return " ".join(part.capitalize() for part in re.split("[-_]+", name) if part) or name


# --- in the gateway ----------------------------------------------------------------


def all_bots() -> dict[str, dict]:
    import hermes_yaml
    from hermes_cli.profiles import get_profile_dir, list_profile_names

    def part(of: object, key: str) -> dict:
        return of[key] if isinstance(of, dict) and isinstance(of.get(key), dict) else {}

    found = {}
    for name in list_profile_names():
        home = Path(get_profile_dir(name))
        try:
            about = hermes_yaml.safe_load((home / "profile.yaml").read_text(encoding="utf-8-sig")) or {}
        except FileNotFoundError:
            about = {}
        except Exception as problem:  # it stays as it is: writing into it would lose what it says
            log.warning("%s: its profile.yaml can't be read (%s)", name, problem)
            continue
        meta = part(about, "ui_meta")
        looks, revisions = part(meta, "hermes-bots"), part(about, "_ui_meta_revisions")
        found[name] = {"home": home, "owner": str(part(meta, "family").get("owner") or ""),
                       "section": str(looks.get("sectionId") or ""), "called": str(looks.get("sectionName") or ""),
                       "title": one_line(looks.get("title") or about.get("display_name") or title(name), 80),
                       "description": one_line(about.get("description")),
                       "looks": looks, "revisions": {key: int(revisions.get(key) or 0) for key in ("hermes-bots", "family")}}
    return found


def put(bot: dict) -> None:
    """Whose a bot is, and its section, in the place where the Webapp keeps sections. Hermes's own function refuses when
    somebody has changed this bot since it was read."""
    from tui_gateway.server import _configure_ui_meta
    place = {"sectionId": bot["section"] or None, "sectionName": bot["called"] or None}
    looks = {**bot["looks"], **(place if bot["section"] or "sectionId" in bot["looks"] else {})}
    done = {}
    _configure_ui_meta(bot["home"], {"ui_meta": {"hermes-bots": looks, "family": {"owner": bot["owner"]}},
                                     "ui_meta_expected_revisions": bot["revisions"]}, done)
    if not done.get("ui_meta"):
        raise RuntimeError(f"its profile.yaml did not take the change ({done})")


def tidy_list(people: dict[str, str], new: str = "", maker: str = "") -> tuple[dict[str, dict], dict[str, str]]:
    """Reads all bots, sorts them, and writes what has changed. Gives the bots, and whose the ones without a sign-in are."""
    for chance in range(3):
        bots = all_bots()
        if new in bots:  # also a copy of another bot, which brought along whose that one is
            bots[new] |= {"owner": maker, "section": "", "called": ""}
        owners, changed = sort(bots, people, new)
        try:
            for name in sorted(changed):
                put(bots[name])
            return bots, owners
        except RuntimeError:
            if chance == 2:
                raise
    return {}, {}


def maker(people) -> str:
    """Who is signed in at the family's Webapp. A member's own dashboard (member_dashboards) says no name, but is a program of
    its own for their bot. The admin is none of the people, so what the admin makes is the whole family's."""
    home = Path(os.environ.get("HERMES_HOME", ""))
    here = signed_in.get() or (home.name if home.parent.name == "profiles" else "")
    return here if here in people else "hub"


def remove_sandbox(name: str) -> None:
    """Hermes leaves the sandbox of a deleted bot behind, and would give it to a new bot of that name. That one's files would
    then go into a folder that is no longer there. And what a sandbox has written belongs to root, so Hermes, which is not
    root, could not delete the bot's folder."""
    def docker(*args: str, check: bool = True) -> str:
        return subprocess.run(["docker", *args], check=check, capture_output=True, text=True, timeout=60).stdout

    for box in docker("ps", "-aq", "--filter", f"label=hermes-profile={name}").split():
        docker("exec", box, "chown", "-hR", f"{os.getuid()}:{os.getgid()}", "/root", "/workspace", check=False)
        docker("rm", "-f", box)


def set_up(name: str, home: Path, owner: str, family: dict) -> list:
    """The steps that give a new bot what `./family apply` gives every bot. The rest needs a restart, so it waits for apply."""
    def script(code: str, given: str) -> None:
        subprocess.run([sys.executable, "-c", code, str(home)], input=given.encode(), check=True, capture_output=True, timeout=60)

    def instructions() -> None:
        about = all_bots().get(name) or {}
        words = family["setup"][owner]
        for blank, word in (("@BOT@", name), ("@TITLE@", title(name)), ("@ABOUT@", about.get("description", ""))):
            words = words.replace(blank, word)
        script(family["set_instructions"], words)

    def settings() -> None:
        """The family's, where it has others: it can be a copy of any bot, or a blank one."""
        from hermes_cli.config import read_raw_config, set_config_value, unset_config_value
        from hermes_constants import get_default_hermes_root
        from tui_gateway.launch_profile_policy import profile_config_scope
        with profile_config_scope(get_default_hermes_root()):
            known = read_raw_config().get("model_overrides")  # what `apply` found out about the family's model
        with profile_config_scope(home):
            for key, value in family["settings"]:
                now = read_raw_config()
                for step in key.split("."):
                    now = now.get(step) if isinstance(now, dict) else None
                if str(now).lower() != value.lower():
                    set_config_value(key, value)
            if known and not read_raw_config().get("model_overrides"):
                set_config_value("model_overrides", json.dumps(known))
            if "a2a_agents" in read_raw_config():  # with these, it would write to the other bots as if it were the one it copies
                unset_config_value("a2a_agents")

    return [instructions, lambda: script(family["set_chrome"], json.dumps(family["chrome"])), settings]


def look_again(name: str, original: str, people: dict[str, str]) -> None:
    """The Webapp's "Duplicate" then gives the copy the looks of the original, and with them its section."""
    with one_at_a_time:
        bots = all_bots()
        if {name, original} <= bots.keys() and bots[name]["section"] == bots[original]["section"]:
            if (owner := bots[name]["owner"]) != whose(bots, people).get(name):
                tidy_list(people, name, owner)


def welcome(name: str, home: Path, original: str) -> None:
    """A bot has just been made, perhaps as a copy of another one. Whatever goes wrong in here, it stays made."""
    family = json.loads(Path(__file__).with_name("new_bots.json").read_text(encoding="utf-8"))
    people = family["people"]
    if has_sign_in(name, people):
        return  # `apply` makes a member's own bot, and sets it up
    owner = maker(people)
    with one_at_a_time:
        for step in [lambda: tidy_list(people, name, owner), lambda: remove_sandbox(name), *set_up(name, home, owner, family)]:
            try:
                step()
            except (Exception, SystemExit) as problem:
                said = getattr(problem, "stderr", None) or b""
                log.warning("%s: part of the family's setup is missing (%r %s). ./family apply adds it", name, problem,
                            (said if isinstance(said, str) else said.decode(errors="replace"))[-300:])
    if original:
        later = threading.Timer(10, look_again, (name, original, people))
        later.daemon = True
        later.start()


def register(_ctx: object = None) -> None:
    from hermes_cli import profile_provision, profiles
    from starlette.applications import Starlette
    make, delete, answer = profile_provision.provision_profile, profiles.delete_profile, Starlette.__call__
    if hasattr(make, "welcomes"):
        return  # Hermes loads its plugins again now and then

    async def answer_somebody(app, scope, receive, send):
        name = next((value.decode("latin-1") for key, value in scope.get("headers") or () if key == b"x-family-user"), "")
        before = signed_in.set(name)
        try:
            await answer(app, scope, receive, send)
        finally:
            signed_in.reset(before)

    @functools.wraps(make)
    def make_and_welcome(request):
        made = make(request)
        try:
            welcome(Path(made.path).name, Path(made.path), request.clone_from or "")
        except (Exception, SystemExit):
            log.warning("%s was made, but without the family's setup. ./family apply adds it", request.name, exc_info=True)
        return made

    @functools.wraps(delete)
    def clear_and_delete(name, yes=False):
        try:
            if yes and (bot := profiles.normalize_profile_name(name)) != "default":
                remove_sandbox(bot)
        except Exception:
            log.warning("%s: its sandbox could not be removed. ./family apply does it", name, exc_info=True)
        return delete(name, yes)

    make_and_welcome.welcomes = True
    Starlette.__call__, profile_provision.provision_profile = answer_somebody, make_and_welcome
    profiles.delete_profile = clear_and_delete


# --- for `./family` ------------------------------------------------------------------


def rehearse(people: dict[str, str]) -> str:
    """For `check`: whether a bot that somebody makes now would get to its maker, and get its setup. This makes none."""
    from hermes_cli import profile_provision
    from hermes_cli.plugins import discover_plugins
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    discover_plugins()
    make = profile_provision.provision_profile
    if not hasattr(make, "welcomes"):
        return "the plugin that does it (new-bots) is not running"
    plugin, somebody, said = make.__globals__, list(people)[-1], []

    async def ask() -> None:
        async def receive():
            return {"type": "http.request"}

        async def send(message):
            said.append(message.get("body", b"").decode())

        def who(_request):
            return PlainTextResponse(plugin["maker"](people))

        await Starlette(routes=[Route("/", who)])({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": [
            (b"x-family-user", somebody.encode())]}, receive, send)

    asyncio.run(ask())
    if "".join(said) != somebody:
        return "Hermes doesn't pass on who is signed in"
    family = json.loads(Path(plugin["__file__"]).with_name("new_bots.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as folder:
        home = Path(folder)
        (home / "SOUL.md").write_text("# Somebody\n")
        (home / "config.yaml").write_text("a2a_agents:\n  hub: {}\n")
        plugin["put"]({"home": home, "owner": somebody, "section": "family-x", "called": "X", "looks": {},
                       "revisions": {"hermes-bots": 0, "family": 0}})
        for step in plugin["set_up"]("somebody", home, somebody, family):
            step()
        got = [(home / name).read_text() for name in ("profile.yaml", "SOUL.md", "config.yaml")]
        if not ("sectionId: family-x" in got[0] and "family setup" in got[1] and "a2a_agents" not in got[2]):
            return "what it writes for a new bot does not arrive"
    return "ok"


def look(what: str, people: dict[str, str]) -> dict:
    """The bots without a sign-in: `sort` puts them where they belong, before `apply` sets them up; `list` only looks."""
    from hermes_cli.config import read_raw_config
    from tui_gateway.launch_profile_policy import profile_config_scope
    before = all_bots()
    known = whose(before, people)
    bots, owners = tidy_list(people) if what == "sort" else (before, known)

    def model(bot: dict) -> list[str]:
        with profile_config_scope(bot["home"]):
            now = read_raw_config().get("model")
        return [str(now.get(key) or "") for key in ("provider", "base_url", "default")] if isinstance(now, dict) else []

    return {"model": model(bots["default"]), "more": [
        {"name": name, "owner": owners[name] or "hub", "unknown": not known.get(name), "title": bots[name]["title"],
         "was": before.get(name, {}).get("owner", ""),
         "description": bots[name]["description"], "model": model(bots[name])} for name in sorted(owners)]}


if __name__ == "__main__":
    out, sys.stdout = sys.stdout, sys.stderr  # Hermes says things on stdout
    asked = json.load(sys.stdin)
    if asked["do"] == "rehearse":
        print(json.dumps({"rehearsal": rehearse(asked["people"])}), file=out)
    else:
        print(json.dumps(look(asked["do"], asked["people"])), file=out)
