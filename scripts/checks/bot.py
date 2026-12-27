# Runs in the gateway as `hermes`, once per bot, HERMES_HOME = that bot's home (scripts/family.py, check_bots).
# Prints one JSON line: whether its sandbox runs, shows the bot's files, and brings up its Screen and click tool. A
# Screen that somebody uses is left alone; one that this started is stopped again.
import contextlib, json, os, select, signal, subprocess, time

real_stdout = os.dup(1)   # only our line goes to stdout, whatever Hermes prints
os.dup2(2, 1)

ROOT_AND_WORKSPACE = ("/root", "/workspace")
LIST_FILES = r'''for d in "$@"; do cd "$d" || exit 1; stat -c %i . | tr '\n' '\0'; find . -mindepth 1 -maxdepth 1 -printf '%f\0'; printf '\0'; done'''


class TooLong(BaseException):   # not an Exception: Hermes catches those in many places
    pass


def short(exc):
    return " ".join((str(exc) or type(exc).__name__).split())[:200]


def docker(*args, timeout=30):
    from terminal_backends.docker import find_docker
    r = subprocess.run([find_docker() or "docker", *args], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if r.returncode:
        raise RuntimeError(r.stderr.decode("utf-8", "replace") or f"docker {args[0]} failed")
    return r.stdout.decode("utf-8", "replace")


def own_containers():
    '''{id: state} of this bot's own sandbox container(s): the one its chats use.'''
    from bots.desktop.runtime import _profile_name
    from terminal_backends.docker import _sanitize_label_value
    from tools.terminal_tool import _resolve_container_task_id
    rows = docker("ps", "-a", "--no-trunc", "--filter", "label=hermes-agent=1",
                  "--filter", f"label=hermes-profile={_sanitize_label_value(_profile_name())}",
                  "--filter", f"label=hermes-task-id={_sanitize_label_value(_resolve_container_task_id(None))}",
                  "--format", "{{.ID}} {{.State}}")
    return dict(row.split() for row in rows.splitlines() if row.strip())


def sandbox():
    '''The bot's own sandbox, running; the same container its chats use.'''
    from bots.desktop import placement
    from tools.terminal_tool import terminal_tool
    before = own_containers()
    if "paused" in before.values():   # Hermes can't start a paused one and would build a second beside it
        raise RuntimeError("its sandbox is paused")
    # Hermes deletes a sandbox that has been stopped for 10 minutes (and the browser logins in it) before it
    # looks for one to reuse. Started first, it is reused instead.
    woken = [cid for cid, state in before.items() if state in ("exited", "created")]
    for cid in woken:
        docker("start", cid)
    r = json.loads(terminal_tool(command="true"))
    if r.get("exit_code") != 0:
        raise RuntimeError(r.get("error") or r)
    env = placement.terminal_environment(create=False)
    if env is None or not getattr(env, "_container_id", None):
        raise RuntimeError("its terminal does not run in a sandbox container")
    for cid in woken:
        if not cid.startswith(env._container_id):
            docker("stop", "-t", "2", cid)
    running = [cid for cid, state in own_containers().items() if state == "running"]
    if len(running) != 1 or not running[0].startswith(env._container_id):
        raise RuntimeError(f"{len(running)} sandboxes are running for this bot instead of 1")
    return env


def files(env):
    '''/root and /workspace in the sandbox are the folders on the data volume, with the same names in them.'''
    from hermes_constants import get_hermes_home
    from terminal_backends import streams
    mounts = {m["Destination"]: m["Source"] for m in
              json.loads(docker("inspect", "-f", "{{json .Mounts}}", env._container_id))}
    home = os.path.realpath(get_hermes_home())
    for inside in ROOT_AND_WORKSPACE:
        if not os.path.realpath(mounts.get(inside, "/")).startswith(home + "/sandboxes/"):
            return f"{inside} is not kept on the data volume"
    for attempt in range(3):   # a bot at work may add or remove a file between the two looks
        time.sleep(attempt)
        r = streams.run_in(env, ["bash", "-c", LIST_FILES, "ls", *ROOT_AND_WORKSPACE], timeout=30)
        if r.returncode:
            return "can't list its files: " + short(r.stderr.decode("utf-8", "replace"))
        problem = ""
        for inside, listing in zip(ROOT_AND_WORKSPACE, r.stdout.split(b"\0\0")):
            inode, *names = listing.split(b"\0")
            outside = os.fsencode(mounts[inside])
            if int(inode) != os.stat(outside).st_ino:
                problem = f"{inside} shows another folder than the one on the data volume"
            elif (n := len(set(names) ^ set(os.listdir(outside)))):
                problem = f"{inside} and its folder on the data volume differ in {n} name{'s' * (n != 1)}"
        if not problem:
            return "ok"
    return problem


def screen_problem(env, live):
    '''Empty when the X server and window manager answer and the stream the Webapp shows opens.'''
    from bots.desktop import runtime, sandbox_host
    from terminal_backends import streams
    if not live.get("DISPLAY"):
        return "no display came up"
    x = {k: live[k] for k in ("DISPLAY", "XAUTHORITY") if k in live}
    ask = "xdpyinfo >/dev/null || exit 1; for _ in $(seq 120); do xprop -root _NET_SUPPORTING_WM_CHECK | grep -q 'window id' && exit 0; sleep .25; done; exit 2"
    r = streams.run_in(env, ["bash", "-c", ask], child_env=x, user=sandbox_host._user_for(env), timeout=60)
    if r.returncode:
        return "its display does not answer" if r.returncode == 1 else "its desktop did not come up"
    relay = runtime.open_rfb_stream()   # read-only: a viewer that never sends anything
    try:
        got = b""
        while len(got) < 4 and select.select([relay.stdout], [], [], 15)[0]:
            chunk = os.read(relay.stdout.fileno(), 64)
            if not chunk:
                break
            got += chunk
        return "" if got.startswith(b"RFB ") else "its picture stream does not open"
    finally:
        relay.kill()
        relay.wait()


def click_tool():
    '''Whether Hermes's click tool (computer_use) starts in the sandbox. This clicks nothing.'''
    tool = None
    try:
        from plugins.computer_use import get_active_provider
        tool = get_active_provider().create_backend(permission_mode="standard")
        tool.start()
        return "ok"
    except Exception as exc:
        return short(exc)
    finally:
        with contextlib.suppress(Exception):
            tool.stop()


def screen(env, out):
    from bots.desktop import lease, runtime, sandbox_host
    me, state = runtime._profile_name(), runtime.state_dir()
    ours, launched, in_use = {}, False, False

    def stamp(name):
        try:
            return (state / name).stat().st_mtime_ns
        except OSError:
            return None

    def stop(unless_used=None):
        with runtime._flocked(state / "start.lock"):   # a Start pressed now waits, then gets a fresh Screen
            out["screen_left_on"] = not runtime.stop(still_due=unless_used)

    def still_ours():   # someone opening it, watching it, taking over or a bot using it moves one of these
        return not in_use and ours == {"started": stamp("sandbox.json"), "used": stamp("activity"),
                                       "lease": lease.get().epoch}

    def look(published):
        problem = screen_problem(env, published)
        if not problem:
            out["click"] = click_tool()
        return problem or "ok"

    ours["lease"] = lease.get().epoch
    live = sandbox_host.published_env(env, me)   # asks the sandbox itself, not a note on the data volume
    out["screen_was_running"] = bool(live)
    if live:
        return look(live)

    # runtime.start() is what the Webapp's Start button calls. Both hooks only write down when we started and
    # stamped the Screen, so that one opened by somebody else in the same moment is never taken for ours. The
    # click tool stamps it too.
    start, touch = sandbox_host.start, runtime.touch_activity

    def noted_start(*args, **kwargs):   # called under the Screen's start lock
        nonlocal launched
        out["screen_was_running"] = bool(sandbox_host.published_env(env, me))
        launched = not out["screen_was_running"]
        published = start(*args, **kwargs)
        ours["started"] = stamp("sandbox.json")
        return published

    def noted_touch():
        nonlocal in_use
        in_use = in_use or "used" in ours and ours["used"] != stamp("activity")
        touch()
        ours["used"] = stamp("activity")

    sandbox_host.start, runtime.touch_activity = noted_start, noted_touch
    try:
        try:
            runtime.start()
        except BaseException:
            if launched:   # half started
                stop()
                out["screen_left_on"] = False
            raise
        try:
            return look(sandbox_host.published_env(env, me))
        finally:
            if launched:
                stop(still_ours)
    finally:
        sandbox_host.start, runtime.touch_activity = start, touch


def main():
    out = {"sandbox": "not checked", "files": "not checked", "screen": "not checked", "click": "not checked",
           "screen_was_running": None, "screen_left_on": None, "browser_profile": None}

    def too_long(*_):
        raise TooLong("took too long")
    signal.signal(signal.SIGALRM, too_long)
    step = "sandbox"
    try:
        signal.alarm(170)
        env = sandbox()
        out["sandbox"] = "ok"
        from bots.desktop import sandbox_host
        from terminal_backends import streams
        step = "files"
        out["files"] = files(env)
        step = "browser_profile"
        r = streams.run_in(env, ["test", "-d", sandbox_host.browser_profile_dir(env)], timeout=15)
        out["browser_profile"] = r.returncode == 0
        step = "screen"
        out["screen"] = screen(env, out)
    except (Exception, TooLong) as exc:
        out[step] = short(exc) if step != "browser_profile" else None
    signal.alarm(0)
    os.write(real_stdout, (json.dumps(out) + "\n").encode())


main()
