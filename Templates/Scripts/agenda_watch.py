#!/usr/bin/env python3
"""agenda_watch.py - copy meeting agendas from email into the meeting notes.

Every 30 minutes during working hours a confined, headless Claude Code
session (``claude -p``) reads the mail that arrived since the last run through
the Microsoft 365 MCP connector, picks out agendas sent by an attendee of one
of your upcoming meetings (today, or the next working day), and returns each
one as structured JSON. It has exactly two tools, the connector's mail search
and its item reader, and nothing that can write, run commands or reach the
web. This script then hands that JSON to ``agenda_transform.py``, the only
writer, which appends an ``## Agenda`` section to the meeting note.

What the session is trusted with is kept small (see agenda_transform for the
detail): the sender, subject, time and Outlook link come from the mail tool's
own results, not from the model; the note must be one this script offered and
the real sender one of its attendees; the agenda text is escaped so it can
only ever be text. What a crafted email from an attendee can still do: put
text of its choosing into that meeting's note. See docs/Agenda-Watch.md.

It never overwrites: a note that already has an agenda gets a one-line
notice, and an agenda that arrives only as an attachment or a link gets a
notice pointing at the manual agenda skill.

Scheduled by ``com.obsidian.agenda-watch.plist`` (macOS) or the
``agenda-watch`` task in ``windows/schedules.psd1``; both off until set up.
Outside the configured hours, or with no upcoming meeting to watch, a run
exits without starting a session. Validate by hand::

    python3 agenda_watch.py --dry-run     # render the prompt, call nothing
    python3 agenda_watch.py --force       # real run, whatever the hour

Everything person-specific is read from ``.config/agenda_watch.json``
(gitignored; see agenda_watch.example.json). Stdlib only, Python
3.9-compatible.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
import agenda_transform as A  # noqa: E402
import email_task_transform as ET  # noqa: E402
import email_tasks as et  # noqa: E402  (the mail-session confinement is shared)
import meeting_pull as mp  # noqa: E402  (and so is the session machinery)

VAULT_ROOT = SCRIPTS_DIR.parent.parent
REQUIRED_KEYS = ("display_name", "email")
EXIT_AUTH = mp.EXIT_AUTH
EXIT_NO_NETWORK = mp.EXIT_NO_NETWORK
TIMEOUT_SEC = int(os.environ.get("AGENDA_WATCH_TIMEOUT", "600"))
HANDLED_KEEP_DAYS = 14
FIRST_RUN_HOURS = 12
MAX_LOOKBACK_HOURS = 24
OVERLAP_MIN = 10
DEFAULT_MODEL = "sonnet"
DEFAULT_HOURS = (6, 18)
DEFAULT_MAX_ATTENDEES = 15
_MODEL_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")

# Shape of the reply, enforced by the CLI (--json-schema). Who sent each
# email, and when, are deliberately not asked for: they are read from the
# mail tool's own results (agenda_transform.mail_facts).
REPLY_SCHEMA = json.dumps({
    "type": "object",
    "properties": {
        "agendas": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string"},
                "note": {"type": "string"},
                "kind": {"type": "string", "enum": list(A.KINDS)},
                "intro": {"type": "string"},
                "closing": {"type": "string"},
                "topics": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "items": {"type": "array", "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string"},
                                "level": {"type": "integer"},
                                "bold": {"type": "boolean"},
                                "links": {"type": "array", "items": {
                                    "type": "object",
                                    "properties": {"label": {"type": "string"},
                                                   "url": {"type": "string"}},
                                    "required": ["label", "url"]}},
                            },
                            "required": ["text", "level"]}},
                    },
                    "required": ["title", "items"]}},
            },
            "required": ["message_id", "note", "kind", "topics"]}},
        "flagged": {"type": "array", "items": {
            "type": "object",
            "properties": {"message_id": {"type": "string"},
                           "note": {"type": "string"}},
            "required": ["message_id"]}},
    },
    "required": ["agendas"],
})


def log(message: str) -> None:
    print("%s agenda_watch: %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message), flush=True)


def die(message: str) -> None:
    log("ERROR: %s" % message)
    raise SystemExit(1)


def state_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path.home() / ".local" / "share"
    return base / "obsidian-agenda-watch" / "state.json"


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {"handled": {}}
    if not isinstance(state, dict) or not isinstance(state.get("handled"), dict):
        return {"handled": {}}
    return state


def save_state(path: Path, state: dict, today: _dt.date) -> None:
    cutoff = (today - _dt.timedelta(days=HANDLED_KEEP_DAYS)).isoformat()
    state["handled"] = {k: v for k, v in state["handled"].items() if str(v) >= cutoff}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))
    try:
        os.chmod(str(path), 0o600)
    except OSError:
        pass


def load_config(path: Path) -> dict:
    if not path.is_file():
        die("config not found: %s (copy agenda_watch.example.json there and fill "
            "it in; see docs/Agenda-Watch.md)" % path)
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        die("config %s is not valid JSON: %s" % (path, exc))
    if not isinstance(config, dict):
        die("config %s must be a JSON object" % path)
    missing = [k for k in REQUIRED_KEYS if not str(config.get(k, "")).strip()]
    if missing:
        die("config %s is missing required key(s): %s" % (path, ", ".join(missing)))
    if not ET.clean_address(config["email"]):
        die("config 'email' is not an email address")
    model = config.get("model", DEFAULT_MODEL)
    if model and (not isinstance(model, str) or not _MODEL_RE.fullmatch(model)):
        die("config 'model' must be a model name such as sonnet or haiku, not %r" % model)
    return config


def own_addresses(config: dict) -> set:
    return et.own_addresses(config)


def active_hours(config: dict) -> tuple:
    hours = config.get("active_hours") or DEFAULT_HOURS
    try:
        start, end = int(hours[0]), int(hours[1])
    except (TypeError, ValueError, IndexError):
        die("config 'active_hours' must be [start_hour, end_hour], e.g. [6, 18]")
    if not (0 <= start < end <= 24):
        die("config 'active_hours' must satisfy 0 <= start < end <= 24")
    return start, end


def in_hours(config: dict, now: _dt.datetime) -> bool:
    start, end = active_hours(config)
    if config.get("weekdays_only", True) and now.weekday() >= 5:
        return False
    return start <= now.hour < end


def session_command(claude: str, allowed: str, denied: str, model: str) -> list:
    """email_tasks.session_command's confinement with this job's schema:
    restricted, dontAsk, exactly the two mail tools, everything else removed,
    structured output, no transcript kept (it would hold the mail)."""
    command = [claude, "-p",
               "--input-format", "stream-json",
               "--restricted",
               "--permission-mode", "dontAsk",
               "--allowedTools", allowed,
               "--disallowedTools", denied,
               "--json-schema", REPLY_SCHEMA,
               "--output-format", "stream-json", "--verbose",
               "--no-session-persistence"]
    if model:
        command += ["--model", model]
    return command


def window(state: dict, config: dict, now: _dt.datetime) -> tuple:
    """(after, before) in UTC ISO: from the last successful run, less a
    small overlap (handled ids stop repeats), bounded to the last day."""
    cap = max(1, min(int(config.get("max_lookback_hours") or MAX_LOOKBACK_HOURS),
                     MAX_LOOKBACK_HOURS))
    after = now - _dt.timedelta(hours=FIRST_RUN_HOURS)
    last = state.get("last_success")
    if isinstance(last, str):
        try:
            prev = _dt.datetime.fromisoformat(last.replace("Z", "+00:00"))
            if prev.tzinfo is not None and prev <= now:
                after = prev - _dt.timedelta(minutes=OVERLAP_MIN)
        except ValueError:
            pass
    after = max(after, now - _dt.timedelta(hours=cap))
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return (after.astimezone(_dt.timezone.utc).strftime(fmt),
            now.astimezone(_dt.timezone.utc).strftime(fmt))


def render_prompt(template: str, config: dict, allowed: str, after: str, before: str,
                  table: str) -> str:
    search, read = allowed.split()
    values = {
        "SEARCH_TOOL": search, "READ_TOOL": read,
        "AFTER_DATETIME": after, "BEFORE_DATETIME": before,
        "USER_NAME": ET.clean_text(config["display_name"], 80),
        "USER_ADDRESSES": ", ".join(sorted(own_addresses(config))),
        "MEETINGS": table,
    }
    for key, value in values.items():
        template = template.replace("{{%s}}" % key, value)
    if "{{" in template:
        die("unsubstituted placeholder left in the rendered prompt")
    return template


def apply_reply(stdout: str, allowed: str, cands: dict, config: dict, state: dict,
                today: _dt.date) -> dict:
    """Parse the session's transcript and reply, write the notes, record
    what was handled. Raises ProducerOutputError / ValueError on a reply
    that cannot be used."""
    search, read = allowed.split()
    raw = et.extract_requests(stdout, search)
    facts = A.mail_facts(stdout, read)
    agendas, flagged = A.validate(raw, facts, cands, set(state["handled"]),
                                  own_addresses(config))
    offered = len(raw.get("agendas") or []) + len(raw.get("flagged") or [])
    dropped = offered - len(agendas) - len(flagged)
    if dropped > 0:
        log("WARNING: %d entr%s dropped: not returned by the mail tool, not for an "
            "offered meeting, not from one of its attendees, or malformed"
            % (dropped, "y" if dropped == 1 else "ies"))
    counts = A.write(agendas, flagged, cands, config)
    for key in counts.pop("handled"):
        state["handled"][key] = today.isoformat()
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--config", default=os.environ.get("AGENDA_WATCH_CONFIG"))
    parser.add_argument("--prompt", default=os.environ.get("AGENDA_WATCH_PROMPT"))
    parser.add_argument("--vault", default=None)
    parser.add_argument("--claude", default=os.environ.get("AGENDA_WATCH_CLAUDE"))
    parser.add_argument("--dry-run", action="store_true",
                        help="render the prompt and print the command; call nothing")
    parser.add_argument("--force", action="store_true",
                        help="run outside the configured hours")
    parser.add_argument("--from-stream", metavar="FILE",
                        help="write agendas from a saved session transcript "
                             "(stream-json stdout) instead of running a session")
    args = parser.parse_args(argv)

    config_path = (Path(args.config).expanduser() if args.config
                   else SCRIPTS_DIR / ".config" / "agenda_watch.json")
    prompt_path = (Path(args.prompt).expanduser() if args.prompt
                   else SCRIPTS_DIR / "agenda_watch_prompt.txt")
    vault = Path(args.vault).expanduser().resolve() if args.vault else VAULT_ROOT
    config = load_config(config_path)
    now_local = _dt.datetime.now()
    if not (args.force or args.dry_run or args.from_stream) and not in_hours(config, now_local):
        return 0

    allowed, denied = et.tools(config)
    model = config.get("model", DEFAULT_MODEL) or ""
    spath = state_path()
    state = load_state(spath)
    now = _dt.datetime.now(_dt.timezone.utc)
    today = now_local.date()
    max_att = int(config.get("max_attendees") or DEFAULT_MAX_ATTENDEES)
    cands = A.candidates(vault, now_local, own_addresses(config), max_att)

    if args.from_stream:
        stdout = Path(args.from_stream).read_text(encoding="utf-8")
        counts = apply_reply(stdout, allowed, cands, config, state, today)
        save_state(spath, state, today)
        log("from %s: %s" % (args.from_stream, counts))
        return 0

    if not A.open_candidates(cands):
        log("no upcoming meeting to watch; no session started")
        return 0
    after, before = window(state, config, now)
    prompt = render_prompt(prompt_path.read_text(encoding="utf-8"), config, allowed,
                           after, before, A.meetings_table(cands))
    if args.dry_run:
        log("dry run - would invoke: claude -p --input-format stream-json --restricted "
            "--permission-mode dontAsk --allowedTools %r --disallowedTools <%d tools> "
            "--output-format stream-json --verbose%s, prompt on stdin after %ds"
            % (allowed, len(denied.split()), " --model %s" % model if model else "",
               mp.CONNECTOR_WAIT_SEC))
        log("window %s .. %s; %d meeting(s) watched, %d already over"
            % (after, before, len(A.open_candidates(cands)),
               len(cands) - len(A.open_candidates(cands))))
        print(prompt)
        return 0

    if mp.auth_block_active():
        log("the Claude CLI needs a sign-in (recorded by the meeting pull today); "
            "not starting a session")
        return EXIT_AUTH
    if not mp.network_ready():
        log("the API host is not reachable; not attempting the run")
        return EXIT_NO_NETWORK
    claude = mp.find_claude(args.claude)
    command = mp.keep_awake(session_command(claude, allowed, denied, model))
    log("starting (window %s .. %s, %d meeting(s) watched)"
        % (after, before, len(A.open_candidates(cands))))
    workdir = tempfile.mkdtemp(prefix="agenda_watch_cwd_")
    try:
        done = mp.run_session(command, prompt, mp.CONNECTOR_WAIT_SEC, TIMEOUT_SEC, workdir)
    except subprocess.TimeoutExpired:
        log("session exceeded %ds and was killed" % TIMEOUT_SEC)
        return 1
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    # Never echo the stream: it holds the mail. failure_text keeps only the
    # CLI's own words.
    words = mp.failure_text(done.stdout, done.stderr)
    if done.returncode != 0:
        if words.strip():
            print(words.rstrip()[-2000:], flush=True)
        if mp.ORG_POLICY_RE.search(words):
            log("FATAL: the Claude CLI was refused because %s" % mp.ORG_POLICY_ADVICE)
            return EXIT_AUTH
        if mp.AUTH_FAILURE_RE.search(words):
            log("FATAL: the Claude CLI cannot authenticate: run `claude`, sign in "
                "with /login, then re-run this")
            return EXIT_AUTH
        log("session exited %d" % done.returncode)
        return 1
    try:
        counts = apply_reply(done.stdout or "", allowed, cands, config, state, today)
    except (mp.ProducerOutputError, ValueError) as exc:
        log("the session returned no usable reply: %s" % exc)
        return 1
    state["last_success"] = before
    save_state(spath, state, today)
    log("done: %d agenda(s), %d attachment notice(s), %d duplicate notice(s), "
        "%d flagged" % (counts["agenda"], counts["attachment_only"],
                        counts["duplicate"], counts["flagged"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
