# hermes-family

A family deployment of [Hermes Agent](https://github.com/NousResearch/hermes-agent): **one gateway**, one
profile ("bot") per person, each bot **sandboxed in its own container** with a **full headed browser**, and
every bot able to **message the others**. Everyone connects to one address and signs in with their own login.

It is built only from official, unmodified images, described by one file (`family.toml`), and rebuilt by
one script.

```
                 one address (FAMILY_PORT, default 8080)
                              │  each person: own username + password
┌─────────────────────────────▼──────────────────────────────────────────┐
│ door (Caddy)          routes each login to that person's dashboard     │
│ dashboards            one isolated Hermes dashboard per member         │
│ gateway (Hermes)      ONE gateway serving every profile; bots message  │
│                       each other inside it; admin Webapp on :9120      │
└─────────────────────────────┬──────────────────────────────────────────┘
                              │ filtered Docker socket (no network link)
                      sandbox-guard   allows "start a locked-down sandbox", refuses the rest
                              │
┌─────────────────────────────▼──────────────────────────────────────────┐
│ sandbox-host (private Docker daemon)                                   │
│   [hub sandbox] [husband sandbox] [wife sandbox]                       │
│   each: its own shell, files, Xfce desktop and Google Chrome           │
│   internet: yes · your LAN, the host, each other: no                   │
└────────────────────────────────────────────────────────────────────────┘
```

There are two ways to run it, from the same folder:

| | One shared Hermes: `./family` | [Separate accounts](#separate-accounts): `./accounts` |
|---|---|---|
| What runs | one Hermes with a hub and a bot for each person | a Hermes for each person, each in its own container |
| Who sees what | whoever has a family login can open every bot, its chats and the stored keys | nobody gets into another account, not even through a bot |
| Somebody else's bot | switch to it in the Webapp | write to it [over Signal](#writing-to-each-others-bots) |
| The bots | can message each other | know nothing of the other accounts |
| Making more bots | they land in one list for everybody | everybody makes their own |
| Address | one for the family | one for each account |

The rest of this page is about the shared one, except where it says otherwise.

## Quick start

You need Docker with the Compose plugin, and roughly 8 GB of RAM plus 15 GB of disk. That is all.

Everything is driven by one launcher: `./family` on Linux, macOS and WSL, and `.\family.ps1` in Windows
PowerShell (use it wherever this page says `./family`). It uses Python 3.11 or newer if your machine has
one; if not, it runs the same script in a small container, so you never need to install Python or set up
a virtual environment.

**1. Get the code and start the setup.**

```bash
git clone https://github.com/freckles4680/hermes-family.git
```

```bash
cd hermes-family
```

Already have a copy? Skip the clone and bring it up to date instead, from inside the folder:

```bash
git pull
```

Then start the setup:

```bash
./family init
```

It asks for each person's login name, a title and one line on what their bot should help with, and
lets you type a password or have one generated. The answers go into [`family.toml`](family.toml)
(people, sandbox limits) and `.env` (passwords). Run it again later to add people, or edit
`family.toml` by hand. `init --no-prompt` keeps `family.toml` as it is and only generates secrets.

**2. Start the stack and give the hub a model.**

```bash
docker compose up -d --build
```

```bash
docker compose exec gateway hermes setup
```

`hermes setup` asks for your model provider and API key. Do this before step 3: each member's profile
starts as a copy of the hub's settings and keys. (To give one person a different model or key later:
`docker compose exec gateway hermes -p wife model`.)

Using a custom (OpenAI-compatible) endpoint, or want the same model for everyone? Skip `hermes setup` and
fill in these lines in `.env` instead (`init` adds them, empty); step 3 applies them to the hub and every
member, and again whenever you change them:

```
MODEL_BASE_URL=https://my-endpoint.example/v1
MODEL_NAME=my-model
MODEL_API_KEY=your-key
```

If chats show a smaller context window than your server allows (Hermes guesses from a built-in table and
can guess low, for example 131,072 for any "qwen" model), set `MODEL_CONTEXT_LENGTH=auto` in `.env` and
run `apply`. For each profile, including bots made in the Webapp, it asks that profile's model server
for the model's real limit and pins it for that model only, whether the model was set in `.env` or
inside Hermes. A number instead of `auto` is used as given (with a warning if the server reports less).
After switching a profile to another model, run `./family context` (quick) or `apply` so the new model is
pinned too. When `auto` cannot get the number, the warning says what the server answered: a model list
without the window usually means a proxy sits in front of vLLM, and a list without your model's name means
the server calls it something else.

**3. Create the family.**

```bash
./family apply
```

**4. Hand out logins.**

```bash
./family logins
```

- **Family members** open the family Webapp at `http://<this machine>:9121` and sign in with their own
  name and password. It is the full point-and-click Hermes workspace, starting on that person's own bot.
  From its profile menu they can also switch to the hub or anyone else's bot, with chats and live screens.
  Anyone with a family login can see and drive every bot there, so only hand logins to people you trust
  with all of them.
  Each member's Webapp preferences (classic or new look, "show all profiles", theme, sidebar) are their
  own: Hermes keeps one set for every browser, so the door hands these to door-auth, which keeps one per
  member. A new member starts on the classic look, scoped to their own bot. Hermes 1.0's redesigned look
  (Settings, or "Let's get to work" on its welcome page) always lists every bot's chats, grouped by bot;
  its filter button narrows that list, per browser.
- **More bots** are made there too, by anybody: + in the list of bots. They have no sign-in of their own and belong to
  [whoever made them](#more-bots-without-a-sign-in).
- **The per-member dashboard door** (`:8080`) is closed by default and only shows a "use the Webapp"
  page. It is Hermes's older, more technical dashboard, scoped to one bot each. Everything members need
  is in the Webapp: chats, Scheduled jobs, Capabilities (skills, plugins, connectors, tools), Messaging,
  Inbox, Artifacts, and the settings behind the gear icon (models, API keys, profiles). To open the old
  door anyway, set `member_dashboards = true` in `family.toml` and run `apply`.
- **You (admin)** open `http://localhost:9120` for the Hermes Webapp: every bot, plus each bot's live screen,
  where you can watch its browser and take over for logins and CAPTCHAs.

Passwords live in `.env`. To change one, edit its `LOGIN_PASSWORD_<NAME>` line and run `apply`.

**Choosing the address.** By default the family door listens on every address of the machine and the admin
Webapp only on the machine itself. To put both on one specific IP of the machine, set this line in `.env`
(`init` and `apply` add it, empty, for you):

```
BIND_IP=192.168.1.50
```

Then run `./family apply`. Both are then reachable at that IP (`:8080` and `:9120`), and no longer at
`localhost` or the machine's other addresses. `FAMILY_BIND` and `ADMIN_BIND` override either one on its own.
The IP must belong to the machine, and the admin Webapp is password-protected but plain HTTP, so use a
home-network or VPN address, never a public one.

## Everyday commands

| Task | Command |
|---|---|
| Add a member | `./family init` (keep the members it lists, then type the new name), then `./family apply` |
| One more bot for somebody, without a sign-in | they make it in the Webapp (see [More bots](#more-bots-without-a-sign-in)) |
| Give such a bot a sign-in of its own | `./family init`, with the bot's name as the new one, then `./family apply`. Its chats stay. (A name with `_`, or one that starts with a digit, can't sign in) |
| Change a member or the sandbox limits | edit `family.toml`, then `./family apply` |
| See what is running | `./family status` |
| Check every moving part | `./family check` (see [The checklist](#the-checklist)) |
| Re-pin the model context window (after switching models) | `./family context` |
| Update Hermes | `./family update` |
| Update Hermes and every bot's sandbox | `./family update --sandboxes` |
| Back up everything | `./family backup` |
| Restore a backup | `./family restore backups/<file>` |
| Move to another machine | see [Moving to another machine](#moving-to-another-machine) |
| Chat with a bot from a terminal | `docker compose exec gateway hermes -p wife chat` |
| Change a setting of a bot | `docker compose exec gateway hermes -p wife config set agent.max_turns 100` (without `-p wife`: the hub's). What `family.toml` and `.env` say comes back at the next `apply`, so change that there |
| Connect a bot to Signal | `./family signal link wife` (or `import`, see [Signal](#signal)) |
| See which bots use Signal | `./family signal status` |
| See a bot's Signal groups and their IDs | `./family signal groups` |
| Connect a bot to Telegram, Discord, ... | `docker compose exec gateway hermes -p wife gateway setup` |
| Remove a member's login | delete their block, then `apply` (their bot stays, as one without a sign-in, in the section Family) |
| Delete a member's data too | `docker compose exec gateway hermes profile delete wife`, then `./family apply` (it removes the bot's sandbox, and what Hermes could not delete) |

`apply` is safe to re-run at any time: it creates what is missing and re-applies the settings below.

## More bots without a sign-in

Anybody can make one more bot in the Webapp: + in the list of bots, then New bot (in the new look, Agents > Create agent).
It has no sign-in of its own. It belongs to whoever is signed in:

- **It goes into that person's section** of the list, next to their own bot. As long as nobody has made one, the list has no
  sections. What you make in the admin Webapp goes into the section Family, together with the hub.
- **It has the full setup at once**: the family's settings and instructions, its own sandbox and Screen, and it knows whose it
  is. It starts as a copy of the hub, with its model and skills but without its chats and memory. Under Advanced you can
  choose another bot to copy, or none.
- **The next `./family apply` introduces it** to the other bots, so that they can write to each other. `./family status` lists
  these bots, and whose they are.
- **To give it to somebody else**, move it to their section (right-click, on a phone a long press, then Move to section), and
  run `./family apply`. Bots that were made before there were sections start in Family, because nobody noted who made them.
- What you change in the list stays: other sections, other names, or no sections at all.
- **To delete it**, right-click it in the list, then Delete. Its files and its sandbox go too, and the name is free again.
- A model that you choose for it stays. Otherwise it changes together with the family's (`MODEL_NAME` in `.env`). If yours is
  another model of the same server, a new `MODEL_BASE_URL` applies to it too.
- A bot made with `hermes profile create` belongs to the whole family at first: the command line doesn't know who you are.
- A section only says whose a bot is. Everybody who can sign in can open every bot, as before.

## What `apply` sets up

For the hub (Hermes's default profile) and for every member:

- **Sandbox.** `terminal.backend: docker` with the official `nousresearch/hermes-sandbox:desktop` image and
  the memory/CPU limits from `family.toml`. The bot's shell, file tools and code execution run in its own
  container.
- **Headed browser.** `browser.headed: true` and `bot_desktop.placement: terminal`: the bot's desktop
  screen and browser run *inside that same sandbox*, and Hermes refuses to fall back to the gateway.
  Browser logins persist per bot, across restarts and updates; `./family update --sandboxes` carries
  them over to the rebuilt sandbox.
- <a id="google-chrome"></a>**Google Chrome on the Screen.** Hermes's images only have "Chrome for Testing", which tells every
  website that it is automated. So every bot is told to use the real Google Chrome instead, and to run a script each time
  before it uses its browser. If Google Chrome isn't there yet, or is more than two weeks old, that gets it from Google: about
  150 MB to download, and 460 MB on the disk, for each bot. From then on the bot's browser tool and the Browser icon on its
  Screen both start Google Chrome. (Before, the icon still opens Chrome for Testing.)
  - The flags for automated tests that Hermes passes (`--test-type`, `--remote-debugging-port=0` and a row of
    `--disable-...`) stop at `scripts/chrome/google-chrome`. Of the unusual ones only `--no-sandbox` is left, which no
    website can see: inside a container Chrome doesn't start without it.
  - Hermes's browser tool also puts a 🐴 before the title of each page, and opens its pages in hidden tabs. Websites can see
    both, so `BH_TAB_MARKER` in the Compose files turns the first off, and every bot is told to bring its tab to the front.
    That way you also see on the Screen what it is doing.
  - In one tab, often the one you have open yourself, that tool replaces the page's own questions (`alert()`, `confirm()`,
    `prompt()`). Websites can see that too, the question doesn't show on the Screen, and the bot gets stuck at it. The small
    plugin `page-dialogs` in the Compose files takes that out. (If nobody answers for five minutes, Hermes presses Cancel.)
  - Websites see this machine's time zone instead of UTC. If that isn't yours, or on Windows, put
    `time_zone = "America/Chicago"` under `[defaults]` in `family.toml`, and `apply`.
  - What a website can still notice: that there is no graphics card (no WebGL) and no sound, and how a bot works: its mouse
    jumps from one click to the next, and its text is there all at once. CAPTCHAs are for a person, who takes over the Screen.
- <a id="paste"></a>**Pasting into the Screen.** Hermes's viewer drops what you paste, so `apply` adds a small plugin to the
  Webapp. After Take over, Ctrl+V (on a Mac ⌘V) pastes what you copied on your own computer. In a terminal on the Screen it
  is Ctrl+Shift+V, except on a Mac. The Paste button beside Hand back does the same, also on a phone. There you also get a
  Type button, because the Screen doesn't open a phone's keyboard.
  - If your browser doesn't let the button read the clipboard, a box opens to paste into.
  - It takes text, up to 256 KB at a time. Hermes blocks the other way, from the Screen to your computer. What you copy on
    the Screen itself with Ctrl+C, you paste there with Ctrl+V, also on a Mac.
  - Once you hand back, what you pasted is gone from the Screen's clipboard, so the bot can't read a password there.
  - To do without it in a browser, switch it off there: Ctrl+K in the Webapp, then type its name, `Paste into the Screen`.
    (Uninstall doesn't last: the next `apply` brings it back.)
- <a id="clicking"></a>**Clicking on the Screen outside the browser.** With Hermes's tool `computer_use` a bot can click and
  type in every program on its Screen.
  - Hermes asks the person before each click, text and key. The model doesn't decide this in place of you, as it does with
    [risky commands](#risky-commands). To be asked less, open the menu on the card: "Allow this session", or "Always
    allow". Over Signal that is `/approve session` or `/approve always`. Both count for one kind of input only: allowing
    clicks doesn't allow double clicks or typing. You take back an "Always" in the same place as for risky commands.
  - In a Routine there is nobody to ask, so Hermes refuses it there, except for what somebody chose "Always allow" for, and
    with `approvals_unattended = "approve"`.
  - The bot picks the spot from a screenshot, so its model has to read pictures. About a model on your own server Hermes
    can't know that, and then it only describes the Screen to it in words. So `apply` asks the model to read two numbers in
    pictures, and then sends the most that a long chat can hold (100 pictures, 24 MB). If that works, it tells Hermes so, and
    the bot also sees the pictures you send it. If not, it says why: some servers, and proxies in front of them, take fewer
    pictures or smaller requests, and a chat would stop there. `./family check` shows which bots only get a description.
  - `apply` doesn't ask again once that is set. If the model's server no longer takes pictures, go back to descriptions
    (a dot in the model's name needs a `\` before it):
    `docker compose exec gateway hermes -p wife config set 'model_overrides.custom.my-model.supports_vision' false`
    That is for one bot. Do it for every bot with this model; for the hub, leave out `-p wife`. With `true` instead, a bot
    gets its pictures even though `apply` found a limit.
  - Hermes needs two small things for this here, both in `compose.yaml`: a link that leads it from Docker's usual address to
    `sandbox-guard`, and the plugin `click-tool`, which keeps the tool in the bot's sandbox when approvals are off.
- <a id="risky-commands"></a>**Risky commands: first the model decides, then you.** Every bot gets Hermes's "smart" approvals.
  Before something risky runs, the bot's model judges it. What is harmless just runs. If it is dangerous, or the model isn't
  sure, Hermes asks the person in the chat: Run or Reject in the Webapp, `/approve` or `/deny` over Signal. Without an answer
  within five minutes it doesn't run.
  - This is about the browser tool, which [works outside the bot's sandbox](#the-browser-tool-is-not-confined). Commands
    and code stay inside the sandbox, so Hermes doesn't check them. About [clicking outside the browser](#clicking) it
    asks you directly.
  - Over Signal, every step in the browser is judged. In a Webapp chat that you have open, it runs without a question.
  - In a Routine there is nobody to ask, so Hermes refuses the browser tool, also after an "Always allow". To allow it, put
    `approvals_unattended = "approve"` under `[defaults]` in `family.toml`, and `apply`. Then nothing is judged in Routines
    any more. `"deny"` takes that back.
  - If you allow something for the whole chat, or for good with "Always allow", Hermes no longer judges that kind of step
    there. To take back an "Always", open the bot under Agents in the Webapp, then "Ask before acting" and "More settings",
    and empty the Command Allowlist.
  - `AGENTS.md`, `CLAUDE.md`, `SOUL.md` and `.cursorrules` tell a bot how to behave. When a bot wants to write one with its
    file tool, Hermes asks you every time, whatever is set here. In a Routine it refuses.
  - Not every model gives a verdict. Hermes wants one word without thinking, and vLLM can switch thinking off for that only
    since version 0.22. A model that thinks anyway has no room left for the answer, and then Hermes asks you every time.
    `./family check` tries it with each bot and says what helps: a newer model server, or another model of the same server,
    one that doesn't think: `approvals_model = "my-model-nothink"`, also under `[defaults]`. (`""` goes back to the bot's
    own model. Hermes ignores a name with a `/` if your main model's name has none.)
  - Other ways, under `[defaults]`: `approvals = "manual"` skips the model and asks you at once, `"off"` doesn't ask, and
    with `""` what somebody chose in the Webapp stays. Otherwise that lasts until the next `apply`.
- **Messaging between bots**, two ways:
  - *Bot Mode* (`message_agent`): Hermes's native bot-to-bot messaging with a roster of who does what.
    Available in each bot's permanent "Bot Chat".
  - *A2A* (`a2a_call` and friends): works from any chat surface listed under `messaging_platforms`. Every
    bot is reachable at one loopback listener inside the gateway, and each bot authenticates with its own
    token, so the receiver knows who is asking. Incoming messages are framed as untrusted.
- **What each bot knows about this setup.** Every profile's `SOUL.md` (the first part of its system
  prompt), including bots made in the Webapp, gets a "Your setup" section: who the bot is for, the other
  bots and how to reach them, that its tools run in its own sandbox (files in `/workspace` and `/root`,
  no home network, no way to host something Hermes can reach), how to hand over a file
  (`MEDIA:/workspace/<file>`), its Screen, Routines and the Library, that some tools are found with
  `tool_search`, what Hermes refuses in Routines, to load the `hermes-agent` skill for questions about Hermes, to use only the real
  [Google Chrome](#google-chrome) on its Screen, never Chrome for Testing, how to
  [click in other programs](#clicking) there, and to keep the family's data away from third parties unless it
  is absolutely necessary (no Gmail through an outside MCP service such as Composio; ask first if a third
  party is the only way). Hermes's own prompt only says "terminal backend: docker" and points bots at
  `/opt/data` paths their tools cannot see.
- **Family instructions.** The `instructions` text in `family.toml` follows in the same block. The block
  sits at the end of the file; the rest of `SOUL.md` is never changed, the block is updated in place, and
  the first change keeps a copy of the original as `SOUL.md.before-family-instructions`. After a
  change, open chats get the new text with their next message. (The optional per-member `soul` setting
  is different: it replaces that member's whole `SOUL.md` on every `apply`.)
- **File tools in the sandbox.** The official image limits Hermes's file tools to `/opt/data`, which only
  exists in the gateway, so `write_file` and `patch` refused every file in a bot's sandbox.
  `compose.yaml` adds the sandbox's own `/root`, `/workspace` and `/tmp` (`HERMES_WRITE_SAFE_ROOT`).
- **Logins.** A password per member for the family Webapp (and the per-member dashboard door, if opened).

## Signal

Hermes talks to Signal through [signal-cli](https://github.com/AsamK/signal-cli) running as a daemon.
The optional `signal` service runs one for the whole family, on the gateway's loopback
(`http://127.0.0.1:8085`). It publishes no port, the sandboxes are on another network, and it keeps its
accounts in its own volume. One daemon serves any number of accounts, one per bot.

- **Link an account to a bot:** `./family signal link wife`. It turns the service on (it adds
  `COMPOSE_PROFILES=signal` to `.env`), shows a QR code, and waits. On the phone that owns the number,
  open Signal > Settings > Linked devices > Link new device and scan it. The bot then answers on that
  number.
- **Move an account a bot set up in its own sandbox:** `./family signal import`. A bot that installed
  signal-cli in its sandbox can't be reached by the gateway (sandboxes are walled off from it on purpose),
  so Hermes never receives its messages. `import` stops that signal-cli, copies its store into the service
  (no re-linking; the phone notices nothing), checks that the service loads it, and only then renames the
  sandbox's copy to `signal-cli.moved-to-signal-service-<date>` so nothing in the sandbox can start a
  second copy. If the service can't load it, nothing is changed. The store's owner is the bot that gets
  the account; name another one with `./family signal import <profile>`. Afterwards, delete any script or
  scheduled job the bot made to start or check its own signal-cli.
- **Who the bot answers.** `link` and `import` set `SIGNAL_ALLOWED_USERS` to the account's own number when
  the bot has no list yet: on a phone you also use yourself, the bot answers only your Note to Self, never
  your contacts. To let others write to it, use a group (next point). If the number is the bot's own, you can
  add their numbers in the Webapp instead (Settings > Messaging, comma-separated); on your own number, the bot
  would then answer what they write to *you*. A linked device receives *everything* sent to that number, so a
  separate number just for the bot is cleaner.
- **Groups.** A bot ignores Signal groups until you allow them. `./family signal groups` (or
  `./family signal groups wife`) lists the groups each bot's account is in, with their IDs, and marks the
  ones it answers in and its home channel. For a new group, add the bot's number to it in the Signal app
  and send a message there first. To allow one, add its ID under "Allowed group IDs" in the bot's
  Settings > Messaging > Signal (`*` allows every group; "Require mention in groups?" makes it answer only
  when @mentioned); for its Routines to post there, set "Home channel" to `group:<ID>`. Then run
  `docker compose restart gateway`.
- **`apply`** points every bot that has a Signal account at the service, replacing an old address.
- **Restarts lose nothing.** The daemon only fetches messages while the gateway is listening
  (`--receive-mode on-connection`), so messages wait on Signal's servers while `apply` restarts it.
- **Pictures and files a bot sends** are read by signal-cli from the data volume, which it mounts
  read-only.
- **Any x86-64 CPU.** The image uses signal-cli's Java build. Its native build needs a CPU with AVX2
  (x86-64-v3) and fails on many home servers with "CPU ISA level is lower than required".
- **Keep signal-cli current.** Signal stops accepting old versions after a few months. The version is
  pinned, with its checksum, in `images/signal/Dockerfile`; `git pull` and `./family update` bring newer
  pins. To move ahead on your own, set `SIGNAL_CLI_VERSION` and `SIGNAL_CLI_SHA256` in `.env`.
- To let bots use the A2A tools from Signal chats too, add `"signal"` to `messaging_platforms` in
  `family.toml`.

## Separate accounts

`./accounts` gives everybody a Hermes of their own: the plain official image in its own container, with its own agents,
chats, memory, files, keys, browser, password and address. Accounts share nothing and can't reach each other. A bot for
the whole household can be one more account, `hub`. It uses the same `family.toml` and `.env` as `./family`. (In Windows
PowerShell it is `.\accounts.ps1`.)

Have a shared family already? [Give everybody's bot an account](#from-the-shared-family-to-accounts). From nothing
([get the code](#quick-start) first):

**1. Say who gets an account.**

```bash
./accounts init
```

**2. Choose the model and the address** in `.env`. `MODEL_BASE_URL`, `MODEL_NAME` and `MODEL_API_KEY` count for every
account; a name behind one makes it count for that account only, such as `MODEL_NAME_WIFE=a-bigger-model`. Left empty,
everybody chooses a model in their own Webapp. `BIND_IP` is the address of this machine that the accounts listen on;
left empty, only the machine itself can open them.

**3. Start them.** The first time downloads Hermes (1.7 GB, which take 7 GB on the disk). An account uses about 0.5 GB
of memory, and 1 GB or more while its browser is open.

```bash
./accounts apply
```

**4. Hand out the logins.**

```bash
./accounts logins
```

On these plain `http://` addresses, other devices don't get to see a bot's live Screen, and one browser stays signed in to
one account at a time, because browsers don't tell ports apart. [An https address for each
account](#an-https-address-for-each-account) solves both.

| Task | Command |
|---|---|
| Add an account | `./accounts init`, then `./accounts apply NAME` |
| After a change in `family.toml` or `.env` | `./accounts apply` |
| See what runs, and where | `./accounts status` |
| Check every moving part | `./accounts check`, or `./accounts check NAME` |
| Move to the newest Hermes | `./accounts backup`, then `./accounts update` (or one account first: `./accounts update NAME`) |
| Back up | `./accounts backup`, or `./accounts backup NAME` |
| Restore a backup, or one account from it | `./accounts restore FILE [NAME]` |
| Let an account reach one address at home | `./accounts allow NAME 192.168.1.20:8123` (`--remove` takes it away; `lan` instead of an address opens the home network, except for this machine) |
| See who can write to whose bot | `./accounts signal status` |
| Look at an account's log | `./accounts compose NAME logs gateway` |
| Delete an account with everything in it | `./accounts delete NAME` |

Good to know:

- **As many bots as they like.** Everybody makes their own in their Webapp. The bots of one account work in the same
  container: they can read each other's files and keys, but nothing of another account.
- **Where a bot works.** Its terminal, files, code, browser and [live Screen](#what-apply-sets-up) are in the account's
  container, next to Hermes itself. It is not root there and has no `apt`; it installs software under `/opt/data`
  (Python packages in a venv, `npm install -g --prefix /opt/data/.local`), where it stays through updates. Its browser is
  the real [Google Chrome](#google-chrome), one for all bots of the account. The first bot to use it downloads it, or your
  first click on the Browser icon of its Screen, which then takes a while to open. So does the first use after each update.
- <a id="risky-commands-in-an-account"></a>**Risky commands** are judged by the bot's model first, and then by its owner,
  [as in the shared family](#risky-commands). Here that is about commands and code too, because a bot works right next to
  Hermes. Risky means, for example, deleting a folder, `curl ... | bash` or `python3 -c`. Everyday commands just run.
  - In a Webapp chat that you have open, `execute_code` and the browser tool run without being judged. Risky commands are
    judged there, too.
  - Routines can't use risky commands, `execute_code` or the browser tool. They also can't push to `main` or `master`, merge
    a pull request or publish a release on GitHub. `approvals_unattended = "approve"` allows all of that. Accounts used to
    allow it. So after this update, look whether one of your Routines needs it.
  - If somebody else asked for it over Signal, it waits five minutes for the bot's owner: their Webapp marks the chat with an
    orange dot.
  - The setting is locked: a bot can't change it, and in the Webapp it just stays as it is. Only `family.toml` counts. (With
    `approvals = ""` it isn't locked.) For one chat, the owner can switch it off with `/yolo`.
- **The firewall.** An account reaches the internet, the model server and what you `allow`. It doesn't reach your home
  network, your Tailscale machines, this machine or the other accounts.
- **Passwords** are changed in `.env` (`LOGIN_PASSWORD_NAME`), then `apply`. They can't be changed in the Webapp, so
  nobody locks themselves out.
- **Hermes stopped in the Webapp?** That takes the Webapp away too. Hermes starts again by itself after five minutes.
- **After a reboot or a power cut** the accounts come back by themselves. If Docker itself crashed, they stay off:
  `./accounts apply` starts them.
- `ACCOUNT_MEMORY` in `.env` is the most memory one account may use (6 GB by default).

### Writing to each other's bots

Everybody can only sign in to their own Webapp. To write to somebody else's bot, use Signal, on any phone and also from
people without an account, such as grandparents. First everybody's own number:

```bash
./accounts signal people
```

Then give each bot a number. There are two ways:

- **A number of its own** is the better one: everybody saves it as a contact and simply writes to the bot. Any number
  works that can get one SMS or call, such as a prepaid SIM. If a phone uses Signal with that number already, use
  `./accounts signal link NAME` instead.

  ```bash
  ./accounts signal register NAME +15550100123
  ```

- **Its owner's own number**, linked with a QR code like a computer. The owner then writes to the bot in Note to Self,
  and everybody else in a Signal group that is made for the bot: it answers everything that is written there, and never
  a private message to the owner. But everything that the bot runs can then read all of the owner's messages and write in
  the owner's name, also when a web page or a mail has tricked it: signal-cli, the program in between, asks nobody for a
  password. The owner can take that right back on the phone: Settings > Linked devices, remove "Hermes".

  ```bash
  ./accounts signal link NAME
  ```

  It offers to make the group. `./accounts signal group NAME` does that later, or invites once more who is missing.
  Everybody has to accept the invitation on their phone.

`./accounts signal status` shows who can write to which bot. At first that is everybody with a number; to change it, add
`messages_from = ["wife"]` to a member in `family.toml` (or `[]` for nobody) and run `apply`.

- **What others get out of a bot.** It is told to keep its owner's things private, and to do nothing of the owner's for
  somebody else without asking the owner. That is an instruction, not a wall: whoever can write to a bot can ask it for
  anything it knows or can do. For everyone's questions, a `hub` account that holds nobody's private things is safer.
- **The owner can read along**: these chats are in their Webapp.
- Others can use `/new` (if it asks back, the answer is `/approve`), `/stop`, `/retry`, `/status` and `/help` in
  their chat, and no other command, such as `/model`. In a group, the bot keeps a chat of its own with each of them.
- Somebody who isn't on the list gets no answer. On a bot with its own number, the owner gets a note about each of them
  once. Add the person with `./accounts signal people`, not the way the note says.
- Signal can't find somebody by their number? On their phone: Settings > Privacy > Phone Number > Who can find me by my
  number > Everybody. Then `./accounts apply`.
- People and groups that were added by hand in the Webapp stay as long as the bot keeps its number. `signal status`
  lists these people too.
- Without a phone number for the bot, Telegram works too: `./accounts compose NAME exec -u hermes gateway hermes gateway
  setup`. Chats with Telegram bots aren't end-to-end encrypted.

### An https address for each account

A bot's [live Screen](#what-apply-sets-up) needs `https://`, and so do the microphone and notifications on phones. (To see
the Screen, click Screen below the bot's name in the Webapp. In Hermes's classic look, right-click the bot in the Bots list,
or press and hold on a phone, then Open Screen.) With Tailscale, every account gets a name of its own; `./accounts check`
prints the steps with the right addresses:

1. In the [Tailscale console](https://login.tailscale.com/admin/services): Advertise > Define a Service, name
   `hermes-NAME`, port 443. (The machine needs a [tag](https://tailscale.com/kb/1068/tags) to offer services.)
2. On this machine: `sudo tailscale serve --service=svc:hermes-NAME --https=443 http://ADDRESS:PORT`
3. In the console, open `hermes-NAME` and approve this machine.

Two accounts on one name with different ports don't work: a browser would mix up their sign-ins. An address that the
shared family had leads nowhere after the change. `go-live` prints how to take it away; or give it to one of the accounts,
with its old name in step 2.

### From the shared family to accounts

On the same machine:

```bash
./family backup --final
```

```bash
./accounts restore backups/hermes-family-DATE-TIME.tar
```

```bash
./accounts go-live
```

To another machine, take [the one line](#moving-to-another-machine) and choose `2) as separate accounts`.

Is `BIND_IP` in `.env` empty? Then the shared family is open on every address of the machine, but an account on none that
other devices reach. Write the machine's address there, or make [https addresses](#an-https-address-for-each-account).

Everybody's bot becomes the main bot of their account, with its chats, memory, skills, files, Routines, Signal number,
and its browser's logins and downloads. [Bots without a sign-in](#more-bots-without-a-sign-in) go to the account of the
person they belong to. It asks whether the hub becomes an account too, and whose the bots are of which the backup doesn't
know it. As with every move it all starts on hold, so you can look first; until you go live, `./family go-live` brings the
shared family back as it was. (On another machine, a trial copy of the shared family may be in the folder already. It is
switched off when the accounts come in.)

- API keys were the same for everybody and stay so: each account has a copy. Give an account its own in its Webapp.
- One **web sign-in** for a model (made in a browser, not an API key) can't stay shared: it renews itself, and the first
  renewal can end it for the others. `go-live` says who has to sign in again.
- The files of a bot's sandbox are in its folder now, `/workspace` in `workspace` and `/root` in `home`. Its notes,
  scripts, Routines and projects are changed to the new places, and it is told about the move.
- Routines [can't do everything](#risky-commands-in-an-account) that they could in the shared family, unless you allow it:
  risky commands and `execute_code` are refused there now, and so are pushes to `main`.
- Not taken along: group chats between bots, and software that a bot installed outside `/root` and `/workspace`. Python
  environments (venvs) come along but don't work in a new place, so the bot has to make them again. Tasks on the shared
  task board go to the hub's account.

Moving accounts to another machine works like [moving the family](#moving-to-another-machine), with `./accounts` instead
of `./family`. The one line knows an accounts backup when it sees one.

One account can also move alone: `./accounts backup NAME --final` switches off only that one, and the others go on without
it. They can follow later, into the same folder on the new machine.

## Updating

The stack runs the official images as published, so updating is pulling newer ones. Get the latest
version of this repository first, then update:

```bash
git pull
```

```bash
./family backup
```

```bash
./family update
```

`backup` is optional but worth it before a major version: Hermes migrates its settings on first start.
`git pull` never touches your `.env` or backups. It stops if you edited `family.toml` (`init` does too) and
the file has changed here as well. Then put your edits aside, pull, and put them back on top:

```bash
git stash
```

```bash
git pull
```

```bash
git stash pop
```

To pin a version instead of following `latest`, set `HERMES_TAG` in `.env` (for example a released version
number) and run `update`. Hermes migrates its own config on start and backs it up first. `update` also
rebuilds the two small helper images on fresh base images, then re-applies `family.toml`.

A bot's sandbox container keeps the image it was created from, so after `update` some bots may still run
an older sandbox image; `update` names them. To move every bot (bots made in the Webapp included) onto the
new sandbox image in the same run:

```bash
./family update --sandboxes
```

After the update, for each sandbox that runs an older image, it:

1. stops it, and saves its browser profile (the sites the bot is signed in to) and its downloads. Hermes
   keeps both in the sandbox's own `/home/pn`, not in the kept `/root`, so a plain rebuild would lose them;
2. removes it, and the old image once no sandbox uses it;
3. has Hermes build the bot's new sandbox right away, puts the browser profile and the downloads back before
   the browser first starts, and restarts the gateway so Screens and browsers use the new sandboxes.

Kept: everything under `/workspace` and `/root`, the browser's logins, and its downloads (everything in
`/home/pn` except hidden files). Lost with each old sandbox: software installed anywhere else (each bot downloads
[Google Chrome](#google-chrome) again before it uses its browser), and anything the bot left running there (a
server, a download). Sandboxes already on the new image are left alone.

What is saved waits on the sandbox daemon's own volume, which neither the gateway nor any bot can see, and is
deleted once it is back. If it could not be put back, it stays there and the next `update --sandboxes` tries
again. It is never copied over a file, or over a browser the bot has used in the new sandbox since; `update`
then says so and how to delete the older copy.

After a [restore](#backups) the stack runs the Hermes version the backup is from. `update` moves on from it.

## Moving to another machine

On the new machine (Linux, with Docker, its Compose plugin and git):

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/freckles4680/hermes-family/main/move.sh)
```

It asks which backup and which directory, and whether everybody should get [an account of their
own](#separate-accounts) from now on. Then it gets the code, brings everything back and ends with
[the checklist](#the-checklist). The backup can be a file on this machine, or one it fetches from the old
machine over SSH. The copy starts **on hold**: Signal, every other messaging app, Routines and chat timers
stay off, because the old machine may still be running them, and messages that still waited for a bot are not
answered yet. Chatting in the Webapp works.

A move goes in two rounds, so you can look at the result before anyone notices:

1. **On the old machine**, get this version. Don't run `apply` or `update` there; the backup needs neither.

   ```bash
   git stash && git pull && git stash pop
   ```

2. **Try it.** Run the one line on the new machine, choose the old machine over SSH, then `t`: a new backup.
   Hermes on the old machine is off for about a minute and then carries on. Look around in the copy;
   what you write there is replaced in the next step.
3. **Move.** Run the same line again, with the same directory, and choose `f`: the final backup. From then
   on the old machine stays off, also after a reboot.
4. **Go live** on the new machine, in the directory you chose. This first makes sure that nothing answers on
   the old one any more, then turns Signal and Routines on. A Routine or reminder that was due during the move
   runs now, late, and a message that still waited for a bot is answered.

   ```bash
   ./family go-live
   ```

5. **Move the https address**, if you have one. The checklist prints the commands for your address.

**Going back**: `./family backup --final` on the new machine, which also keeps it off from then on, then
`./family go-live` in the old folder. To take along what was said on the new machine, restore that file on the
old one before you go live there. Routines the new machine has run are not run again. If you had moved the https
address, the checklist prints the two commands that bring it back.

Keep the old copy for a week or two, then delete it, because it still holds the family's keys and chats:
`docker compose down -v` in its folder, then the whole folder with its `backups/`.

**The old machine is gone?** Run the one line with its last backup, then `./family go-live`.

Good to know:

- All data goes in `data/` inside the directory you choose, not in Docker's own storage. That needs a normal
  Linux disk (ext4, xfs, btrfs, zfs), not a network share or a USB drive formatted for Windows.
  `--docker-storage` keeps it in Docker's storage instead.
- It starts the Hermes version the backup is from, so a move is never also an upgrade.
  `./family update` moves on from it.
- Settings that belong to a machine are fitted to the new one: the address in `BIND_IP` (the old one doesn't
  exist here) and any port something else already uses. It says what it changes.
- A **web sign-in** for a model or an MCP server (one made in a browser, not an API key) renews itself, and when
  two machines renew the same one, it can end for both. So the copy sets these aside until you go live; the
  checklist names them. If you go live without a final backup, the service may ask you to sign in again.
- The new machine can be a [virtual machine](#in-a-virtual-machine-of-its-own).
- Without questions, for a script: `move.sh --from FILE --to DIRECTORY --yes`, where FILE can be
  `user@machine:/path/to/file`. For separate accounts add `--separate`, and `--hub leave` to leave the hub behind.
  `--give BOT=NAME` gives a bot without a sign-in to somebody else than the person it belongs to (`BOT=-` leaves it behind).
- On Windows, clone this repository and run `.\family.ps1 restore FILE` in it.

### In a virtual machine of its own

A VM has its own kernel, a second wall around everything Hermes does. `vm.py` makes an Ubuntu VM for Hermes with
[QEMU/KVM](https://www.qemu.org/) and [libvirt](https://libvirt.org/), the standard open source VM software of Linux,
and puts a firewall around it. The VM reaches the internet and the addresses you allow, such as the model server. It
doesn't reach the rest of your home network, your other Tailscale machines, or the machine it runs on. The firewall is
outside the VM, so it also holds for what runs outside the bots' sandboxes, such as
[the browser tool](#the-browser-tool-is-not-confined), and nothing in the VM can change it.

On the machine that will hold the VM (Debian or Ubuntu on an Intel or AMD processor, with 16 GB of memory or more):

```bash
curl -fsSLO https://raw.githubusercontent.com/freckles4680/hermes-family/main/vm.py
```

```bash
sudo python3 vm.py create
```

It asks for the model server, the address of the machine Hermes runs on now (it can be this same one) and a folder for
the VM's disk. Keep that folder on the system disk or a normal drive, not on CasaOS's merged storage, which comes up
too late. The VM starts and stops with the machine, and doesn't start without its firewall. Then [move
Hermes](#moving-to-another-machine) into it, in the same steps as above but typed on the machine itself:

| | |
|---|---|
| `sudo hermes-vm move` | the one line, in the VM: first `t` for a trial, later `f` for the final backup. With a FILE behind it: from a backup on this machine |
| `sudo hermes-vm check` | does it all work: the VM, what it reaches and what it doesn't, the https address. It prints the next step |
| `sudo hermes-vm family go-live` | any `./family` command in the VM. With [separate accounts](#separate-accounts): `sudo hermes-vm accounts go-live`, and so on |
| `sudo hermes-vm backup` | make a backup in the VM and bring it out, to the folder you are in or the one you name |
| `sudo hermes-vm allow 192.168.1.20:8123 "Home Assistant"` | let the VM reach one more address; `block` takes it away again |
| `sudo hermes-vm login` | a terminal in the VM. Hermes is in `~/hermes-family` there, and everything else in this README works as before, such as [updating](#updating) |
| `sudo hermes-vm delete` | delete the VM with everything in it |

- **Tailscale goes on the machine, not in the VM**, in version 1.92 or newer. There the firewall sees where traffic
  really goes; from inside the VM it would all be one encrypted stream. `sudo hermes-vm check` prints the
  `tailscale serve` command for the family's https address, or for each account's, or says where to find it.
- With separate accounts there are two firewalls: `./accounts allow` opens an address for one account, and
  `sudo hermes-vm allow` for the VM. An address at home needs both.
- Hermes in the VM can only be opened from the machine itself (and through Tailscale there). That goes for the admin
  Webapp too: `sudo tailscale serve --bg --https=8444 http://10.77.0.2:9120` puts it on
  `https://<the machine's Tailscale name>:8444`.
- What anyone on the internet can open, the VM can too. That includes your router's public address: some routers show
  their settings page there to devices at home, so give the router a good password.
- Keep a backup outside the VM. If the VM is ever lost or broken into: `sudo hermes-vm delete`, download `vm.py` again,
  `sudo python3 vm.py create`, `sudo hermes-vm move FILE` and `sudo hermes-vm family go-live` (separate accounts:
  `sudo hermes-vm accounts go-live`).
- Going back: `sudo hermes-vm backup --final` switches Hermes in the VM off and brings the file out. Then
  `./family restore FILE` and `./family go-live` in the old folder. (Separate accounts: `./accounts restore FILE` and
  `./accounts go-live`.)
- To update `hermes-vm` and its firewall, download `vm.py` again and run `sudo python3 vm.py create`. It keeps an
  existing VM and what runs in it.
- The VM installs Ubuntu's security updates by itself; the machine under it needs its own.

### Backups

`./family backup` writes one file to `backups/`: chats, memories, skills, keys and Routines, each bot's
`/workspace` and `/root`, its browser's logins and downloads, Signal accounts, each member's look and theme, and
your `.env` and `family.toml`. Hermes is off for about a minute; the sandboxes are only paused, so what runs in
them goes on afterwards. Not in it: software a bot installed outside `/root` and `/workspace`.

The file is **not encrypted** and holds every key and password: keep it private, and only restore files you
made yourself.

`./family restore FILE` on a machine that already runs this family replaces everything Hermes holds with the
backup, after saving what is there now to `backups/`. Your `.env` and `family.toml` stay as they are
(`--settings` brings those back too). It also goes back to the Hermes version of the backup, so it undoes an
update that went wrong.

Backups from before this version (`hermes-data-….tar.gz`, and `signal-data-….tar.gz` with the Signal accounts)
still work. On another machine they need the `.env` and `family.toml` that belong to them, in the same folder as
the backup. They don't say which machine they are from, so what you restore from one always starts on hold:
`./family go-live` turns it on. One that was made with a Hermes before 1.0 is updated to the newest version on
the way.

Without a backup, `init` + `hermes setup` + `apply` gives you the same family with empty memories.
`docker compose down -v` deletes everything, including all bots' memory and chats. On a machine that was set up
from a backup it is all in the `data/` folder, so delete what is in there too, except `data/accounts`: that has the
[separate accounts](#separate-accounts), if there are any.

### The checklist

`./family check` goes through every moving part, at any time, in a minute or two:

```
[ok]    Machine: 8 CPUs, 32 GB memory, 210 GB of disk free, Docker 29.1.3
[ok]    All 6 services running, Hermes 1.0.0, the same version as the backup
[ok]    Bots, chats and Routines matched the backup of 22 Dec 17:13; now 3 bots, 148 chats, ...
[ok]    Model server answers from this machine (100.64.0.9:8080)
[ok]    Each bot replies, opens its files, starts its Screen and click tool and has its browser logins (hub, husband and wife)
[ok]    Risky commands are judged by the bot's model first, and it gives a verdict (hub, husband and wife)
[ok]    Each member can sign in and lands on their own bot (husband and wife)
[ok]    Bots can message each other
[held]  Signal and Routines: off until `./family go-live` (4 Routines paused)
[ok]    The Webapp answers at http://100.64.0.7:9121
[you]   https://hermes.example.ts.net has to be moved to this machine
```

`[fail]` says what is wrong and what to do, `[held]` is off on purpose until you go live, `[you]` is a step only
you can take, and `[skip]` could not be tried because of a problem above it. Each bot really answers one question
(in a chat that is deleted again) and really starts its Screen, unless someone is using it. Nothing is sent to
anyone.


## Security model

The goal: a bot that is tricked by a web page or a message should be stuck in its own sandbox, and even a
fully compromised gateway should have a hard time reaching the machine underneath. One known gap: the
[browser tool](#the-browser-tool-is-not-confined).

This is about the shared Hermes. [Separate accounts](#with-separate-accounts) have a simpler wall, around each account.

**What is in place**

- **No host access is configured.** No service mounts the host's Docker socket or any host directory but its
  own data: all state lives in named Docker volumes, or, after a restore on a new machine, in this folder's
  `data/`. Otherwise only backups are written to the host, when you ask.
  (The one exception is outside the stack: when your machine has no Python 3.11+, the `family` launcher
  runs its script in a short-lived container that mounts this folder and your Docker socket, which is the
  same access you have when you type `docker` yourself.)
- **Each bot's terminal, file and code tools run in its own container** with all Linux capabilities dropped except five harmless
  ones, `no-new-privileges`, and PID and memory limits. These are Hermes's defaults; the guard refuses a
  container that asks for more privilege.
- **The sandbox cannot be switched off from inside Hermes.** A read-only Hermes "managed scope" file
  (`hermes-managed` in `compose.yaml`, mounted at `/etc/hermes/config.yaml`) locks `terminal.backend:
  docker` and `bot_desktop.placement: terminal` for every profile. A bot's settings page, a new profile
  made in the Webapp, or `hermes config set` cannot move a bot's terminal, files, code or Screen
  into the gateway, where it could read every profile's data. Changing it means editing `compose.yaml`.
- **Sandboxes cannot reach your network.** A firewall in `sandbox-host` drops sandbox traffic to private
  address ranges (your LAN, router, NAS, the Docker host, cloud metadata) and sandboxes cannot talk to each
  other. They can reach the internet. Set `SANDBOX_ALLOW_LAN=1` in `.env` to lift this.
- **Sandboxes cannot reach the gateway**: the two sides share no network.
- **The gateway never holds a real Docker socket.** `sandbox-guard` is an allowlist proxy: it forwards the
  calls Hermes needs and refuses privileged containers, extra capabilities, devices, host namespaces,
  mounts outside the data volume (including through symlinks), networks, volumes, builds and plugins.
- **A restart of one part does not take the others down.** The network address and published ports belong
  to a tiny `net` service that does nothing else; the gateway and the door both live in its network, and
  the per-member dashboards are supervised inside the gateway. If the gateway crashes or is restarted, the
  doors keep working once it is back.
- **The real daemon has no network listener**, only a Unix socket that just the guard can open.
- **The optional `signal` service** runs with no capabilities, a read-only filesystem and no published
  port. Its HTTP API has no password, so it listens only on the gateway's loopback, where only the
  gateway, the door and door-auth live; the door forwards nothing to it. It mounts the data volume
  read-only (to send the files bots attach), so it could read, but not change, what is stored there.

**What you should know**

- <a id="the-browser-tool-is-not-confined"></a>**The browser tool is not confined.** The browser itself runs in
  the bot's sandbox, but Hermes drives it with Python code that the bot writes and that runs in the *gateway*
  (`browser_exec`). There it can read every profile's keys and chats, use the Signal service and reach your home
  network, so a bot that a web page tricks can get out of its sandbox this way. Updating Hermes doesn't close this:
  1.1.1 runs such code from an open Webapp chat without asking, too. ([By default](#risky-commands) the bot's model
  judges it over Signal, and Hermes refuses it in Routines.) MCP servers and plugins run in the gateway as well.
- **`sandbox-host` runs with `privileged: true`**, which Docker-in-Docker requires. A privileged container
  is not a security boundary: code running *as root inside `sandbox-host` itself* can take over the
  machine. Nothing in this design runs there except the Docker daemon, and reaching it takes a container
  escape from a locked-down sandbox or a bypass of the guard. That is defence in depth, not a guarantee.
  **If the machine holds data you cannot afford to lose, do one of these:**
  1. Run this stack in a dedicated virtual machine (or a spare machine) that holds nothing important. This
     is the strongest and simplest option.
  2. On a Linux host, install [Sysbox](https://github.com/nestybox/sysbox), add `compose.sysbox.yaml` to the
     `COMPOSE_FILE` line in `.env` (no such line yet: `COMPOSE_FILE=compose.yaml:compose.sysbox.yaml`) and run
     `./family apply`. That removes `privileged` entirely.
     *This variant is provided but has not been tested.*
  - Docker Desktop on Windows or macOS already runs containers inside a VM, but that VM is set up to share
    files with your user account, so do not count it as protection for this purpose.
- **The guard's symlink check is not airtight.** It inspects a mount path and Docker mounts it a moment
  later; a compromised gateway could try to swap the path in between.
- **Family members are trusted with each other.** Each person's login opens only their own bot, and the
  door refuses requests that name another profile. But Hermes itself states that a per-profile dashboard
  is a convenience, not a tenant boundary: a determined member who is already signed in could craft
  requests that reach a sibling's data. Bots' own tools *are* separated (different containers), except for the browser tool. For hard
  separation between people, Hermes's answer is one instance per person: [separate accounts](#separate-accounts).
- **The family Webapp (port 9121) has no separation between people.** Any member login there reaches
  every bot, including watching and taking over its browser, and its settings, including revealing the
  stored API keys. Inside the Webapp everyone appears as the
  same user; Hermes does not record which member did what. To switch it off, remove the `9121` line under
  `ports:` in `compose.yaml`.
- **The doors have their own sign-in page.** A member signs in once per device and stays signed in for 30
  days (`login_days` in `family.toml`); the same sign-in covers both doors. Changing a member's password
  signs them out everywhere. Sessions are a signed cookie, so "sign out" (`/_family/logout`) forgets it on
  that device only. Eight wrong passwords for a name pause that name for five minutes.
  door-auth also keeps each member's Webapp preferences (look, theme, sidebar; nothing secret) in its own
  `family-prefs` volume, answering only for the member whose sign-in cookie it checks.
- **The doors themselves speak plain HTTP.** Fine on a home network you trust; do not expose ports 8080 or
  9121 to the internet. For access from elsewhere, or for an `https://` address (which bot screens
  require), put a VPN such as Tailscale in front rather than port forwarding.
- **API keys are shared by default**, because member profiles start as a copy of the hub's.
- Keep `.env` and `backups/` private. Both are git-ignored.

### With separate accounts

- **The wall is around the account**, not around each bot. Hermes and its bots work in one container with an ordinary
  user, no way to become root (`no-new-privileges`, and six capabilities that only Hermes's own start uses) and limits
  on memory and processes. The container is not privileged, and has no Docker socket and no data but the account's own.
  So the browser tool, MCP servers and plugins, which run inside Hermes, stay in the account too.
- **The firewall** is in the network that all containers of the account live in, and nothing in the account can change
  it: Hermes has no right to, and it doesn't run while the rules are off. Only the Webapp's port is open from outside.
  Even with `lan` an account doesn't reach this machine, Tailscale or other networks than the one at home.
- **The sign-in** can't be changed or switched off in Hermes's settings, by a person or a bot. After ten tries in a
  minute from one address it refuses more. A bot that runs hostile code could still get into the Webapp of its own
  account, because it is the same user in the same container.
- **Signal:** everything that runs in an account can use the account's Signal number. (In the shared family, sandboxes
  can't; only the browser tool, MCP servers and plugins can.) So better give a bot a number of its own than a person's.
  Hostile code could even copy the number's keys and use them elsewhere. So after a break-in, remove "Hermes" on the phone
  under Linked devices, or register the bot's own number again (`./accounts signal register`).
- **Approvals are a safety net, not a wall.** They catch mistakes and simple tricks. But the model that judges can be wrong,
  a bot can choose another model for that, and what is in a script file that a bot writes and then runs, nobody judges. So if
  a web page or a message tricks a bot, that can reach everything in this one account: chats, files, keys, and the sites its
  browser is signed in to. Make backups.
- All accounts share this machine's kernel. A second wall is [a virtual machine](#in-a-virtual-machine-of-its-own)
  around all of them.
- `.env` holds every account's password, so whoever runs this machine can get into all of them.

## What was tested

Tested end to end on Linux (Docker 29, Hermes image built 2026-12-02), using a stand-in model that issues
scripted tool calls:

- Building from empty volumes with `init` and `apply`; all five services healthy.
- A terminal call from each of three profiles landing in three separate sandbox containers, each seeing
  only its own files.
- A browser call starting Xvnc, Xfce and a non-headless browser inside the profile's sandbox.
- `message_agent` and `a2a_call` delivering between profiles, with the sender identified.
- The door: no login and wrong password refused, each login reaching only its own profile, a request for
  another profile refused, WebSocket upgrade working.
- The guard refusing 14 escape-style requests while Hermes's own calls passed; the firewall blocking
  private ranges from inside a sandbox.
- Hermes 1.0.0 (image of 2026-12-08): `apply`, the sandbox lock, the family Webapp landing each member
  on their own bot even when "show all profiles" was on for the machine, one member's preferences not
  reaching another, the setup section reaching a Webapp chat's system prompt, `write_file` into
  `/workspace` and `/root`, and a `MEDIA:/workspace/...` file appearing as a download card.
- The `signal` service: signal-cli 0.14.11 (Java build) running read-only with no capabilities,
  reachable from the gateway and not from the sandbox side; Hermes's Signal adapter connecting to it
  after `apply` replaced an old sandbox address; `signal import` stopping the signal-cli in the owning
  sandbox only, leaving everything as it was when the copied store did not load or the service did not
  start.
- `update --sandboxes` against a simulated newer sandbox image (Docker Hub was out of reach, so its two
  pull steps were skipped): without the flag `update` named the three bots on the old image; with it
  their sandboxes (one bot made in the Webapp) were removed, the old image deleted, and each came back
  on the new image with its `/workspace` file. A persistent cookie set in a bot's browser (through the
  browser's DevTools protocol; the test machine has no internet, so no real site login) was still there
  in the rebuilt sandbox. A leftover saved profile was put back on a later run (hub included) and was
  not copied over a browser used since.
- Google Chrome on the Screen, in the shared family and in a separate account: a bot's first use, with the image's
  browser still open and signed in to a test site; starting it with the Browser icon, before and while a bot uses it; a
  download that fails, is cut off, is damaged or takes too long, and a full disk; a new version after two weeks, also while
  the old one is in use; a sandbox replaced by `update --sandboxes`; and a chat that was open before. The sign-ins stayed.
  A test page saw the same as with a Google Chrome started by hand (name, version, headers, `navigator.webdriver` off, and
  every name in the page's `window`), except for the voices and the time zone. That was also so in a tab that a person had
  opened, and in later chats. When the page asked something, a person at the Screen could answer it, and so could the bot.
  The download from Google itself was tested in a single sandbox (version 159.0.8154.112). The test family and the account
  had no internet, so there a stand-in for Google's server offered the same files.
- Pasting into the Screen, in the shared family and in a separate account: with Chromium, also as a Mac and as a phone, and
  with real key presses in Firefox 162 and in WebKitGTK 2.52, which has Safari's engine. Into a web page, the address bar and
  a terminal; umlauts, emoji and line breaks; with something copied on the Screen in between; more than 256 KB; a browser
  that doesn't hand over the clipboard; while only watching; after Reconnect; and an empty clipboard after handing back.
- Risky commands, with Hermes 1.1.1 in the shared family and in a separate account, a stand-in for the model and one for
  Signal's servers: each kind of verdict; Run, Reject and "Always allow" in the Webapp; `/approve`, `/deny`, `/yolo` and no
  answer over Signal; an `/approve` from somebody else (refused); Routines with `approvals_unattended` on "deny" and on
  "approve"; the modes "manual" and "off"; a bot that wants to write `AGENTS.md`; and models without a verdict: one that still
  thinks, one that is too slow, and a server that refuses to switch thinking off (with the error text of vLLM up to 0.17). In the
  account also a bot that tries to change the setting, with `hermes config set` (refused) or with `HERMES_YOLO_MODE` in its
  own `.env` (no effect). How well a real model judges was not tested.
- Clicking on the Screen outside the browser, with Hermes 1.1.1 in the shared family and the same two stand-ins: a click that
  opens the terminal, text and Enter in it, and the file which that made; Run, Reject, "Allow this session" and "Always allow"
  in the Webapp, also as a phone; `/approve` over Signal; Routines: refused, allowed by an "Always", and with
  `approvals_unattended` on "approve"; approvals off; a restart of the gateway or the guard; and `check` with the link gone.
  What `apply` asks the model: one that reads the two numbers (the stand-in did, with text recognition), one that can't, a
  server that refuses pictures, takes too few of them or limits the size of a request, a server that was saved in Hermes
  under a name, and a bot made in the Webapp. How well a real model finds the right spot was not tested.
- One more bot: a new name in `./family init`, and the name of a bot that was made in the Webapp and had chats already. After
  `./family apply` both had the settings, the "Your setup" section, a sign-in and a place in the other bots' lists, and the
  second one still had its chats.
- Bots without a sign-in, with Hermes 1.1.1: made in the classic and in the new look, as a computer and as a phone, blank, as
  a copy and with "Duplicate", by members, the admin and on the command line; a made-up name in the request (ignored); moved
  to somebody else; a section renamed and one removed; a bot that gets a sign-in and one that loses it; a new family model; a
  bot that worked with files, deleted in the Webapp and made again with the same name; a deletion that Hermes left unfinished;
  the plugin broken (Hermes runs, the bot is made, and `check` says so); a backup split into separate accounts.
- `signal groups` against a stand-in for signal-cli's JSON-RPC (its field names checked in signal-cli
  0.14.11's code): an allowed group, the home channel, a group the account left, `*`, an allowed ID that
  is no longer one of the account's groups, and a bot whose number the service does not hold.

- Moving, with a test family, from one machine to an empty second one (Ubuntu 24.04 with its own Docker, in a
  container) over SSH: a trial copy on hold; `go-live` refusing while the old machine still answered; the final
  backup over the trial; `go-live`, with the Routines missed meanwhile run once; a reboot; and going back with what
  was said on the new machine. Chats, files, a browser's logins and downloads and a web sign-in came along.
- Backups that are damaged, cut off, from a newer version or not what they say: refused, with nothing changed.
  Ctrl+C in a backup and in a restore, a second backup during the first, and a helper container removed halfway:
  Hermes was running again afterwards with its data. A simulation cut backup and restore at every single step.
- Backups from before this version; a folder with a space in its name; `--docker-storage`; the launcher without Python.
- The hold on Hermes 1.0.0 and 1.0.8: messages that waited, unfinished background jobs and web sign-ins stay
  untouched on the copy and are used once after `go-live`.
- All of this inside a small virtual machine (a Firecracker microVM with its own 6.18 kernel).
- `vm.py`, with an **emulated processor** (the test machine offers no KVM) and a pretend home network and tailnet:
  - On Ubuntu 24.04 with AppArmor, `ufw` and the `nftables` service on: `create` from nothing, a reboot of the machine,
    the VM refusing to start without its rules, the rules surviving a restart of the `nftables` service, `delete`.
  - As root in the VM and in the gateway container, with everything running and beside a Docker on the machine: the
    model server's port, the old machine and the internet opened; another port on the model server, another tailnet
    machine, the router, two other computers, the machine itself on all its addresses, a port Docker published there,
    faked sender addresses, faked DNS answers and IPv6 did not.
  - The whole test family in the VM: restored from a backup, `go-live` (refused while the old machine answers), a chat
    that reaches the model server, a bot's screen and browser logins, `backup` and `backup --final`, and everything
    coming back by itself after the machine was cut off in the middle of a restore.
- `./family update` from Hermes 1.0.0 to 1.1.1 with the real images, then a chat, `check`, a backup, a restore over it
  and `go-live` on 1.1.1. There, `update --sandboxes` onto a newer real sandbox image: the browsers' cookies, the
  downloads and the files were still there.
- Separate accounts on Hermes 1.0.0 and 1.1.1, with a stand-in model:
  - From nothing, and from backups of the shared family: in the same folder, on an empty second machine, with the one
    line over SSH, and over a trial copy that the version before this one had made. Every bot's chats, files, Routines
    and browser logins compared with the backup, an old chat going on in a real browser, and the way back to the shared
    family.
  - From inside an account: the internet, the model server and an allowed address reached; the other accounts, this
    machine on all its addresses, the home network and Tailscale's range not, and with `lan` only the home network.
  - `backup`, `restore` over live accounts, `update` (1.0.0 to 1.1.1), `go-live`, `delete`, for all accounts and for one;
    one account moving alone, and the others following into the same folder. A restore that was stopped with Ctrl+C, whose
    helper container died, or that a power cut ended halfway: either everything as before, or the account stays off until
    the same command has finished the job.
  - Coming back by themselves after a reboot, a power cut, a restart of Docker, a crash of the firewall's container, and
    Hermes being stopped in the Webapp.
  - People writing to each other's bots, against a stand-in for Signal's servers and everybody's phones: bots with their
    own number and with a group on the owner's number, files in both directions, a stranger and somebody taken off the
    list without an answer, the owner's commands refused to others, and a person with a new number. The real signal-cli
    only as far as it gets without Signal's servers.
  - A bot's live Screen in the Webapp over `https://` (from a stand-in for Tailscale), with taking over and handing back,
    in a desktop browser and an emulated phone.
  - The whole way with `hermes-vm`, with a container in the place of the VM: trial, final backup, `go-live`, Signal,
    `check`, `allow` and `backup`.
  - `accounts` and `accounts.ps1` without Python; `accounts.ps1` in PowerShell on Linux.

Not tested: a real model provider; a move between two real machines; `vm.py` with real KVM, on Debian or on CasaOS;
separate accounts inside the VM that `vm.py` makes; Tailscale against its real servers (the https steps were checked with
stand-in answers); real phones; Safari itself; a connected messaging account, so linking, registering, moving or going live
with a real Signal account (Signal's servers were out of reach) or Telegram; `family.ps1` and `accounts.ps1` on a real
Windows; Docker Desktop on Windows or macOS; the Sysbox variant; sandbox internet access (the test environment had none).

## Files

| Path | What it is |
|---|---|
| `family.toml` | Your family, written by `init`; edit by hand for finer control |
| `compose.yaml` | The six services, plus the optional `signal` |
| `images/signal/` | signal-cli (Java build on Java 25, pinned and checksummed) for the `signal` service |
| `images/door-auth/` | The doors' sign-in page, session check and per-member Webapp preferences (`auth.py`, no dependencies) |
| `family`, `family.ps1` | The launchers: find Python 3.11+ or fall back to a container |
| `accounts`, `accounts.ps1` | The same launchers, for separate accounts |
| `move.sh` | The one line for a new machine: picks a backup and a directory, then runs `./family restore` |
| `vm.py` | Makes a virtual machine for Hermes with a firewall around it; installs itself as `hermes-vm` |
| `scripts/family.py` | Every `./family` command |
| `scripts/new_bots.py` | Whose a bot is that somebody makes in the Webapp, and its setup before its first chat; runs in the gateway |
| `scripts/accounts.py` | Every `./accounts` command; `apply_bot.py` and `convert.py` are its parts that run inside an account |
| `scripts/checks/` | The parts of `check` that run inside the gateway |
| `scripts/chrome/` | Gets Google Chrome for a bot's Screen, and starts it without the flags for automated tests |
| `scripts/webapp/` | The Webapp's plugin for pasting into the Screen |
| `compose.account.yaml` | One separate account: its network with the firewall, Hermes, and optionally `signal` |
| `compose.account.data-dir.yaml` | Keeps the data of all accounts in one folder (`ACCOUNTS_DIR`) |
| `images/account-net/` | The firewall around one account |
| `compose.data-dir.yaml` | Keeps all data in one folder (`DATA_DIR`); `restore` turns it on for a new machine |
| `compose.hold.yaml` | Keeps a copy that isn't live quiet; `restore` turns it on, `go-live` takes it out |
| `images/tools/` | The container the launchers fall back to (Python plus the Docker CLI) |
| `images/sandbox-host/` | Official `docker:dind` plus the egress firewall |
| `images/sandbox-guard/` | The Docker API allowlist proxy (`guard.py`, about 300 lines, no dependencies) |
| `compose.sysbox.yaml` | Optional: run `sandbox-host` unprivileged under Sysbox |
| `.env` | Generated secrets and optional overrides (see `.env.example`) |
