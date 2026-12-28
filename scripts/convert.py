# Turns bots of the family's shared Hermes into a Hermes of their own (scripts/accounts.py, `./accounts restore`).
#
# Runs in an account's data-tools container, with that account off. /src has the family's data as a backup holds it,
# read-only; the result goes to /opt/data/.restore/new and /data/signal/.restore/new. argv[1], as JSON:
#   main      the bot that becomes the account's main bot: a profile, or "default" for the hub
#   more      other bots that move in with it, under their own names
#   numbers   the Signal numbers that this account gets
#   prefs     the file in family-prefs with this person's look of the Webapp
# Prints one JSON line about what it did.
#
# A folder can't simply be moved, because Hermes keeps with every chat which bot, folder and settings it was made
# with, and refuses to go on with a chat when those don't fit any more. This is written for Hermes 1.0 and 1.1.
import json, os, re, shutil, sqlite3, sys, tempfile
from pathlib import Path
from ruamel.yaml import YAML

SRC, NEW, NEW_SIGNAL = Path("/src"), Path("/opt/data/.restore/new"), Path("/data/signal/.restore/new")
HOME = "/opt/data"                      # of the main bot, before (the hub's) and after
OWNER = (10000, 10000)
want = json.loads(sys.argv[1])
told = {"tasks": 0, "removed": {"chats": 0, "messages": 0}, "sign_ins": set()}
yaml = YAML()
yaml.preserve_quotes = True
yaml.width = 1 << 16

# Left behind: what belongs to the old machine or is made again, and copies of old settings, with other bots' keys.
LEAVE = re.compile(r"\.lock$|\.pid$|\.sock$|^request_dump_|^\.env\.bak-|^config\.yaml\.bak-|^\.skills_prompt_snapshot\.json$|^\.clean_shutdown$")
LEAVE_AT_TOP = {"logs", "runtime", "backups", "sandboxes", "bot-desktop", "bot_relay", "a2a_conversations", "a2a_audit.jsonl",
                "channel_directory.json", "gateway_state.json", "gateway-starts.log", "spawn-ledger.json", "processes.json",
                "state", "webapp", "install_id", "profiles", ".local"}
LEAVE_IN = {"cache": {"scratch"}, "cron": {"dispatch_held.json", "ticker_heartbeat", "ticker_last_success"}}


def special(folder, names) -> set[str]:
    """Pipes and the like. They are of no use without the program that made them, and can't be copied."""
    return {n for n in names if not os.path.islink(path := os.path.join(folder, n)) and not os.path.isfile(path) and not os.path.isdir(path)}


def copy_home(old: Path, new: Path):
    def leave(folder, names):
        top = str(Path(folder).relative_to(old))
        return (special(folder, names) | {n for n in names if LEAVE.search(n)}
                | (LEAVE_AT_TOP if top == "." else LEAVE_IN.get(top, set())) & set(names))
    shutil.copytree(old, new, symlinks=True, ignore=leave, dirs_exist_ok=True)


def merge(old: Path, new: Path, leave=()):
    """Copy what is in one folder into another. Where a name is taken, the newcomer gets " (2)"."""
    if not old.is_dir() or old.is_symlink():
        return
    new.mkdir(parents=True, exist_ok=True)
    for item in old.iterdir():
        target, n, folder = new / item.name, 2, item.is_dir() and not item.is_symlink()
        if item.name in leave or not (folder or item.is_symlink() or item.is_file()):
            continue
        if folder and target.is_dir() and not target.is_symlink():
            merge(item, target)
            continue
        while os.path.lexists(target):
            target, n = new / f"{item.name} ({n})", n + 1
        shutil.copytree(item, target, symlinks=True, ignore=special) if folder else shutil.copy2(item, target, follow_symlinks=False)


def files_of_its_sandbox(bot: str, old: Path, new: Path):
    """/workspace -> <home>/workspace, /root -> <home>/home (what ~ means to its tools), and its browser."""
    for name in ("workspace", "home"):
        (new / name).mkdir(exist_ok=True)
        for task in sorted((old / "sandboxes" / "docker").glob("*")):
            if task.name != "prompt-backend-probe":
                merge(task / name, new / name, leave={".hermes"})   # that one only has mount points in it
    screen = SRC / "browsers" / bot
    merge(screen / "files", new / "home")
    if (screen / "browser-profile").is_dir():
        shutil.copytree(screen / "browser-profile", new / "bot-desktop" / "browser-profile", symlinks=True, dirs_exist_ok=True,
                        ignore=lambda folder, names: special(folder, names) | {n for n in names if n.startswith("Singleton") or n == "DevToolsActivePort"})


# --- old paths --------------------------------------------------------------------


# What a bot sends and receives is in cache/NAME of its folder, or in a folder with an older name as long as that isn't empty.
OLDER = {"documents": "document_cache", "images": "image_cache", "audio": "audio_cache", "videos": "video_cache",
         "screenshots": "browser_screenshots", "web": "web_cache", "delegation": "delegation_cache"}


def new_paths(old: Path, old_home: str, home: str):
    rule = lambda pattern, new: (re.compile(r"(?<![\w./-])" + pattern + "(?=/)"), new)
    # In a sandbox, ~/.hermes has these folders and the bot's skills, straight from its own folder.
    rules = [rule(r"(?:/root|~)/\.hermes/cache/" + part, f"{home}/{older}") for part, older in OLDER.items()
             if (old / older).is_dir() and any((old / older).iterdir())]
    rules += [rule(r"(?:/root|~)/\.hermes", home), rule("/root", home + "/home")]
    if old_home != home:
        rules.append((re.compile(re.escape(old_home) + r"(?![\w-])"), home))
    if home != HOME:   # /workspace is the main bot's folder (compose.account.yaml)
        rules.append((re.compile(r"(?<![\w./-])/workspace(?![\w-])"), home + "/workspace"))

    def fix(value):
        if isinstance(value, str):
            for old, new in rules:
                value = old.sub(lambda _, new=new: new, value)
        elif isinstance(value, list):
            value[:] = [fix(v) for v in value]
        elif isinstance(value, dict):
            for key in list(value):
                value[key] = fix(value[key])
        return value
    return fix


def fix_text(file: Path, fix):
    try:
        old = file.read_bytes().decode()
    except UnicodeDecodeError:
        return
    if "\0" not in old and (new := fix(old)) != old:
        file.write_bytes(new.encode())


def fix_texts(home: Path, fix):
    """What the bot goes by: its rules, memory, Routines with their scripts, and own skills. Hermes' skills stay as they
    are, because it no longer updates one that was changed."""
    try:
        bundled = {line.partition(":")[0] for line in (home / "skills/.bundled_manifest").read_text().splitlines()}
    except OSError:
        bundled = set()
    for file in [home / "SOUL.md", home / "cron/jobs.json", *(home / "memories").rglob("*"), *(home / "skills").rglob("*")]:
        if (file.suffix in (".md", ".json", ".yaml", ".yml", ".txt", ".py", ".sh") and file.is_file() and not file.is_symlink()
                and not bundled & set(file.relative_to(home).parts)):
            fix_text(file, fix)
    for file in (home / "scripts").rglob("*"):
        if file.is_file() and not file.is_symlink() and file.stat().st_size < 1 << 20:
            fix_text(file, fix)


def ssh_keys(fix):
    """ssh, and git with it, doesn't go by ~: it takes the folder of the user it runs as, and that is /opt/data for all
    bots of an account. So the main bot's keys are in both places."""
    theirs, ours = NEW / "home/.ssh", NEW / ".ssh"
    if theirs.is_dir() and not theirs.is_symlink():
        merge(theirs, ours)
        if (ours / "config").is_file():
            fix_text(ours / "config", fix)
        for folder, _, files in os.walk(ours):
            os.chmod(folder, 0o700)
            for name in files:
                if not os.path.islink(path := os.path.join(folder, name)):
                    os.chmod(path, 0o600)


# --- settings ---------------------------------------------------------------------


def settings_for_one(config: dict):
    """Take out of a config.yaml what only the family's stack has. Every chat keeps a copy of its own."""
    config.pop("a2a_agents", None)
    if isinstance(config.get("platforms"), dict):
        config["platforms"].pop("a2a", None)
    if isinstance(config.get("bot_desktop"), dict):
        config["bot_desktop"].pop("placement", None)
    for tools in (config.get("platform_toolsets") or {}).values():
        while isinstance(tools, list) and "a2a" in tools:
            tools.remove("a2a")
    if isinstance(terminal := config.get("terminal"), dict):
        for key in [k for k in terminal if k.startswith(("docker_", "container_"))]:
            del terminal[key]
        terminal["backend"] = "local"


def fix_settings(home: Path, path: str, fix):
    if (file := home / "config.yaml").exists():
        config = yaml.load(file.read_text()) or {}
        config["terminal"] = config.get("terminal") or {}
        settings_for_one(config)
        config["terminal"]["cwd"] = path + "/workspace"
        if not want["more"]:   # Hermes noted there that it serves several bots, and one that does expects it in fix_waiting()
            for part in (config, config.get("gateway")):
                if isinstance(part, dict):
                    part.pop("multiplex_profiles", None)
        fix(config)
        with file.open("w") as out:
            yaml.dump(config, out)
    if (file := home / ".env").exists():
        lines = file.read_text().splitlines(True)
        number = next((m[1] for line in lines if (m := re.match(r"\s*(?:export\s+)?SIGNAL_ACCOUNT\s*=\s*[\"']?(\+?\d+)", line))), "")
        drop = r"TERMINAL_\w+|A2A_PEER_TOKENS|A2A_AGENT_NAME|GATEWAY_MULTIPLEX_PROFILES" + ("" if number in want["numbers"] else r"|SIGNAL_\w+")
        file.write_text("".join(line for line in lines if not re.match(rf"\s*(export\s+)?({drop})\s*=", line)))


def leave_section(home: Path):
    """The family's list of bots has a section for each person (new_bots.py). Here, every bot is the same person's."""
    if (file := home / "profile.yaml").exists():
        about = yaml.load(file.read_text())
        meta = about.get("ui_meta") if isinstance(about, dict) else None
        if isinstance(meta, dict) and meta.pop("family", None):
            if isinstance(looks := meta.get("hermes-bots"), dict) and str(looks.get("sectionId")).startswith("family-"):
                looks.pop("sectionId"), looks.pop("sectionName", None)
            with file.open("w") as out:
                yaml.dump(about, out)


# --- chats ------------------------------------------------------------------------


def fix_policy(policy: dict, old_home: str, home: str, fix) -> bool:
    """What a chat may use, as Hermes noted it when the chat began. Returns whether its commands ran in the sandbox,
    that is, in /workspace, whatever folder is noted."""
    config = json.loads(policy["config_json"])
    settings_for_one(config)
    policy["config_json"] = json.dumps(fix(config))
    for name, value in list(policy.items()):
        if name not in ("config_json", "config_secret_ref"):
            policy[name] = fix(value) if isinstance(value, str) else value
    terminal = json.loads(policy["terminal_json"])
    sandboxed = (terminal.get("TERMINAL_ENV") == "docker"
                 and str(terminal.get("TERMINAL_DOCKER_MOUNT_CWD_TO_WORKSPACE")).lower() not in ("1", "true"))
    if sandboxed:
        policy["cwd"] = home + "/workspace"
    if terminal.get("TERMINAL_ENV") in ("docker", "local"):   # Hermes only takes it when both name the same folder
        terminal["TERMINAL_ENV"], terminal["TERMINAL_CWD"] = "local", policy["cwd"]
    policy["terminal_json"] = json.dumps(terminal)
    kind, _, secrets = (policy.get("config_secret_ref") or "").partition(":")
    if kind == "profile-config-v1":   # where the keys are that the settings refer to
        secrets = json.loads(secrets)
        for key in ("home", "profile"):
            if secrets.get(key) == old_home:
                secrets[key] = home
        for key in ("bound", "entries"):
            if key in secrets:
                secrets[key] = [entry for entry in secrets[key] if entry[0][0] != "a2a_agents"]
        policy["config_secret_ref"] = kind + ":" + json.dumps(secrets, sort_keys=True)
    return sandboxed


route = lambda bot: "agent:main:" if bot == "default" else f"agent:{bot}:"   # how the keys of its chats begin
columns = lambda db, table, where="main": [row[1] for row in db.execute(f"pragma {where}.table_info({table})")]   # Hermes makes some tables only when it needs them


def from_the_hub(db):
    """For all its bots together, Hermes keeps in the main bot's database which chat a message belongs to, with the model
    that was picked there, and the answers that no messaging app has taken yet. So far that was the hub's."""
    for bot in (want["main"], *want["more"]):
        folder, own = SRC / "hermes-data/profiles" / bot, (len(route(bot)), route(bot))
        if not (folder / "state.db").exists():
            continue
        db.commit()   # nothing can be attached or detached in the middle of a change
        chats = "main"
        if bot != want["main"]:
            db.execute("attach ? as theirs", (f"file:{folder}/state.db?mode=ro&immutable=1",))
            chats = "theirs"
        hubs = f"""from hub.gateway_routing where substr(session_key, 1, ?) = ?
            and case when json_valid(entry_json) then json_extract(entry_json, '$.session_id') end in (select id from {chats}.sessions)"""
        db.execute(f"delete from gateway_routing where session_key in (select session_key {hubs})", own)   # the bot's own is from when the chat began
        db.execute(f"""insert or ignore into gateway_routing (scope, session_key, entry_json, updated_at)
            select scope, session_key, entry_json, updated_at {hubs}""", own)
        if bot != want["main"]:
            db.commit()
            db.execute("detach theirs")
        if owed := db.execute("select sql from hub.sqlite_master where type = 'table' and name = 'delivery_obligations'").fetchone():
            if not columns(db, "delivery_obligations"):
                db.execute(owed[0])
            names = ", ".join(c for c in columns(db, "delivery_obligations") if c in columns(db, "delivery_obligations", "hub"))
            db.execute(f"""insert or ignore into main.delivery_obligations ({names}) select {names} from hub.delivery_obligations
                where substr(session_key, 1, ?) = ? and state not in ('delivered', 'abandoned')""", own)
    db.commit()


def fix_chats(file: Path, bot: str, name: str, old_home: str, home: str, fix):
    if not file.exists():
        return
    before, after = route(bot), route(name)
    key = lambda k: after + k[len(before):] if isinstance(k, str) and k.startswith(before) else k

    def fix_entry(entry: dict):
        if "session_key" in entry:
            entry["session_key"] = key(entry["session_key"])
        if entry.get("transport_profile") == bot:
            entry["transport_profile"] = name
        fix_origin(entry.get("origin"))

    def fix_origin(origin):
        if bot != name and isinstance(origin, dict) and origin.get("profile") == bot:
            del origin["profile"]   # a main bot is never named there, and Hermes compares it word for word

    def fix_waiting(note: dict):
        """A message that was still waiting for its turn. Hermes only answers it if it says exactly where it came from."""
        fix(note)
        if isinstance(own := note.get("local_automation_v1"), dict):   # not from a person: a job that is done, in a chat of the Webapp
            own["route"] = key(own.get("route"))
        if isinstance(sent := note.get("native_text_v1"), dict):
            sent["route"] = key(sent.get("route"))
            fix_origin(sent.get("source"))
            if isinstance(way := sent.get("provenance"), dict):
                if bot != name and re.fullmatch(f"adapter:[^:]*:{re.escape(bot)}", str(way.get("connector"))):
                    way["connector"] = way["connector"].removesuffix(bot)
                way.pop("transport_profile", None)   # which is only there when a Hermes has several bots
                if want["more"]:
                    way["transport_profile"] = None if name == "default" else name

    db = sqlite3.connect(f"file:{file}", uri=True)
    if name == "default" != bot:
        db.execute("attach ? as hub", (f"file:{SRC}/hermes-data/state.db?mode=ro&immutable=1",))
        from_the_hub(db)
        db.execute("detach hub")
    sandboxed = set()
    with db:
        for k, value in db.execute("select key, value from state_meta where key like 'gateway.%'").fetchall():
            if k.startswith(("gateway.local_policy.v1:", "gateway.api.binding.v1.")):
                note = json.loads(value)   # its profile_id stays: the chat's ID was made from it
                if "route" in note:
                    note["route"] = key(note["route"])
                if isinstance(note.get("entry"), dict):
                    fix_entry(note["entry"])
                if isinstance(note.get("policy"), dict) and fix_policy(note["policy"], old_home, home, fix):
                    sandboxed.add(note.get("session_id"))
                new = json.dumps(note, ensure_ascii=False)
            else:
                new = fix(value)
            db.execute("update state_meta set value = ? where key = ?", (new, k))
        if bot != name:
            for table, column in (("sessions", "profile_name"), ("sessions", "transport_profile"), ("gateway_heartbeats", "profile"),
                                  ("delivery_obligations", "adapter_profile"), ("telegram_dm_topic_mode", "profile_name"),
                                  ("telegram_dm_topic_bindings", "profile_name")):
                if column in columns(db, table):
                    db.execute(f"update or ignore {table} set {column} = ? where {column} = ?", (name, bot))
            for table, column in (("delivery_obligations", "session_key"), ("telegram_dm_topic_bindings", "session_key"),
                                  ("conversation_generations", "session_key"), ("gateway_hygiene_state", "session_key"),
                                  ("async_delegations", "origin_session"), ("family_hold_async_delegations", "origin_session")):
                if column in columns(db, table):
                    db.execute(f"update or ignore {table} set {column} = ? || substr({column}, ?) where substr({column}, 1, ?) = ?",
                               (after, len(before) + 1, len(before), before))
        for table in ("async_delegations", "family_hold_async_delegations", "resumable_subagents"):   # its jobs in the background
            for column in {"event_json", "result_json", "task_json", "record_json"} & {*columns(db, table)}:
                for row, old in db.execute(f"select rowid, {column} from {table} where {column} is not null").fetchall():
                    db.execute(f"update {table} set {column} = ? where rowid = ?", (fix(old.replace(f'"{before}', f'"{after}')), row))
        for table in ("session_admissions", "family_hold_session_admissions"):
            if "payload_json" in columns(db, table):
                for row, sender, note in db.execute(f"select rowid, principal_id, payload_json from {table} where status <> 'terminal'").fetchall():
                    fix_waiting(note := json.loads(note))
                    if bot != name:
                        sender = sender.replace(f'messaging:["{bot}",', "messaging:[null,", 1)
                        if sender.startswith("automation:"):
                            sender = "automation:" + key(sender.removeprefix("automation:"))
                    db.execute(f"update or ignore {table} set principal_id = ?, payload_json = ? where rowid = ?",
                               (sender, json.dumps(note, ensure_ascii=False), row))
        for chat, k, origin, cwd, model in db.execute("select id, session_key, origin_json, cwd, model_config from sessions").fetchall():
            if origin:
                origin = json.loads(origin)
                fix_origin(origin)
                origin = json.dumps(origin, ensure_ascii=False)
            db.execute("update sessions set session_key = ?, origin_json = ?, cwd = ?, model_config = ?, tool_names = null where id = ?",
                       (key(k), origin, home + "/workspace" if cwd and chat in sandboxed else fix(cwd), fix(model), chat))
        for row, k, entry, scope in db.execute("select rowid, session_key, entry_json, scope from gateway_routing").fetchall():
            entry = json.loads(entry)
            fix_entry(entry)
            db.execute("update gateway_routing set session_key = ?, entry_json = ?, scope = ? where rowid = ?",
                       (key(k), json.dumps(entry, ensure_ascii=False), HOME + "/sessions" if bot != name else scope, row))
        for row, *old in db.execute("select id, content, api_content, tool_calls, display_metadata from messages").fetchall():
            if (new := [fix(value) for value in old]) != old:
                db.execute("update messages set content = ?, api_content = ?, tool_calls = ?, display_metadata = ? where id = ?", (*new, row))
    db.execute("pragma wal_checkpoint(truncate)")
    db.close()


def own_projects(bot: str, file: Path):
    """Since 1.1, Hermes keeps the projects of all bots in one file, the hub's. Before that, each bot had a file of its own.
    This makes such a file for a bot, with its projects only. Hermes takes them over from there by itself."""
    if not (shared := SRC / "hermes-data/projects.db").exists():
        return
    with tempfile.TemporaryDirectory() as folder:
        for end in ("", "-wal"):
            if Path(f"{shared}{end}").exists():
                shutil.copy2(f"{shared}{end}", f"{folder}/projects.db{end}")
        db = sqlite3.connect(f"{folder}/projects.db", isolation_level=None)
        moved = columns(db, "project_agents") and (bot == "default" or not file.exists() or db.execute(
            "select 1 from project_meta where key = ?", (f"migrated_profile:{bot}",)).fetchone())
        if moved:   # otherwise its own file still counts: it has not opened its projects since the update
            db.execute("begin")
            db.execute("create table if not exists discovered_repos (root text primary key, label text, last_seen integer not null)")
            active = db.execute("select project_id from project_active_by_profile where profile = ?", (bot,)).fetchone()
            db.execute("delete from projects where id not in (select project_id from project_agents where profile = ?)" + (
                " and id in (select project_id from project_agents)" if bot == "default" else ""), (bot,))   # one of nobody's is the hub's
            db.execute("delete from project_folders where project_id not in (select id from projects)")
            db.execute("delete from discovered_repos")
            db.execute("insert into discovered_repos (root, label, last_seen) select root, label, last_seen from profile_repos where profile = ?", (bot,))
            for table in ("project_agents", "project_active_by_profile", "profile_repos", "project_meta"):
                db.execute(f"delete from {table}")
            if active and active[0]:
                db.execute("insert into project_meta (key, value) values ('active_id', ?)", active)
            for step in ("commit", "vacuum", "pragma wal_checkpoint(truncate)"):   # so that the others' are gone from the file as well
                db.execute(step)
        db.close()
        if moved:
            for end in ("-wal", "-shm"):
                Path(f"{file}{end}").unlink(missing_ok=True)
            shutil.copy2(f"{folder}/projects.db", file)


def fix_tables(file: Path, fix):
    """Every text in a small database: projects and what Routines noted."""
    if not file.exists():
        return
    db = sqlite3.connect(file)
    with db:
        for (table,) in db.execute("select name from sqlite_master where type = 'table' and name not like 'sqlite_%'").fetchall():
            columns = [row[1] for row in db.execute(f'pragma table_info("{table}")')]
            for row, *old in db.execute(f'select rowid, * from "{table}"').fetchall():
                for column, value in zip(columns, old):
                    if isinstance(value, str) and (new := fix(value)) != value:
                        db.execute(f'update "{table}" set "{column}" = ? where rowid = ?', (new, row))
    db.execute("pragma wal_checkpoint(truncate)")
    db.close()


def only_the_hubs(home: Path):
    """Hermes keeps notes about every bot's chats with the hub, and the chats that other bots had with it."""
    if not (home / "state.db").exists():
        return
    db = sqlite3.connect(home / "state.db")
    has = {row[0] for row in db.execute("select name from sqlite_master where type = 'table'")}
    ours = ("default", *want["more"])
    foreign = " and ".join(f"session_key not glob '{route(bot)}*'" for bot in ours) + " or session_key glob 'agent:main:a2a:*'"
    with db:
        for (chat,) in db.execute("select id from sessions where source = 'a2a'").fetchall():
            for table, column in (("session_admissions", "target_session_id"), ("worker_executions", "session_id"),   # these first:
                                  ("messages", "session_id"), ("sessions", "id")):        # Hermes protects a chat that has some
                if table in has:
                    count = db.execute(f"delete from {table} where {column} = ?", (chat,)).rowcount
                    if table in ("messages", "sessions"):
                        told["removed"]["chats" if table == "sessions" else table] += count
        for table, which in (("gateway_routing", foreign), ("delivery_obligations", foreign),
                             ("gateway_heartbeats", f"profile not in ({', '.join(repr(bot) for bot in ours)})")):
            if table in has:
                db.execute(f"delete from {table} where {which}")
    db.execute("vacuum")   # so that it is gone from the file as well
    db.execute("pragma wal_checkpoint(truncate)")
    db.close()
    if (index := home / "sessions/sessions.json").exists():
        chats = json.loads(index.read_text())
        index.write_text(json.dumps({k: v for k, v in chats.items() if k[:1] == "_" or k.startswith(tuple(map(route, ours)))
                                     and not k.startswith("agent:main:a2a:")}, indent=2))


# --- the rest ---------------------------------------------------------------------


def sign_ins_of_the_hub(old: Path, home: Path):
    """A bot without a web sign-in of its own, for a model, used the hub's. In a copy that was on hold they are in family-hold
    (compose.hold.yaml), and stay there until go-live. told["sign_ins"]: those that it goes on using."""
    renews = lambda value: re.search(r'"refresh_?token"\s*:\s*"[^"]', json.dumps(value), re.I)

    def read(file: Path) -> dict:
        try:
            return json.loads(file.read_text())
        except (OSError, ValueError):   # a broken one is of no use to Hermes either
            return {}

    places = ("", "family-hold")
    own = {place: read(home / place / "auth.json") for place in places}
    mine = {part: {k: v for place in places for k, v in (own[place].get(part) or {}).items() if v} for part in ("providers", "credential_pool")}
    for place in places:
        hubs, took = read(old / place / "auth.json"), False
        for part, already in mine.items():
            theirs = hubs.get(part) or {}
            told["sign_ins"] |= {name for name, value in theirs.items() if renews(value) and already.get(name, value) == value}
            new = {k: v for k, v in theirs.items() if k not in already}
            own[place][part], took = {**(own[place].get(part) or {}), **new}, took or bool(new)
        if took and old != home:
            own[place].setdefault("version", hubs.get("version", 1))
            if not any(one.get("active_provider") for one in own.values()):   # the one that it uses if its settings name none
                own[place]["active_provider"] = hubs.get("active_provider")
            (home / place).mkdir(mode=0o700, exist_ok=True)
            (home / place / "auth.json").write_text(json.dumps(own[place], indent=2))
            (home / place / "auth.json").chmod(0o600)
    for name, provider in (("shared/nous_auth.json", "nous"), (".anthropic_oauth.json", "anthropic")):
        theirs, already = ([read(folder / place / name) for place in places] for folder in (old, home))
        for place, sign_in in zip(places, theirs):
            if sign_in and not any(already):
                (home / place / name).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copy2(old / place / name, home / place / name)
            if sign_in and (not any(already) or sign_in in already):
                told["sign_ins"].add(provider)


def signal_numbers():
    """Only the keys of this account's own numbers."""
    old, new = SRC / "signal-data/data", NEW_SIGNAL / "data"
    try:
        store = json.loads((old / "accounts.json").read_text())
    except (OSError, ValueError):
        return
    store["accounts"] = [a for a in store.get("accounts", []) if a.get("number") in want["numbers"]]
    told["numbers"] = [a["number"] for a in store["accounts"]]
    if store["accounts"]:
        new.mkdir(mode=0o700, parents=True)
        for account in store["accounts"]:
            for item in old.glob(account["path"] + "*"):
                if item.name in (account["path"], account["path"] + ".d"):
                    shutil.copytree(item, new / item.name) if item.is_dir() else shutil.copy2(item, new / item.name)
        (new / "accounts.json").write_text(json.dumps(store))
        (new / "accounts.json").chmod(0o600)


def move(bot: str, name: str):
    old_home, home = (HOME if who == "default" else f"{HOME}/profiles/{who}" for who in (bot, name))
    old, new = (root / Path(path).relative_to(HOME) for root, path in ((SRC / "hermes-data", old_home), (NEW, home)))
    fix = new_paths(old, old_home, home)
    copy_home(old, new)
    files_of_its_sandbox(bot, old, new)
    fix_settings(new, home, fix)
    leave_section(new)
    fix_texts(new, fix)
    if name == "default":
        ssh_keys(fix)
    fix_chats(new / "state.db", bot, name, old_home, home, fix)
    own_projects(bot, new / "projects.db")
    for file in ("projects.db", "cron/executions.db", "cron/notepad.db"):
        fix_tables(new / file, fix)
    if bot == "default":
        only_the_hubs(new)
    sign_ins_of_the_hub(new if bot == "default" else SRC / "hermes-data", new)


move(want["main"], "default")
for bot in want["more"]:
    move(bot, bot)
if want["main"] != "default":
    look = [SRC / "family-prefs" / want["prefs"], SRC / "hermes-data/ui-preferences.json"]
    if look := next((file for file in look if file.exists()), None):
        shutil.copy2(look, NEW / "ui-preferences.json")
    try:
        with sqlite3.connect(f"file:{SRC}/hermes-data/kanban.db?mode=ro&immutable=1", uri=True) as board:
            told["tasks"] = board.execute("select count(*) from tasks").fetchone()[0]
    except sqlite3.Error:
        pass
signal_numbers()
for root in (NEW, NEW_SIGNAL):
    for folder, folders, files in os.walk(root):
        for path in (folder, *(os.path.join(folder, n) for n in (*folders, *files))):
            os.lchown(path, *OWNER)
os.sync()
print(json.dumps({**told, "sign_ins": sorted(told["sign_ins"])}))
