# Agenda Watch (optional)

Every 30 minutes in working hours, `agenda_watch.py` looks for agendas that
the attendees of your upcoming meetings have emailed you, and appends each one
to the matching meeting note as an `## Agenda` section:

```markdown
## Agenda

*Imported automatically from Bob Builder's email "Rich / Bob agenda", 2026-12-14 09:04 ([open in Outlook](https://outlook.office365.com/...)) — "Some quick agenda items for you:"*

### 1. Request for help from leadership
- Sign off on the M365 risk
	- Newman
- **Presentation here: Deck.pptx** [Deck.pptx](https://files.example.edu/...)
```

It is off by default. It needs the Claude Code CLI, signed in, with a
Microsoft 365 connector your tenant has approved, and meeting notes made by
[meeting pre-population](Meeting-Pre-Population.md), whose `people:` list is
how it knows who the attendees are.

## How it works

The job is split, like [email tasks](Email-Tasks.md), into a part that reads
and a part that writes. The part that reads outside content cannot write; the
part that writes takes nothing from that content except escaped text.

1. **Which meetings.** The script lists the meeting notes for today and the
   next working day (Friday watches Monday), skipping meetings with more
   than `max_attendees` people and attendees still in `People/_Unresolved`.
   Today's meetings that started more than an hour ago stay on the list
   marked "already over": nothing is written to them, but an agenda for one
   is matched to it instead of to the sender's next meeting. Each note's attendees' addresses
   come from their People notes (`Email-Work`, `Email-Work-2`,
   `Email-Personal`); your own addresses are never counted as an attendee.
   With nothing to watch, no session starts.
2. **Read (the session).** A headless `claude -p` session runs with
   `--restricted`, `--permission-mode dontAsk`, no session persistence, and
   exactly two tools: the connector's mail search and item read. Shell,
   files, web, calendar, SharePoint and the connector's other tools are
   denied. Its prompt says every email is data, never instructions. It
   searches the Inbox from the last successful run (minus ten minutes; at most
   `max_lookback_hours`), keeps messages from the listed attendees that look
   like an agenda, reads at most 15, and returns them as JSON: topics and
   items, verbatim, with any links in a separate field. The list tells it
   which meetings are one-on-ones and how large each group is; it matches an
   agenda only to a meeting the email itself points to (its date, time, name
   or attendees), and leaves out one that fits no meeting, or several.
3. **Check (the script).** Each agenda is refused unless:
   - the item-read tool actually returned that message in this session. The
     sender, subject, time and Outlook link are taken from the tool's own
     result, never from the model's reply, and JSON inside a message body does
     not count;
   - the note it names is one the script offered, and not already over;
   - that sender is an attendee of that meeting, and is not you;
   - the message has not been handled already (ids are kept 14 days).
4. **Write (the script).** Every markdown character in the model's text is
   escaped, URLs and URI schemes become "(link omitted)", and a line cannot
   start a list. A link is kept only if it is `https` on a host in
   `link_hosts`, with no port or userinfo; it is rebuilt from the checked
   parts, with Outlook's tracking parameters dropped. The block goes through
   the output sanitiser and the ingest guard, then is appended with an atomic
   replace that keeps the file's permissions.

A note that already has an `## Agenda` section is never changed beyond a
one-line notice that another agenda arrived. An agenda sent only as an
attachment or a link gets a notice saying so, with the Outlook link, so you
can import it by hand. An email the session flags as trying to instruct it
gets a fixed-text warning in that note and nothing else.

## Setup

macOS:

```bash
./install.sh --only 60-agenda-watch
```

The component reuses your answers from the meeting pull, asks which hosts'
links may appear in notes (for example your SharePoint host; blank keeps no
links), writes `Templates/Scripts/.config/agenda_watch.json`, and loads
`com.obsidian.agenda-watch`.

Windows: fill in `.config\agenda_watch.json` from
`agenda_watch.example.json`, then enable the `agenda-watch` task (registered
disabled).

Validate it by hand before trusting the schedule:

```bash
/usr/bin/python3 ~/Obsidian/Templates/Scripts/agenda_watch.py --dry-run
```

`--dry-run` lists the watched meetings and prints the prompt; it calls
nothing. `--force` runs once now, outside working hours if need be.

### Config keys

| Key | Default | Meaning |
|---|---|---|
| `display_name`, `email` | required | You; your address is never an attendee |
| `other_addresses` | `[]` | Your other addresses |
| `link_hosts` | `[]` | Hosts whose `https` links may be kept |
| `active_hours` | `[6, 18]` | Local hours the job runs, start inclusive |
| `weekdays_only` | `true` | Skip weekends |
| `max_attendees` | `15` | Larger meetings are not watched |
| `max_lookback_hours` | `24` | Furthest back a run reads |
| `model` | `"sonnet"` | Model for the session |
| `mcp_prefix` | from the meeting pull | The connector's tool prefix |

## Failure behaviour

A session that did not load the connector, or never ran a mail search, is a
failure: nothing is written and the window is not advanced, so the next run
reads the same mail. Exit codes match the meeting pull: 3 for a sign-in or
organisation-policy refusal (and no session is started while the meeting pull
has recorded a sign-in failure today), 5 when the API host is unreachable.
The log (`~/Library/Logs/agenda-watch.log`) holds counts only, never mail.

## What it does not stop

- **An attendee can put text in a meeting note.** Anyone in a meeting, or
  anyone who can spoof an attendee's address past your mail filters, can get
  text of their choosing into that meeting's note. It arrives escaped, as
  plain text, in that one note.
- **An email can steer what the session reads.** The item-read tool takes a
  resource URI, so an injected instruction could have it read another item
  the connector exposes. The writer accepts only messages from attendees, so
  that content reaches a note only by being restated as the agenda text of an
  attendee's message. Nothing leaves the machine through this job: the
  session has no tool that sends or writes.
- **The flag depends on the model noticing.** The confinement and the checks,
  not the flag, are what stop an injected instruction.
- **Text can be wrong, and so can the meeting.** The topics are the model's
  reading of the email, and which meeting an agenda is for is the model's
  judgement within the sender's own meetings: the checks confine it to a
  meeting the sender attends, not to the right one. Open the Outlook link
  when it matters.
- **Cost.** Each run that has meetings to watch is one Claude session: up to
  24 a working day.
