# Runs in an account's container as `hermes`, once per bot, HERMES_HOME = that bot's home (scripts/accounts.py, check_bots).
# stdin: {"locked": {setting: value}}, what nobody can change in the Webapp. Prints one JSON line: whether the bot's
# commands run in its folder, whether its Screen comes up, and whether those settings count. A Screen that somebody uses
# is left alone; one that this started is stopped again.
import json, os, signal, socket, subprocess, sys

real_stdout = os.dup(1)   # only our line goes to stdout, whatever Hermes prints
os.dup2(2, 1)
want = json.load(sys.stdin)


class TooLong(BaseException):   # not an Exception: Hermes catches those in many places
    pass


def short(exc):
    return " ".join((str(exc) or type(exc).__name__).split())[:200]


def terminal():
    from hermes_constants import get_hermes_home
    from tools.terminal_tool import terminal_tool
    folder = os.path.realpath(get_hermes_home() / "workspace")
    r = json.loads(terminal_tool(command="f=.check-$$; echo ok > $f && cat $f && rm $f && pwd -P"))
    said = str(r.get("output") or "").split()
    if r.get("exit_code") != 0 or said[:1] != ["ok"]:
        return short(Exception(r.get("error") or r.get("output") or "a command gave no answer"))
    return "ok" if said[-1] == folder else f"its commands run in {said[-1]}, not in {folder}"


def screen_problem():
    from bots.desktop import runtime
    live = runtime.published_env()
    if not live.get("DISPLAY"):
        return "no display came up"
    ask = "xdpyinfo >/dev/null || exit 1; for _ in $(seq 120); do xprop -root _NET_SUPPORTING_WM_CHECK | grep -q 'window id' && exit 0; sleep .25; done; exit 2"
    r = subprocess.run(["bash", "-c", ask], env={**os.environ, **live}, capture_output=True, timeout=60)
    if r.returncode:
        return "its display does not answer" if r.returncode == 1 else "its desktop did not come up"
    with socket.socket(socket.AF_UNIX) as picture:   # what the Webapp shows; a viewer that never sends anything
        picture.settimeout(15)
        picture.connect(str(runtime.rfb_socket_path()))
        return "" if picture.recv(12).startswith(b"RFB ") else "its picture stream does not open"


def screen():
    from bots.desktop import lease, runtime
    used = lambda: ((runtime.state_dir() / "activity").stat().st_mtime_ns, lease.get().epoch)
    runtime.start()   # what the Webapp's Start button calls; does nothing when it is on
    before = used()
    with open(f"/proc/{runtime._launcher_pid()}/stat") as f:
        ours = f.read().rsplit(")", 1)[1].split()[1] == str(os.getpid())   # its parent
    try:
        return screen_problem() or "ok"
    finally:
        if ours:   # and nobody opened or used it meanwhile
            runtime.stop(still_due=lambda: used() == before)


def locks():
    from hermes_cli.config import load_config
    config, wrong = load_config(), []
    for name, value in want["locked"].items():
        now = config
        for key in name.split("."):
            now = now.get(key) if isinstance(now, dict) else None
        if now != value:
            wrong.append(name)
    return "ok" if not wrong else "these settings are not as they should be: " + ", ".join(wrong)


def browser_profile():
    from bots.desktop import runtime
    return (runtime.state_dir() / "browser-profile").is_dir()


out = {"terminal": "not checked", "screen": "not checked", "locks": "not checked", "browser_profile": None}


def too_long(*_):
    raise TooLong("took too long")


signal.signal(signal.SIGALRM, too_long)
signal.alarm(150)
for name, check in (("locks", locks), ("terminal", terminal), ("browser_profile", browser_profile), ("screen", screen)):
    try:
        out[name] = check()
    except (Exception, TooLong) as exc:
        out[name] = short(exc) if name != "browser_profile" else None
        if isinstance(exc, TooLong):
            break
signal.alarm(0)
os.write(real_stdout, (json.dumps(out) + "\n").encode())
os._exit(0)   # a thread of Hermes must not keep this waiting
