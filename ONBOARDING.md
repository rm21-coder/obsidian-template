# ONBOARDING.md — installing this, with Claude's help

This file is for someone installing this template for the first time, and for
the Claude Code session helping them. `CLAUDE.md` is the other agent-facing
file in this repo; it is for *changing* the template. This one is for getting
it running and keeping it running.

## How to use Claude here

**Claude's job is to explain, check, and diagnose. The human runs the
installer.** That split is deliberate. The install is a single command — there
is nothing to automate — and the steps that actually block people are ones no
agent can do for them: getting a gateway key issued, getting a calendar
connector approved by the tenant, being on the VPN. Handing the keyboard over
buys nothing and makes it harder to see what happened.

So: read this file, answer questions from it, help interpret errors, and run
read-only checks freely. Before running anything that installs software,
registers a scheduled job, or writes a credential, show the person the command
and let them run it.

Two things to refuse outright, no matter who asks:

- Never put an API key in a profile, a note, a commit, or a chat message. The
  installer stores it in the platform keystore. If someone pastes a key into
  the conversation, tell them to rotate it.
- Never disable, unload, or re-baseline the security controls to make an alert
  go away. A drift alert means a watched file changed; the answer is to find
  out why. `docs/Security-Harness.md` explains the two controls.

If this file does not cover something, say so rather than guessing. The
failure modes here are specific and a plausible-sounding wrong answer costs
more than "I don't know — check `docs/`."

## What you are installing

An Obsidian vault plus the automation that runs on top of it. **The repo is
the vault**: you clone it to `~/Obsidian` and its folders become your vault.

Once running, and without you doing anything:

| When | What happens |
|---|---|
| every :00 and :30 | new notes get semantically tagged against a fixed taxonomy |
| weekdays 05:00 | your calendar is pulled through the M365 connector |
| as soon as it lands | that becomes today's and the next working day's meeting notes + People stubs |
| 05:00 | changed notes get a proposed data-classification tier for you to review |
| weekdays 07:00 | a morning dashboard renders: today's meetings, open to-dos, new notes |
| Mondays 07:00 | a vault lint reports duplicate tags, broken links, schema gaps |

The meeting pipeline is the part most people install this for, and it is also
the part with a real prerequisite — see below.

## Before you start (a human has to do these)

1. **If your profile points at an institutional AI gateway, be on the network
   that can reach it.** These are typically internal-only. Off VPN, every
   model call fails with a bare `Connection error` that points at nothing —
   the single most common "it's broken" report. `./install.sh --only 90-verify`
   prints the endpoint you are actually pointed at.
2. **Have the API key for that endpoint.** The installer asks for it and puts
   it in the platform keystore; it is not in the profile file and never
   should be.
3. **Have the Claude CLI installed and signed in**, with the Microsoft 365 MCP
   connector approved for your account. Check with `claude mcp list` — you
   should see a Microsoft 365 entry. Without this, the calendar half installs
   cleanly and then produces nothing.
4. **Have the profile file** your colleague sent you, if there is one. A
   profile carries the organization-specific answers — gateway endpoint,
   internal domains, connector tool names — so you are not asked to invent
   them. It contains no credentials, which is why it can be emailed. See
   `installers/profiles/README.md`; without one, the installer simply asks.

## Install

macOS, from a Terminal, with the profile in `~/Downloads`:

```bash
git clone https://github.com/rm21-coder/obsidian-template ~/Obsidian && cd ~/Obsidian && ./install.sh --profile ~/Downloads/ours.env
```

Windows, from PowerShell:

```powershell
git clone https://github.com/rm21-coder/obsidian-template $env:USERPROFILE\Obsidian; cd $env:USERPROFILE\Obsidian; powershell -ExecutionPolicy Bypass -File .\Templates\Scripts\windows\install.ps1 -Profile $env:USERPROFILE\Downloads\ours.env
```

It will ask for a few per-person answers the profile cannot carry — your
display name, your work email, and your assistant's email if you have one. It
will also offer to install a local LLM stack (Ollama + Open WebUI, multi-GB,
needs Docker). **Answer no** unless you specifically want to run models on your
own machine; nothing else depends on it.

Preview without changing anything: add `--dry-run` (macOS).

### One extra step on Windows

The Windows installer does **not** prompt for the gateway key. It prints a
`secret_store.py set <KEY_NAME>` command at the end — run that once. The key
goes into a DPAPI-encrypted file readable only by your Windows account.

Windows also ships five scheduled jobs disabled on purpose: `meeting-pull`,
`source-mail-pull`, `email-tasks` and `agenda-watch`, because each needs something per-user
first, and `classify`, because its first pass must be run by hand with
Obsidian closed. Enable one deliberately after you have validated it:

```powershell
Enable-ScheduledTask -TaskName meeting-pull -TaskPath '\Obsidian\'
```

Run the installer and the updater from a PowerShell opened from the **Start
menu**, not from a terminal inside another app. The Claude desktop app is a
packaged (MSIX) app, and registry keys written from its terminal are visible
only inside it: the dashboard's buttons, registered from there, never appear.
The installer detects this, skips the buttons, and prints the command to run
from a Start-menu PowerShell. Claude can still read logs and explain errors
from its own terminal.

## If you use Obsidian Sync: two required settings

The automation's code lives inside the vault, in `Templates/Scripts/`, and on
a template install the installer is in the vault too. Obsidian Sync can
replicate any file in the vault, so without these settings a compromised
phone or tablet paired to the vault could change the code your scheduled jobs
run, or that the next install runs. In Obsidian under Settings → Sync:

1. **Selective sync: turn off "Sync all other types"**, on every device that
   syncs this vault. Notes, images, audio, video and PDFs still sync. Scripts, locks, LaunchAgent and installer files
   (`.py`, `.sh`, `.lock`, `.plist`, `.js`, `.yaml`, `.ps1`) then never arrive
   from another device.
2. **Excluded folders: add `Templates/Scripts` and `installers`**, on the
   machine that runs the jobs. The two settings overlap on purpose: the
   exclusion also covers anything in those folders Sync does carry, such as a
   JSON settings file.

Both are per device and live in Obsidian, not in the vault, so nothing here
can set or check them for you. Re-check them after reinstalling Obsidian or
re-pairing a device. The installer prints the same reminder when it finishes.

If an install, update or uninstall stops with **`TREE GATE: REFUSED`**, the
installer code in the vault differs from the commit you cloned: a file is
changed, untracked, or hidden from git. Nothing has run. Don't override it:
run `git status --untracked-files=all` and `git diff`, and treat a change you
can't explain as a security event. `--allow-local-changes` (Windows:
`-AllowLocalChanges`) exists for a maintainer running over their own edits,
and every use is logged. A profile must sit in `installers/profiles/` or
outside the vault.
They do not affect `.obsidian/plugins`, which syncs under its own toggle and
which the plugin integrity check watches.

## First run — check it actually works

Do these in order. The first two are safe to re-run anytime. Run them from
the vault folder (`~/Obsidian`, or `%USERPROFILE%\Obsidian` on Windows) — the
relative ones below depend on it, and nothing here is on your PATH.

```bash
./install.sh --only 90-verify
```

Prints a status table: which scripts are present, which jobs are registered,
and which endpoint your model calls resolve to. The endpoint line should name
the gateway, not `api.anthropic.com`.

```bash
python3 ~/Obsidian/Templates/Scripts/meeting_pull.py --dry-run
```

Renders the calendar prompt and calls nothing. This is the fastest way to tell
whether the connector is really wired up before trusting the 05:00 run.

```bash
python3 ~/Obsidian/Templates/Scripts/tag_clippings.py
```

Tags anything untagged, and prints the endpoint it used.

**Want something to look at?** The content folders ship empty on purpose. To
see the system working end to end before your own notes arrive:

```bash
python3 ~/Obsidian/Templates/Scripts/seed_demo_content.py
```

That writes ~74 synthetic notes (an invented company, `.example` addresses) so
the dashboard, tagger, and views have something to act on. `--remove` takes it
all back out cleanly.

## Updating an install you already have

**Windows:** one command, run by the human from PowerShell in the vault:

```powershell
cd $env:USERPROFILE\Obsidian; powershell -ExecutionPolicy Bypass -File .\Templates\Scripts\windows\update.ps1
```

It pulls the new code, reinstalls the requirements, and re-registers the
scheduled tasks, in that order. All three are needed: a pull alone leaves new
requirements uninstalled and old task definitions running. If `update.ps1`
doesn't exist yet, the install predates it, so run `git pull` once first. If it
ends with "Update INCOMPLETE", re-run it from PowerShell opened with **Run as
administrator**. The details, including the integrity alert an update is
expected to raise, are in "Updating an existing install" in
`docs/Windows Setup.md`.

Claude's part is the same as for the install: explain the output and check the
result, for example that every task now launches `pythonw.exe`. Let the human
run the update.

**macOS:** one command, run by the human from the vault:

```bash
cd ~/Obsidian && ./update.sh
```

Do not re-run `install.sh` to update. It doesn't record which components you
declined, so `--auto` would add all of them, including the local LLM stack, and
interactive mode asks every question again. `update.sh` changes only what this
machine already has:

1. It pulls, and runs the rest of the update from the code it just pulled.
2. It reinstalls the requirements.
3. It re-renders and reloads only the scheduled jobs whose template changed,
   prints the diff, and backs up the old copy to
   `~/Library/Logs/obsidian-template-update/`.
4. It reinstalls the plugins from their pins when the pins moved or an installed
   plugin is not its pinned copy. A plugin you updated yourself inside Obsidian
   is put back to the reviewed version.
5. Where an Open WebUI container exists, it reports the container's binding,
   whether it runs the pinned image, and whether the pinned Ollama models
   still match. It reports only; it replaces nothing.
6. It reports the two security controls, without adopting a baseline.

A job that is new upstream, or that you declined, is listed with the
`./install.sh --only <component>` command that adds it. `./update.sh --dry-run`
shows all of this and changes nothing. The repo must be the vault: `~/Obsidian`
is the clone, or a symlink to it.

## When something looks broken

Logs live in `~/Library/Logs/` on macOS (`meeting-pull.log`, `tag-clippings.log`,
`obsidian-classify.log`, and so on). Read the log before theorising.

On Windows, every job logs to `%LOCALAPPDATA%\obsidian-logs\<task-name>.log`
(`tag-clippings.log`, `meeting-pull.log`, `morning-dashboard.log`, …), stdout
and stderr together in one file. Task Scheduler itself throws a job's output
away; the tasks run each script through `run_logged.py`, which captures it. A
failed run ends with a `run_logged: <task> exited with code N` line. Each log
is capped at 5 MB, with one older generation kept as `<task-name>.log.1`.

```powershell
Get-Content "$env:LOCALAPPDATA\obsidian-logs\tag-clippings.log" -Tail 50 -Encoding UTF8
```

The logs are UTF-8; without `-Encoding UTF8`, Windows PowerShell 5.1 shows
dashes and accented letters as garbled characters.

If `%LOCALAPPDATA%\obsidian-logs` is empty or missing, the tasks were registered by an older
version that ran scripts directly. Run the Windows update (see "Updating an
install you already have") to pick up the runner. `Get-ScheduledTaskInfo -TaskName <name> -TaskPath '\Obsidian\'` still
gives the last run time and exit code.

**A job that hung.** Each scheduled task has a time limit sized to its job, and
`run_logged.py` enforces it itself, two minutes before Task Scheduler would.
A run that reaches it leaves a stack dump in its log (a `Thread 0x...
(most recent call first):` block for every thread, showing where it was
stuck) followed by
`run_logged: <task> ran past Ns; stopped it and its children`. The dump is the
diagnosis: report it rather than just re-running. A run still going past its
job's window also shows on the morning dashboard as `fail`, "probably hung".

**No buttons on the Windows dashboard.** The `obsidian-dashboard://` handler
was registered from inside a packaged app's terminal (see "One extra step on
Windows"). Re-run `Templates\Scripts\windows\Install-DashboardActions.ps1`
from a Start-menu PowerShell.


**Console windows flash up every few minutes (Windows).** The tasks are still
registered with the old definition, which launched the console `python.exe`.
Run the Windows update. Afterwards every task should launch `pythonw.exe`.

**The calendar pipeline stopped working on Windows, or a log shows
`ZoneInfoNotFoundError`.** The venv is missing `tzdata`: Windows has no
built-in time-zone database, and the package was added to the requirements on
2026-09-25. Run the Windows update, which reinstalls the requirements.

**Every model call fails with `Connection error`.** You are off the VPN. The
gateway is internal-only. Reconnect and re-run; the scheduled jobs will catch
up on their own.

**The 05:00 calendar pull produced nothing, no error.** Almost always the MCP
connector. Run `claude mcp list` and confirm a Microsoft 365 entry exists, then
`meeting_pull.py --dry-run`. The tool names in the profile must match what
`claude mcp list` reports, not what the desktop app labels them.

**"Claude CLI sign-in expired."** The pull detects this and says so rather than
retrying. Run `claude`, then `/login`, and let the catch-up firing handle it.

**"Your organization does not allow Claude Code to sign in with a Claude
subscription."** The pull detects this too and stops retrying, but signing in
again will not fix it: it is a tenant policy (the CLI's error code is
`oauth_not_allowed_for_organization`). The calendar pull needs either an
Anthropic API key for the CLI or an admin who enables subscription access for
Claude Code. Which of those is acceptable is a question for whoever runs your
Claude rollout, not something to work around locally.

**`meeting_pull` says its config "is not valid JSON" at line 1, column 1
(Windows).** The installer used to write `meeting_pull.json` and
`meeting_prepopulate.json` with a UTF-8 byte-order mark. Run the Windows update:
the scripts now read those files whether or not the mark is there, and the
installer no longer writes it.

**The pull says the API host is not reachable.** It is gating on having a
network route — usually Wi-Fi hasn't come up yet after a sleep. It is not an
error; later catch-up runs handle it.

**A meeting that your assistant booked is classified as a group meeting.**
Their address needs to be in `admin_emails`. Re-run
`./install.sh --only 52-meeting-prepopulate` and enter it.

**A security drift alert.** A watched file changed. That is the control
working. Find out what changed and why before doing anything else; do not
re-baseline to silence it.

## Where to look next

`docs/` has a file per subsystem, and they are written to be read:

- `docs/Meeting-Handoff-MCP-Producer.md` — the calendar pipeline, and the two
  failure modes that are easy to misdiagnose
- `docs/Semantic Auto-Tagger Setup.md` — how tagging decides what it decides
- `docs/Data-Classification.md` — the classification tiers and the review queue
- `docs/Security-Harness.md` — the two security controls and how to respond
- `docs/Windows Setup.md` — the full Windows guide
- `README.md` — every component, every flag

The fastest way to get an answer is to open this folder in Claude Code and ask.
It can read all of the above, check your actual configuration, and tell you
which of the failure modes above matches what you are seeing.
