# Working on hermes-family

## Show the result of every change

After finishing a change, demonstrate the final result to the user, not just describe it:

- For anything with a visible surface (the sign-in page, the family doors, the Hermes dashboard or
  Webapp, a bot's screen), take screenshots with a real browser and send them. Use the pre-installed
  Playwright/Chromium, cover a phone-sized and a desktop-sized view when the page is used on both, and
  capture the states that matter (for example: before sign-in, a refused attempt, after sign-in).
- For changes with nothing to look at (config values, restart behaviour, script logic), show the command
  output that proves the result instead.
- Say plainly where the evidence came from (the local test stack with test members and a stand-in model,
  not the user's own machine) and what was not exercised.

## Project conventions

- The user's deployment is a CasaOS Linux box reached over Tailscale; they run `./family apply` there
  after `git pull`. Their `family.toml` has local edits, so pulls need `git stash` / `git stash pop`.
- Work is committed to `claude/launcher` and fast-forwarded to `main`. Never force-push.
- Settings the user asks for belong in `family.toml` under `[defaults]` (applied by
  `scripts/family.py`) or in `.env`, so that `apply` re-creates them on a rebuild.
