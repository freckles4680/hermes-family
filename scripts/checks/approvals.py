# Runs in the gateway as `hermes`, once per bot, HERMES_HOME = that bot's home (scripts/family.py, check_approvals).
# Prints one JSON line: the bot's approval mode, and with "smart" what its model says to a harmless command, which
# nothing runs.
import json, logging, os, time

real_stdout = os.dup(1)   # only our line goes to stdout, whatever Hermes prints
os.dup2(2, 1)
HARMLESS = "python3 -c \"print('hello')\"", "script execution via -e/-c flag"   # Hermes's own example in its question
out = {}


class Heard(logging.Handler):   # Hermes only logs why there was no verdict
    def emit(self, record):
        out["why"] = " ".join(record.getMessage().split())[:200]


def main():
    from hermes_cli.env_loader import load_hermes_dotenv
    load_hermes_dotenv(hermes_home=os.environ["HERMES_HOME"])
    from approval.context import _get_approval_mode
    out["mode"] = _get_approval_mode()
    if out["mode"] != "smart":
        return
    from agent import auxiliary_client
    from approval.smart import _smart_approve
    ask = auxiliary_client.call_llm

    def noted(**question):
        reply = ask(**question)
        out["answer"] = (reply.choices[0].message.content or "").strip()[:60]
        return reply
    auxiliary_client.call_llm = noted
    logging.getLogger("approval").addHandler(Heard(logging.WARNING))
    began = time.monotonic()
    out["verdict"] = _smart_approve(*HARMLESS)
    out["seconds"] = round(time.monotonic() - began, 1)


try:
    main()
except Exception as exc:
    out["error"] = " ".join((str(exc) or type(exc).__name__).split())[:200]
os.write(real_stdout, (json.dumps(out) + "\n").encode())
os._exit(0)   # a thread of Hermes must not keep this waiting
