# Security overview

This page is the whole security picture on one page, for a security
engineer, an IT risk reviewer or a careful adopter. It names every control,
says what each one stops or detects and where it runs, and states the limits
plainly. The detailed documents it links to are the reference; this page does
not repeat them. For what the workflow does, start with
[`Overview.md`](Overview.md); for how it is built,
[`Technical-Overview.md`](Technical-Overview.md).

## Summary

The workflow protects three things. The first is the vault's content: notes
that can hold meeting discussion, personal records and anything else a person
writes down. The second is the automation that runs as the user: scheduled
Python jobs, their virtualenv, their scheduler entries and the Obsidian
plugins that load inside the app. The third is this public repository, which
must never carry anyone's real notes, names or secrets. The stance is layered
controls rather than one wall. Where something can be refused before it lands
(an unsigned mail drop, a plugin file that does not match its pin, an export
above its audience's tier), it is refused. Where it cannot be prevented by
code running as the same user, it is detected and reported. Checks that cannot
see what they need fail closed rather than reporting a clean pass. Each
control's limits are written down next to it, and the main ones are collected
in [What this does not do](#what-this-does-not-do).

## Threat model

### In scope

- **Someone who controls text the pipelines ingest.** A web page clipped into
  `Clippings/`, a message sent to the intake mailbox, a meeting invite read by
  the unattended calendar session, a podcast feed, a YouTube page, a document
  dropped for conversion. The attacker's goals are to run code (through a
  plugin that executes note text, or through a model session with tools), to
  read data they should not (through a model session, a crafted URL that
  reaches a local service, or a rendered query that leaks note text), or to
  get content filed where it should not be.
- **A malicious or compromised Obsidian plugin or Python dependency.** An
  upstream release swapped behind the same version, a hijacked repository, or
  a dependency that changes under a pin.
- **A compromised device paired to the vault.** With Obsidian Sync, a phone
  or tablet can write any file the sync settings carry. On a template install
  the scheduled jobs' code and the installer live in the vault, so a paired
  device that can write them could change what the jobs or the next install
  run. The control is a required setting on the machine that runs the jobs
  ("Sync all other types" off, `Templates/Scripts` and `installers` excluded; see
  [ONBOARDING.md](../ONBOARDING.md#if-you-use-obsidian-sync-two-required-settings)),
  backed by the integrity monitor's scripts and installers scopes and by the
  installers refusing a tree that differs from its git commit.
- **Mistakes that would publish private data.** A real note, a colleague's
  name, an internal hostname or a credential committed to this public
  repository, or a confidential note exported to a wider audience than it is
  cleared for.

### Not a boundary

Code already running as the user is not an adversary these controls can
stop. Every job, monitor and secret lives under the same account, so such code
can read the keystore and silence the monitors. The integrity controls are
tripwires against it, not walls, and process-level monitoring of it is left to
endpoint security (see [What this does not do](#what-this-does-not-do)).

## Trust boundaries

```mermaid
flowchart LR
  subgraph SRC["Outside sources"]
    web["Web clippings"]
    mail["Mail to intake box"]
    invite["Meeting invites"]
    media["Podcast and video URLs"]
    files["Documents and transcripts"]
    rel["Plugin and package releases"]
  end
  subgraph SEAM["Transports and guards"]
    smt["Signed mail drop<br/>HMAC, allowlist, replay cache"]
    cli["Confined CLI session<br/>two calendar tools"]
    ssrf["URL validation<br/>pinned connect"]
    guard["Ingest guard<br/>neutralize"]
    pins["Pinned and hash-locked installs"]
  end
  subgraph VAULT["Vault and automation"]
    notes["Notes"]
    plug["Obsidian plugins"]
    jobs["Scheduled jobs"]
  end
  subgraph OUT["Network and model endpoints"]
    model["Model endpoint"]
    rag["Local RAG UI<br/>loopback only"]
    exp["Exports"]
  end
  mon["Integrity monitors<br/>daily tripwires"]
  web --> guard
  mail --> smt --> guard
  invite --> cli --> guard
  media --> ssrf --> guard
  files --> guard
  guard --> notes
  rel --> pins
  pins --> plug
  pins --> jobs
  notes --> plug
  jobs -->|"note text"| model
  jobs -->|"restricted excluded"| rag
  notes -->|"export gate"| exp
  mon -.-> plug
  mon -.-> jobs
```

Web clippings reach the guard late: the Web Clipper writes the note itself,
and `strip_ads` neutralizes it seconds to minutes afterwards (see
[the guard's limits](#outside-text)).

## Controls at a glance

| Control | What it stops or detects | Where it runs | Details |
|---|---|---|---|
| Plugin release pinning | A plugin file that differs from the reviewed release; an ambient "latest" | Install, and every update that moves the pins or finds a plugin off its pins | [Security-Harness.md](Security-Harness.md) |
| Plugin integrity check | Changed plugin code or manifest, a newly enabled plugin, a changed code-running setting, a hand-edited allowlist | Scheduled daily, and on change to the plugins folder (macOS) | [Security-Harness.md](Security-Harness.md) |
| Workflow integrity monitor | Changed scripts, scheduler entries, venv, templates, job settings, Claude CLI config, secrets file and bytecode; bulk note deletion | Scheduled daily, and on change to scripts or LaunchAgents (macOS) | [Security-Harness.md](Security-Harness.md) |
| Ingest guard | Outside text that would act as plugin code: in the shipped Tasks, Meta Bind, Metadata Menu and core Bases, and in Templater, Dataview and Excalidraw for a vault that installs them |  Every job that writes outside text into the vault | [Security-Harness.md](Security-Harness.md) |
| Confined headless Claude sessions | A crafted invite or diff steering a model session to a shell, files or other connector tools | Every meeting pull, email-tasks and agenda-watch run; every drift review | [Meeting-Handoff-MCP-Producer.md](Meeting-Handoff-MCP-Producer.md), [Email-Tasks.md](Email-Tasks.md), [Agenda-Watch.md](Agenda-Watch.md), [Drift-Review.md](Drift-Review.md) |
| Signed mail-drop transport | Forged, altered, retargeted or replayed capture drops; path traversal | Every mail pull (every 300 seconds on macOS) | [Source-Mail-Transport.md](Source-Mail-Transport.md) |
| Platform keystore for secrets | API keys and app passwords sitting in a plaintext file | Install; every job that reads a secret | [Windows Setup.md](Windows%20Setup.md) |
| Hash-locked dependencies, pinned models | A changed or tampered package or model file reaching the venv or a transcription backend | Install and update; every model load | [README.md](../README.md) |
| URL validation | URLs from feeds or drops reaching loopback, private or metadata addresses, including by redirect or DNS rebinding | Every fetch of a URL the operator did not type | [YouTube Summarizer.md](YouTube%20Summarizer.md) |
| Local RAG UI on loopback | The vault-wide RAG index being reachable from the network | Install and update; the `dast` pass | [Local LLM with Obsidian Vault RAG.md](Local%20LLM%20with%20Obsidian%20Vault%20RAG.md) |
| Dashboard action scheme | A web page using the dashboard's URL scheme to run arbitrary actions or adopt a baseline | Every click | [Dashboard-Actions.md](Dashboard-Actions.md) |
| Classification assistant | Sensitive notes left at the template default tier | Scheduled nightly, with catch-ups | [Data-Classification.md](Data-Classification.md) |
| Export gate | Content leaving at a tier above its audience, including through embeds and queries | Every export or check | [Data-Classification.md](Data-Classification.md) |
| One-command updates | Updating over local edits or a running Obsidian; silently adopting a baseline; leaving retired jobs and plugins installed | Every update | [README.md](../README.md), [Windows Setup.md](Windows%20Setup.md) |
| Repository hygiene | Real notes, names, addresses or credentials reaching the public repository; stale git hooks | Install (recipient side), every commit, every push | [Data-Classification.md](Data-Classification.md), [CLAUDE.md](../CLAUDE.md) |
| Standing security checks | Vulnerable dependencies, unsafe code patterns, shell errors, secrets, stale hooks, non-public content, regressions in the dynamic controls | Commit (`--fast`), push (`--full`), before a release | [CLAUDE.md](../CLAUDE.md) |
| Accepted-findings file | Accepted risks going unargued or outliving their reason | Every `sast` pass | [CLAUDE.md](../CLAUDE.md) |
| Per-push drift review | Documents that the pushed change made false | Every push, in the background, when configured | [Drift-Review.md](Drift-Review.md) |

## Controls by layer

### Supply chain

Community plugins install only from `installers/plugin-pins.json`, which names
each plugin's release tag, the exact download URL of each file and its
SHA-256. The installer downloads into a staging directory, hashes each file,
and on a mismatch refuses with nothing moved into place. Pin ids and file
names must be plain names and URLs https on github.com or
raw.githubusercontent.com, checked before any download. Upgrading a plugin is
a deliberate re-pin with `installers/lib/pin_plugins.py` and a commit, so the
review moment is the diff of the pin file. One deployed file differs from its
pin by design: `quickadd_patch.py` rewrites a call in QuickAdd's `main.js`
after install. The accurate claim is that every plugin was verified against
its pin before installation, not that every deployed file matches it.

Python dependencies follow the same shape. `requirements.txt` says what is
needed; `requirements.lock` (and the `-dropper` and `-dev` pairs) pins every
package, dependencies included, with the hash of every file. Every pip step in
both installers and both updaters installs only a lock, with
`--require-hashes --no-deps --only-binary :all:`; the last flag stops a source
build fetching its build tools unhashed. Before pip runs, a lock line that is
not `name==version` or a `--hash=sha256` continuation (an option, a direct URL,
a wheel path) is refused. `lock_requirements.py` takes hashes
fresh from the index and refuses to write an unhashed entry. A reinstall
replaces only what the lock names, so a package added by hand stays unchecked
until the venv is rebuilt.

Whisper models load through `pinned_model.py`, which downloads a model only
at the commit named in `whisper_model_pins.py` and checks every file the
backend will load against its pinned size and hash. An unpinned model is
refused unless the operator passes `--allow-unpinned-model`, which is logged.
A local model directory is used only when a caller explicitly allows it and
names it by an absolute or `./` path; no shipped job does, and the pins are
checked first.
`yt-dlp` runs with `-I`, `--ignore-config` and only its YouTube extractors,
so a file planted in the working directory or a config file cannot change
what it loads. Other external programs (ffmpeg, ffprobe, claude) are found
through `exe_lookup.find_executable`, which searches only absolute PATH entries
outside the working directory and the vault, and Windows tasks start in
`%LOCALAPPDATA%\obsidian-logs` rather than the scripts folder. Every
LaunchAgent runs with umask 077 and keeps Python bytecode out of the vault
(`PYTHONDONTWRITEBYTECODE`, `PYTHONPYCACHEPREFIX`); the vault root is 0700.

### Outside text

`output_sanitizer.sanitize_report()` runs first wherever outside text could
load or act when a note opens: the weekly and monthly reports, drift-review
task lines, converted documents, the unmatched-meeting digest, YouTube
summaries, podcast transcripts, email tasks, imported agendas, the tagger's promotion log, the
RAG sync report, and the lines `vault_lint --fix-links` rewrites (which leaves
a link in place rather than unlink it into a live tag). It inserts a
zero-width space into every remote-image opener, HTML tag opener (including
`<` before a wikilink), non-http(s) link scheme (entity and escape spellings
included, and a scheme whose colon is followed directly by a web URL, such as
`ms-word:https://...`) and Mermaid block, everywhere including code. It parses
no markdown.

A converted document or a YouTube summary cannot plant a task: every
`#task` in it, however it is glued to the text around it, is broken the same
way, so no line carries the string the Tasks plugin and the dashboard look
for. The dashboard also marks any task it finds in a note converted before
that change ("[from a converted document]"). One limit: a `#task` line in a
web clip saved by Obsidian's own clipper is not marked, because the user's
own tasks live in that folder too. The note is named from the
document's file name with markdown and HTML characters, and any leading dot,
removed.

`templater_guard.neutralize()` is applied by every script that writes text
from outside the vault into a note: meeting pre-population, clipping cleanup,
document conversion, transcripts, YouTube summaries, and the report lines of
the tagger, classifier and RAG sync. It inserts a zero-width space so that the
triggers of the plugins the template ships (Tasks blocks, Meta Bind blocks
and inline fields, Metadata Menu blocks, core Bases blocks) no longer parse,
while the text reads the same. It also defuses Templater commands, Dataview
blocks and inline queries, and Excalidraw triggers. The template does not ship
those three: they were retired in October 2026 and updates remove them. The
guard keeps covering them because a user can install any of them by hand.
Meta Bind ships with its JavaScript off and excluded from the folders that
receive outside text, so even an unguarded field there would not render. Fence languages are matched
the way Obsidian reads them, so encoded variants are covered. A test lists
every guarded writer.

Its stated limits: copied text keeps the zero-width space, setext `===`
headings lose their formatting (and outside text loses working core search
`query` embeds, which the guard now defuses too), some exotic Excalidraw YAML layouts are not parsed, and a new web clipping
stays raw until `strip_ads` rewrites it: seconds on macOS (a folder watch), up
to five minutes on Windows (a schedule). A plugin block in a hostile clipping
opened inside that window would render.

Two pipelines are hardened at the transport. The **mail drop** treats the
mailbox as world-writable: a sender allowlist that rejects everything when
empty, an HMAC-SHA256 over a length-prefixed canonical string compared with
`hmac.compare_digest` (a non-ASCII `hmac:` value is refused before the
comparison, which would otherwise raise and stop the drain), the routing type read from inside the MAC, a timestamp
inside the MAC bounding age to seven days (and rejecting one more than five
minutes in the future), a seen-cache of accepted digests that refuses a replay
inside that window, `text/plain` only by default, a size cap, and filenames
generated locally. The token is never transmitted. The **meeting pull** runs
a headless Claude CLI session with `--restricted` (no code-running tools,
settings files ignored, file tools confined to an empty per-run temp
directory), `--permission-mode dontAsk`, `--allowedTools` naming exactly the
two calendar tools, `--disallowedTools` removing every other built-in and the
rest of the connector, and `--no-session-persistence`. The session only
returns events as JSON against a schema; `meeting_pull.py` builds the
transform's input itself, and checks each emitted event's id and
cancellation flag against the calendar tools' own results: an event the tools
did not return, or a repeated id, is dropped and reported. The stated residual is that the event-read tool
takes a resource URI, so an injected instruction could have it read another
item the connector exposes into the vault. The optional **email tasks** job
runs the same confinement with the connector's mail search and item read as
its two tools; the session returns requests as JSON and
`email_task_transform.py` writes each task line itself, stripping links, URI
schemes, markup and Tasks markers from the model's text and accepting only the
message's own `https` Outlook link, rebuilt from the host it checked. The same
residual applies, bounded to plain text in at most five task lines per
message, each up to 200 characters of task text plus a 60-character subject.
The optional **agenda watch** runs the same confinement and tools. Its writer
takes the sender, subject and time from the mail tool's own results, not the
model's reply, and refuses an agenda unless that sender is an attendee of the
meeting note it names, and that note was one the job offered. It escapes every
markdown character, keeps only `https` links to hosts the user listed, and
appends to the note, never replacing an agenda already there. The residual is
the same, bounded to escaped text in one meeting's note.

Document conversion refuses an archive whose declared member sizes would
inflate past a limit before MarkItDown opens it.

### Runtime integrity

Two standard-library monitors run on Apple's `/usr/bin/python3` (so they work
when the venv is broken), read only, with no network calls.

`plugin_integrity_check.py` hashes each plugin's `main.js` and
`manifest.json` and compares them with an allowlist signed by HMAC, whose key
is generated once and kept in the Keychain (macOS) or a DPAPI-protected file
(Windows). A hand edit to the allowlist reports `ALLOWLIST_TAMPER`. It also
baselines which plugins are enabled, the per-plugin settings that let a plugin
run code from notes or on its own (QuickAdd macros, Metadata Menu formulas,
Tasks' global query, Meta Bind's JavaScript switch and excluded folders, and
for a vault that installs it by hand, Templater's startup templates), every
script and
template those settings point to, and
Omnisearch's HTTP server switch. `BUNDLE_CHANGE`, code that changed without a
version bump, is the strongest supply-chain signal it raises.

`integrity_monitor.py` hashes the scripts (and any `.pyc`, `.so` or `.pth`
planted beside them), the LaunchAgents or `\Obsidian\` scheduled tasks, the
controls' own trust anchors, the jobs' `.config/*.json` settings, the
templates QuickAdd runs, the venv, Python's per-user site-packages, the Claude
CLI's `CLAUDE.md` files and command-running settings (`hooks`, `statusLine`,
`apiKeyHelper`, `env`, `permissions`, MCP servers), and the secrets file.
Every cached `.pyc` an interpreter would load instead of a script must be what
that script compiles to. A drop in the vault's Markdown count of
`max(50, 5%)` raises `BULK_DELETE`. A scope that cannot be scanned reports
`SCAN_FAILED`, and `--update` then refuses rather than adopt an empty state.
The integrity baseline itself is not signed; only file mode protects it.

Both controls run from a copy installed in `~/.local/share/obsidian-security/bin`
(Windows: `%LOCALAPPDATA%\obsidian-security\bin`) under `/usr/bin/python3 -I`
(Windows: the base Python with `-I -S`), so nothing planted in the folder they
watch runs inside them. The monitor reports `INSTALLED_COPY_MISMATCH` when a
vault copy differs from the installed one.

Both controls exit `2` until a baseline exists, so an unbaselined install
shows as inactive rather than clean. The installer offers to record the
baselines as its last step, after every job is in place.

### Secrets and credentials

`secret_store.get_secret()` resolves a secret from the platform keystore
first, and from the environment (which includes `~/dev/secrets/.env`) only
when the keystore has no value and Key Vault is off, so a planted `.env` line
cannot replace a stored secret. The keystore is the
Keychain through Apple-signed `/usr/bin/security` on macOS (values are written
on its stdin, `security -i`, and read back, never passed on a command line
another local account could read with `ps`), a DPAPI-encrypted file on Windows. An optional macOS backend reads Azure Key Vault instead, as a
service principal whose certificate key is the one credential left in the
Keychain; it fails closed off the vault's networks rather than falling back,
and moves secrets off the disk without moving trust off the endpoint
([Key-Vault.md](Key-Vault.md)). The installer stores the model endpoint key, the Open WebUI
key, the mailbox app password and the mail-drop HMAC token in the keystore;
since 2026-10-17 it also moves either mail secret an older install left in
`.env` into the Keychain, unless the Keychain already holds a different value.
Values reach `secret_store.py` over stdin, never its command line, but on
macOS it passes them to `/usr/bin/security` as an argument, so a process
listing taken at that instant could see one; writes happen only at install
or rotation. Every Keychain call has a hard timeout, because an unseen
consent prompt would otherwise hang a headless job. Non-secret configuration
stays in `.env`. The integrity monitor hashes `.env` and, on macOS and Linux,
reports it on every run if group or others can read it. State files are
written `0600` on POSIX; on Windows `restrict_file()` drops ACL inheritance
and grants only the user and `SYSTEM`.

`llm_endpoint.py` decides where model calls go: stock Anthropic by default,
or an institutional gateway named by `LLM_BASE_URL`, with `LLM_API_KEY_NAME`
naming which stored secret holds its key. Routing is configuration, so vault
copies of the scripts never diverge from the repository to change endpoints.

### Network exposure

`url_safety.py` is the one fetcher for URLs the operator did not choose
(podcast enclosures, mail drops, caption tracks). It allows only `http` and
`https`, rejects any name that resolves to a non-public address, walks
redirects by hand and re-validates every hop, connects to the address it
validated (closing DNS rebinding) while keeping the original name for TLS,
ignores environment proxies, caps bodies and sets a wall-clock deadline.
`yt-dlp` makes its own requests outside this module, so it is held to
YouTube hosts and extractors; the caption fetch goes through `safe_fetch`.

The local RAG stack listens on loopback. Ollama listens on `127.0.0.1:11434`;
on Windows, `setup-rag.ps1` confirms the container reaches it there, and
setup and `update.ps1` warn if Ollama listens beyond the machine or an
`OLLAMA_HOST` variable would widen it.
Open WebUI, which can hold the entire vault as a collection, is published as
`127.0.0.1:3000:8080`; the macOS and Windows installers and `update.ps1`
check an existing container's binding with `docker port` and recreate it on
the same volume if it is published anywhere else, and the `dast` pass fails if
it is not loopback-only. Loopback is not a boundary against the operator's own
browser: a web page can reach `127.0.0.1:3000`, by CORS or DNS rebinding. So
the installers start Open WebUI with sign-in on (`WEBUI_AUTH`), CORS limited
to the loopback origins, signup closed and the admin created headlessly, and
the installers and updaters report an existing container that runs with
sign-in off or a wildcard origin.

The dashboard's `obsidian-dashboard://run/<action>` scheme can be fired by any
web page, so its handlers accept exactly three actions (pull meetings, refresh
dashboard, refresh RAG where RAG is set up) and read nothing else from the
URL; anything else exits `2` as an unknown action. The rebaseline button was
removed for this reason: a page that could adopt a baseline could finish a
tamper. On Windows each action also takes the job's lock, honours a cooldown
and a time limit, and logs every click, refused ones included.

### Data handling

The classification assistant, `classify_notes.py`, runs in three layers.
Deterministic detectors for instances of regulated material (an SSN, a
private key block, an API token, an MRN with a value) auto-apply `restricted`
with no model call and record the prior tier. A Haiku-class model judges the
rest against a topic-versus-instance rubric but never writes
`classification`; it writes a suggestion and rationale for a person to accept
or reject. Changes are elevation only, because an automated demotion path
would be an exfiltration primitive, and nothing defaults to `public`.
Rationales are stripped of code, brackets and HTML before they reach the
review page, so model output cannot plant a live field.

The export gate, `disclosure_check.py`, judges an export against its
audience's ceiling (`public`, `internal`, `cleared`) and never passes
`restricted`. It resolves embeds recursively to depth six and judges the whole
closure. It blocks on what it cannot see: an embed that resolves to nothing,
a query block, an unparseable canvas, a tier it does not recognise, ambiguous
frontmatter, Meta Bind fields in folders Meta Bind renders, and a Templater
dynamic command (Templater is retired, but a vault or a recipient may have
it). Several of those blocks cannot be overridden; every
decision and every `--override` reason is appended to the alert log. All
gates read the tier through one reader, `classification_tier.py`, where the
most restrictive of repeated values wins.

The RAG sync excludes `restricted` notes from the local index, deindexes a
note later elevated to it, and excludes unknown tier values and any note over
the shared 1 MiB note read cap (`classification_tier.MAX_NOTE_BYTES`), which
the classifier, taggers, strip-ads and dashboard also apply. The classifier
reads a note's current tier with the same strict reader, refuses a note whose
frontmatter PyYAML cannot parse or whose tier line is unreadable (nothing is
sent, no baseline is written), and re-reads every write before it lands so a
splice can never lower a tier.

### The public repository

All thirteen content folders are gitignored except their `.gitkeep` files, and
a test fails if a new content folder lacks those rules. Demo content is
generated by `seed_demo_content.py`, not committed. The classification audit
(`check_classification.py`) requires `classification: public` on every
committed `.md` outside the template's own scaffolding; it runs as the
`02-classification-audit` install step on the recipient's side, on the staged
copy at commit, and on every version of every note in every pushed commit.
The identity gate (`check_identity_leak.py`) refuses real-looking addresses
outside example domains and, from a gitignored local deny-list, real names
and domains; it scans the index at commit and every pushed commit and ref
name at push. `gitleaks` scans the tree and history. `check_hooks_fresh.py`
fails a commit when the installed hooks are not byte-for-byte the repository's
own, because a stale copy once meant the push gates never ran.

### Continuous checking

`installers/lib/security-checks.sh` runs seven passes: `sca` (pip-audit over
every lock, plus a lock re-verification), `sast` (semgrep and bandit), `shell`
(shellcheck), `secrets` (gitleaks), `hooks`, `content` (classification audit
and identity gate), and `dast` (the Open WebUI binding, and a sandboxed run
that confirms the integrity monitor reports a perturbed file as drift). The
`pre-commit` hook runs `--fast` (secrets, shell, hooks); `pre-push` runs
`--full` and refuses the push on any failure. A missing scanner is a named
skip; a pass that starts and records nothing fails the run. Artifacts go
outside the repository, including for a clean run.

Accepted findings live in `installers/lib/security-suppressions.txt`, one per
line with the exact count of findings it covers, a rationale and a re-check
date. `suppressions.py` fails the run on a passed date, a missing field, or a
count that no longer matches the code, so an accepted risk is re-argued rather
than renewed by habit.

A count is judged only on a semgrep scan that finished. Semgrep's taint
engine abandons a function past a wall-clock limit, reporting it only as a
warning and returning fewer findings, and the limit trips more often under
load. `semgrep_complete.py` rescans every file with such a timeout or an error
serially (`-j 1`), merges the results, and fails the pass as incomplete if
anything still did not finish, so a dropped finding neither passes as clean
nor reads as a short count.

After a passing push, `drift_review.py` starts in the background if it is
configured. A confined Claude session reads the pushed change in a private
`git archive` tree with `--restricted`, `--tools Read,Grep,Glob`,
`--strict-mcp-config`, `--permission-mode dontAsk` and every other built-in
denied; a second session tries to disprove each finding; survivors become
tasks in a vault note after passing through the ingest guard. It never blocks
a push.

## What this does not do

- **Plugins are not sandboxed.** Obsidian community plugins run with the
  user's full privileges inside the app. Pinning checks what is installed and
  the plugin check reports what changed; neither limits what a vetted plugin
  can do.
- **Same-user code wins.** Anything running as the user can read every
  keystore item through the same Apple-signed `security` binary or DPAPI call
  the jobs use, rewrite the monitors, their imports or their state, and edit
  the alert log, which is append-only by convention, not by the file system.
  The monitors report the next morning on what changed while they were
  intact; that is all.
- **Not watched, by decision.** The Python installation the venv is built on,
  the Claude CLI's own binary, `launchctl setenv`, `CLAUDE.md` in a parent of
  the meeting pull's temp directory, `~/.claude/rules`, and bytecode for a
  Python version no job runs. A setting flipped and flipped back between two
  plugin-check runs is not seen, and on Windows both controls run daily only.
- **Process auditing is left to endpoint security.** An earlier control
  scraped the macOS unified log for process spawns; on current macOS those
  events are not visible to user-level queries, so it would have reported a
  clean pass forever, and it was retired. On Windows a poll sees only what is
  alive when it runs. Endpoint detection and response (for example Microsoft
  Defender for Endpoint, or any ESF- or ETW-based tool) sees every spawn
  continuously, and that is where this requirement belongs. EDR does not
  replace these controls: it does not know which plugin release was reviewed,
  which settings let a plugin run note text, or which notes may leave at
  which tier.
- **No real-time egress filtering.** Nothing here blocks outbound
  connections. Jobs send note text to the configured model endpoint (the
  tagger sends bodies from `Clippings/`, `Creations/` and `Meetings/`; the
  classifier sends bodies to judge them). The only tier rules on those calls:
  the classifier never sends a note already `restricted` (a note whose tier
  cannot be read is sent, so it can be re-judged), and the taggers withhold
  both restricted notes and notes whose tier cannot be read unless
  `LLM_ALLOW_RESTRICTED=1` is set on an institutional gateway. Everything below restricted goes, and
  dictation and captions carry no tier at all. An outbound firewall is the
  operator's choice.
- **The ingest guard covers writers, not the app.** It protects text the
  scripts write. A note a person pastes, or a clipping in the window before
  `strip_ads`, is not neutralized, and the guard's other limits are listed
  under [Outside text](#outside-text).
- **Model sessions are confined, not trusted.** The meeting pull's event-read
  tool and the email tasks' and agenda watch's item-read tool can be steered to another item the
  connector exposes, a crafted email can plant a plausible task, and an
  attendee (or a spoofed attendee address) can plant agenda text. Model output
  written to notes (tags, rationales, summaries) is sanitised but can still be
  wrong.
- **The RAG stack is pinned, but not watched.** Open WebUI runs from a pinned
  release by digest and each Ollama model is checked against its pinned
  manifest digest after a pull (`installers/rag-pins.json`). An existing
  container on another image, or a model that changed under its tag, is
  reported, not replaced; models a user pulls by hand are not pinned, apart
  from the embedding model (`nomic-embed-text`) and the setup scripts' own
  models, which are checked when installed; and
  neither the image nor the model files are covered by the integrity monitor
  between updates. Ollama's own API has no authentication; it is
  bound to loopback, and on Windows setup and every update warn if it listens
  beyond the machine, but nothing stops a user who widens it deliberately.
- **The installer cannot verify itself.** `install.sh`, `update.sh`,
  `uninstall.sh`, `install.ps1`, `update.ps1` and `uninstall.ps1` refuse to run, before sourcing
  anything else, when git reports installer code under `installers/`,
  `Templates/Scripts/` or the root scripts as modified, untracked or hidden by
  an ignore rule, and they stop every Python they start from reading bytecode
  in the tree. That check lives in the entry script, so it cannot catch an
  edit to the entry script itself, and it trusts git's own `.git/` folder. The control for that case is the Sync requirement
  above; a release that keeps code outside the vault would remove it, and is
  not planned. The standalone Windows helpers (`Register-Tasks.ps1`,
  `Install-Plugins.ps1`, `setup-rag.ps1`) are not gated themselves; the
  installer and updater that call them are, so run them on their own only
  from a tree one of those has just passed.
- **Hooks can be bypassed.** `--no-verify` skips both hooks. The recipient-side
  classification audit at install, and the push gates that read every pushed
  commit, are the backstops.
- **Classification is assisted, not automatic.** Model verdicts are not
  perfectly stable at low-tier boundaries, which is why a person accepts them.
  The export gate is only as good as the labels it reads.

## Reporting and responding

Findings from the integrity controls and the export gate are appended as JSON
records to `alerts.log` in the security state directory
(`~/.local/share/obsidian-security/` on macOS), raise a desktop notification,
and set a non-zero exit code the scheduler records. Each control also writes
a last-run stamp, and the Morning Dashboard shows each control's state,
including "no baseline". The drift reviewer writes tasks to its configured
vault note and reports outside the repository.

Adopting a baseline is a deliberate act in a terminal, plugin check first:

```bash
/usr/bin/python3 -I ~/.local/share/obsidian-security/bin/plugin_integrity_check.py --update
/usr/bin/python3 -I ~/.local/share/obsidian-security/bin/integrity_monitor.py      --update
```

The question before adopting is whether you made the change. If you did,
review the finding and adopt; if you did not, investigate first. The person
who made the change is the one to adopt it. The updaters never adopt a
baseline; they report the controls and say what fits: every file finding must
be a file in the update's diff, venv findings fit only if the lock changed
or the venv was deliberately rebuilt with the installer and `pip check` is
clean, and a `state_dir`, secrets, `PERMISSIONS` or `BULK_DELETE` finding is not the
update. To test a control without touching live state, set
`OBSIDIAN_SECURITY_STATE_DIR` to a scratch directory for that one run.

Code findings are disclosed, then fixed: each is recorded with its
`file:line`, severity and failure scenario before any repair. One accepted
rather than fixed goes into `security-suppressions.txt` with its count,
rationale and re-check date, where it stays arguable in a diff and fails the
suite once its date passes. The controls were hardened through repeated
adversarial review and an LLM-based code scan; the export gate's blocking
rules, the confined meeting session and the removed rebaseline button all came
from findings in those reviews. A run that reports nothing is evidence of a
check that ran clean, not of a secure system.
