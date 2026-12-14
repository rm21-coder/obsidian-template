"""agenda_transform.py - write the agenda session's reply into meeting notes.

The writing half of the agenda watcher (agenda_watch.py is the reading half).
The session reads mail and returns each agenda it found as structured JSON:
which meeting note it belongs to, and the agenda's topics and items as plain
text. It has no tool that writes anything. This module is the only writer.

Every field it reads came out of a model that read mail anyone can send, so
the model is trusted with as little as possible:

  * who sent the email, its subject, when it arrived and its Outlook link are
    taken from the mail tool's own results in the session transcript
    (mail_facts), never from the model's reply. A message the tools did not
    return is refused.
  * the target note must be one this script offered (a meeting today or on
    the next working day), it must already exist, and the email's real
    sender must be one of that note's attendees.
  * the agenda arrives as text fields, not markdown. This module writes the
    headings and bullets itself and escapes every markdown character in the
    text, so an email cannot open a link, an embed, a tag, a callout, a
    comment or a code block. The only links written are the message's own
    Outlook link and links on hosts the user listed (link_hosts).
  * it appends only: a note that already has an agenda gets a one-line
    notice instead, and frontmatter is never touched.

The block then passes through output_sanitizer and templater_guard like any
other outside text.

Stdlib only, Python 3.9-compatible (the macOS job runs on /usr/bin/python3).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import stat
from pathlib import Path
from urllib.parse import unquote, urlsplit

import email_task_transform as ET
import output_sanitizer
import templater_guard

KINDS = ("agenda", "attachment_only")
MAX_AGENDAS = 20
MAX_FLAGGED = 20
MAX_TOPICS = 30
MAX_ITEMS = 40
MAX_LEVEL = 4
MAX_LINKS = 3
MAX_TITLE = 200
MAX_TEXT = 1000
MAX_INTRO = 400
MAX_CLOSING = 1000
MAX_LABEL = 120
MAX_SUBJECT = 120
MAX_NAME = 60
MESSAGE_PREFIX = "mail:///messages/"

NOTE_ID_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{4}\Z")
AGENDA_HEADING_RE = re.compile(r"(?m)^##[ \t]+Agenda[ \t]*$")
_PEOPLE_LINK_RE = re.compile(r'^\s*-\s*"?\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]"?\s*$')
_FM_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 _-]*):[ \t]*(.*)$")
_URLISH_RE = ET._SCHEME_RE
# Every ASCII character markdown, Obsidian or a plugin gives a meaning to,
# escaped wherever it appears. "=" only in pairs (highlight); "&" only where
# it would start an entity; "!" needs nothing once "[" is escaped.
_ESCAPE = set("\\`*_[]<>|~$%#^{}")
_PAIRED_EQ_RE = re.compile(r"=(?==)|(?<==)=")
_ENTITY_RE = re.compile(r"&(?=#?[A-Za-z0-9]+;)")
# A line that starts like a list, quote or heading would nest or restyle.
_BLOCK_START_RE = re.compile(r"^(\s*\d{0,9})([-+.)])(?=\s|$)")
_SPACE_RE = re.compile(r"\s+")
_PATH_RE = re.compile(r"[A-Za-z0-9/:._~%!$'*+,;=-]*\Z")
_QUERY_PART_RE = re.compile(r"[A-Za-z0-9%._~+/=-]*\Z")
_TRACKING_KEYS = {"xsdata", "sdata"}


# ---------------------------------------------------------------- text

def _escape_marker(m) -> str:
    """A leading "- x" -> "\\- x", "12. x" -> "12\\. x": the marker, never a digit
    (a backslash before a digit is printed, not read)."""
    lead, mark = m.group(1), m.group(2)
    digits = lead.strip()
    if mark in "-+" and digits:
        return m.group(0)
    if mark in ".)" and not digits:
        return m.group(0)
    return lead + "\\" + mark


def md_text(value, limit: int) -> str:
    """One line of verbatim text that markdown reads as nothing but text.

    Links and URI schemes are replaced, every markdown character escaped,
    and the line kept from starting a list or a numbered item."""
    text = "" if value is None else str(value)
    text = "".join(ch if (ch.isprintable() or ch == " ") else " " for ch in text)
    text = _SPACE_RE.sub(" ", text).strip()
    text = _URLISH_RE.sub("(link omitted)", text)
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    out = []
    for ch in text:
        out.append("\\" + ch if ch in _ESCAPE else ch)
    text = "".join(out)
    text = _PAIRED_EQ_RE.sub("\\\\=", text)
    text = _ENTITY_RE.sub("\\\\&", text)
    text = _BLOCK_START_RE.sub(_escape_marker, text)
    return text


def plain(value, limit: int) -> str:
    """Words only, for the fixed notices: ET.clean_text's stripping."""
    return ET.clean_text(value, limit)


def safe_link(value, hosts) -> str:
    """An https link on one of `hosts`, rebuilt from checked parts, or "".

    The same rules as email_task_transform.outlook_link (no backslash, "@",
    userinfo or port; parser and browser must agree on the host), with the
    tracking parameters Outlook adds to shared links dropped."""
    if not isinstance(value, str) or len(value) > 2048 or not hosts:
        return ""
    if any(c in value for c in " \t\r\n<>()[]\\@\"`") or "%5c" in value.lower():
        return ""
    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in hosts or parts.netloc.lower() != host:
        return ""
    if not _PATH_RE.match(parts.path or "/"):
        return ""
    kept = []
    for pair in parts.query.split("&") if parts.query else []:
        key, _eq, val = pair.partition("=")
        if key.lower() in _TRACKING_KEYS:
            continue
        if not key or not _QUERY_PART_RE.match(key) or not _QUERY_PART_RE.match(val):
            return ""
        kept.append(pair)
    rebuilt = "https://%s%s" % (host, parts.path or "/")
    if kept:
        rebuilt += "?" + "&".join(kept)
    return rebuilt


def link_hosts(config: dict) -> set:
    hosts = set()
    for h in config.get("link_hosts") or []:
        if isinstance(h, str) and re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", h.strip().lower()):
            hosts.add(h.strip().lower())
    return hosts


# ---------------------------------------------------------------- the vault

def split_note(text: str) -> tuple:
    """(frontmatter, body); ("", text) when there is no closed block."""
    if not text.startswith("---"):
        return "", text
    end = text.find("\n---", 3)
    if end < 0:
        return "", text
    return text[3:end], text[end + 4:]


def note_people(frontmatter: str) -> list:
    """The `people:` wikilink targets, stopping at the next key."""
    out, inside = [], False
    for line in frontmatter.splitlines():
        if re.match(r"^people\s*:", line):
            inside = True
            continue
        if inside:
            m = _PEOPLE_LINK_RE.match(line)
            if m:
                out.append(m.group(1).strip())
                continue
            if re.match(r"^\S", line):
                break
    return out


def people_addresses(vault: Path) -> dict:
    """{People note stem: {address, ...}} from Email-Work, Email-Work-2 and
    Email-Personal. Quarantined stubs (folders starting "_") are skipped:
    a low-confidence match must not open a note to a sender."""
    out = {}
    people = vault / "People"
    if not people.is_dir():
        return out
    for note in people.rglob("*.md"):
        if any(part.startswith("_") for part in note.relative_to(people).parts[:-1]):
            continue
        try:
            fm, _body = split_note(note.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        addrs = set()
        for line in fm.splitlines():
            m = _FM_LINE_RE.match(line.strip())
            if m and m.group(1).strip() in ("Email-Work", "Email-Work-2", "Email-Personal"):
                addr = ET.clean_address(m.group(2).strip().strip("'\""))
                if addr:
                    addrs.add(addr)
        if addrs:
            out.setdefault(note.stem, set()).update(addrs)
    return out


def watch_days(now: _dt.datetime) -> list:
    """Today and the next working day (Monday after a Friday or weekend)."""
    today = now.date()
    nxt = today + _dt.timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += _dt.timedelta(days=1)
    return [today, nxt]


def candidates(vault: Path, now: _dt.datetime, own: set, max_attendees: int,
               people=None) -> dict:
    """The meeting notes of today and the next working day with at most
    `max_attendees` people, keyed by note id ("YYYY-MM-DD HHMM").

    Today's meetings that started more than an hour ago are listed too, as
    `closed`: never written to, but shown to the session so an agenda for a
    meeting already over is matched to it rather than to the sender's next
    meeting."""
    meetings = vault / "Meetings"
    if not meetings.is_dir():
        return {}
    people = people_addresses(vault) if people is None else people
    out = {}
    for day in watch_days(now):
        for path in sorted(meetings.glob("%s *.md" % day.isoformat())):
            note_id = path.stem
            if not NOTE_ID_RE.match(note_id):
                continue
            closed = False
            if day == now.date():
                hhmm = note_id[-4:]
                start = now.replace(hour=int(hhmm[:2]) % 24, minute=int(hhmm[2:]) % 60,
                                    second=0, microsecond=0)
                closed = start < now - _dt.timedelta(hours=1)
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            fm, body = split_note(text)
            if not fm:
                continue
            names = note_people(fm)
            if not names or len(names) > max_attendees:
                continue
            addrs = set()
            for name in names:
                addrs |= people.get(name, set())
            addrs -= own
            if not addrs:
                continue
            title, kind = "", ""
            for line in fm.splitlines():
                m = _FM_LINE_RE.match(line.strip())
                if m and m.group(1) == "title":
                    title = m.group(2).strip().strip("'\"")
                elif m and m.group(1) == "type":
                    kind = m.group(2).strip().strip("'\"")
            if kind not in ("Individual", "Group"):
                kind = "Individual" if len(names) == 1 else "Group"
            out[note_id] = {
                "path": path, "addresses": addrs, "closed": closed,
                "kind": kind, "size": len(names),
                "title": plain(title, 80) or plain(", ".join(names[:3]), 80),
                "has_agenda": bool(AGENDA_HEADING_RE.search(body)),
            }
    return out


def meetings_table(cands: dict) -> str:
    """The lines the prompt lists, one per note."""
    lines = []
    for note_id in sorted(cands):
        c = cands[note_id]
        if c.get("kind") == "Individual":
            shape = "one-on-one"
        else:
            shape = "group of %d" % (c.get("size") or len(c["addresses"]))
        notes = []
        if c.get("closed"):
            notes.append("already over")
        elif c["has_agenda"]:
            notes.append("already has an agenda")
        lines.append("%s | %s | %s | %s%s" % (
            note_id, c["title"] or "(untitled)", shape, ", ".join(sorted(c["addresses"])),
            "".join(" | " + n for n in notes)))
    return "\n".join(lines)


def open_candidates(cands: dict) -> dict:
    """The candidates an agenda may still be written to."""
    return {k: v for k, v in cands.items() if not v.get("closed")}


# ---------------------------------------------------------------- the session

def message_key(value):
    """The Graph message id behind a mail:///messages/ URI (or an id)."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    if value.startswith(MESSAGE_PREFIX):
        value = value[len(MESSAGE_PREFIX):].split("?", 1)[0].split("/", 1)[0]
    value = unquote(value)
    return value if re.fullmatch(r"[A-Za-z0-9+/=_-]{8,}", value) else None


def _message_facts(node, facts, depth=0):
    """Record every full message object in one read-tool result.

    A message object is a dict with a string `id`, a `sender` dict holding an
    address and a `receivedDateTime` -- the shape the connector's item read
    returns. JSON inside a string is parsed only under a `text` key (MCP
    content blocks), never inside a message's own fields, so an email body
    that is itself JSON cannot vouch for a sender (the rule meeting_pull's
    _event_facts uses for invites)."""
    if depth > 8:
        return
    if isinstance(node, str):
        if node.lstrip()[:1] in ("{", "["):
            try:
                node = json.loads(node, strict=False)
            except ValueError:
                return
            _message_facts(node, facts, depth + 1)
        return
    if isinstance(node, list):
        for item in node:
            _message_facts(item, facts, depth + 1)
        return
    if not isinstance(node, dict):
        return
    mid, sender = node.get("id"), node.get("sender")
    if (isinstance(mid, str) and isinstance(sender, dict)
            and isinstance(node.get("receivedDateTime"), str)):
        key = message_key(mid)
        addr = ET.clean_address(sender.get("address"))
        if key and addr and key not in facts:
            facts[key] = {
                "sender_address": addr,
                "sender_name": sender.get("name") if isinstance(sender.get("name"), str) else "",
                "subject": node.get("subject") if isinstance(node.get("subject"), str) else "",
                "received": node["receivedDateTime"],
                "weblink": node.get("webLink") if isinstance(node.get("webLink"), str) else "",
            }
    for key, value in node.items():
        if isinstance(value, (dict, list)):
            _message_facts(value, facts, depth + 1)
        elif key == "text" and isinstance(value, str):
            _message_facts(value, facts, depth + 1)


def mail_facts(stdout: str, read_tool: str) -> dict:
    """{message id: facts} for every message the read tool returned without
    an error, from the CLI's stream-json transcript."""
    facts, pending = {}, {}
    for line in (stdout or "").split("\n"):
        try:
            msg = json.loads(line, strict=False)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        content = (msg.get("message") or {}).get("content") if isinstance(msg.get("message"), dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if msg.get("type") == "assistant" and block.get("type") == "tool_use":
                pending[block.get("id")] = str(block.get("name"))
            elif msg.get("type") == "user" and block.get("type") == "tool_result":
                name = pending.pop(block.get("tool_use_id"), None)
                if name == read_tool and not block.get("is_error"):
                    _message_facts(block.get("content"), facts)
    return facts


# ---------------------------------------------------------------- validation

def _items(raw_items) -> list:
    out, prev = [], 0
    for item in (raw_items if isinstance(raw_items, list) else [])[:MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        level = item.get("level")
        level = level if isinstance(level, int) and not isinstance(level, bool) else 1
        level = max(1, min(level, MAX_LEVEL, prev + 1))
        prev = level
        links = []
        for ln in (item.get("links") if isinstance(item.get("links"), list) else [])[:MAX_LINKS]:
            if isinstance(ln, dict):
                links.append({"label": ln.get("label"), "url": ln.get("url")})
        out.append({"text": text, "level": level, "bold": item.get("bold") is True,
                    "links": links})
    return out


def validate(raw, facts: dict, cands: dict, handled: set, own: set) -> tuple:
    """(agendas, flagged): the usable entries, each joined to its message's
    facts and its note. Anything malformed, already handled, not returned by
    the read tool, aimed at a note not offered, or sent by someone who is not
    an attendee of that note is dropped, never repaired."""
    if not isinstance(raw, dict) or not isinstance(raw.get("agendas"), list):
        raise ValueError("the reply had no 'agendas' list")
    agendas, flagged, seen = [], [], set()
    for kind_key, limit, sink in (("flagged", MAX_FLAGGED, flagged),
                                  ("agendas", MAX_AGENDAS, agendas)):
        items = raw.get(kind_key)
        for item in (items if isinstance(items, list) else [])[:limit]:
            if not isinstance(item, dict):
                continue
            key = message_key(item.get("message_id"))
            if not key or key in handled or key in seen:
                continue
            fact = facts.get(key)
            note_id = item.get("note")
            if fact is None or fact["sender_address"] in own:
                continue
            if not isinstance(note_id, str) or note_id not in cands:
                continue
            if cands[note_id].get("closed"):
                continue
            if fact["sender_address"] not in cands[note_id]["addresses"]:
                continue
            entry = {"key": key, "note": note_id, "fact": fact}
            if kind_key == "agendas":
                kind = item.get("kind")
                if kind not in KINDS:
                    continue
                topics = []
                for t in (item.get("topics") if isinstance(item.get("topics"), list) else [])[:MAX_TOPICS]:
                    if isinstance(t, dict) and isinstance(t.get("title"), str) and t["title"].strip():
                        topics.append({"title": t["title"], "items": _items(t.get("items"))})
                if kind == "agenda" and not topics:
                    continue
                entry.update(kind=kind, topics=topics, intro=item.get("intro"),
                             closing=item.get("closing"))
            seen.add(key)
            sink.append(entry)
    agendas.sort(key=lambda e: e["fact"]["received"])
    return agendas, flagged


# ---------------------------------------------------------------- rendering

def local_time(received) -> str:
    """"YYYY-MM-DD HH:MM" in this machine's time zone, or ""."""
    if not isinstance(received, str):
        return ""
    try:
        when = _dt.datetime.fromisoformat(received.replace("Z", "+00:00")[:32])
    except ValueError:
        try:
            when = _dt.datetime.strptime(received[:19], "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=_dt.timezone.utc)
        except ValueError:
            return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=_dt.timezone.utc)
    return when.astimezone().strftime("%Y-%m-%d %H:%M")


def _sender_name(fact) -> str:
    return plain(fact.get("sender_name"), MAX_NAME) or plain(fact["sender_address"], MAX_NAME)


def _outlook(fact) -> str:
    link = ET.outlook_link(fact.get("weblink"))
    return " ([open in Outlook](%s))" % link if link else ""


def render_agenda(entry: dict, hosts: set) -> str:
    fact = entry["fact"]
    when = local_time(fact["received"])
    subject = plain(fact.get("subject"), MAX_SUBJECT).replace('"', "'")
    line = "*Imported automatically from %s's email" % _sender_name(fact)
    if subject:
        line += ' "%s"' % subject
    if when:
        line += ", %s" % when
    line += _outlook(fact)
    intro = md_text(entry.get("intro"), MAX_INTRO)
    if intro:
        line += ' — "%s"' % intro.replace('"', "'")
    out = ["## Agenda", "", line + "*"]
    for n, topic in enumerate(entry["topics"], 1):
        title = md_text(topic["title"], MAX_TITLE).rstrip(":").rstrip()
        out += ["", "### %d. %s" % (n, title or "(untitled)")]
        for item in topic["items"]:
            text = md_text(item["text"], MAX_TEXT)
            if not text:
                continue
            if item["bold"]:
                text = "**%s**" % text
            for ln in item["links"]:
                label = md_text(ln.get("label"), MAX_LABEL)
                url = safe_link(ln.get("url"), hosts)
                if label and url:
                    text += " [%s](%s)" % (label, url)
            out.append("\t" * (item["level"] - 1) + "- " + text)
    closing = md_text(entry.get("closing"), MAX_CLOSING)
    if closing:
        out += ["", closing]
    return "\n".join(out)


def render_notice(kind: str, entry: dict) -> str:
    """Fixed text, with only the sender's name, the subject and the time
    taken from the message (all stripped to plain words)."""
    fact = entry["fact"]
    who = _sender_name(fact)
    what = plain(fact.get("subject"), MAX_SUBJECT).replace('"', "'")
    when = local_time(fact["received"])
    about = ' ("%s"%s)' % (what, ", " + when if when else "") if what else (
        " (%s)" % when if when else "")
    if kind == "attachment_only":
        head = "> [!info] Agenda not imported"
        body = ("> %s sent an agenda for this meeting%s as an attachment or a "
                "link. Import it by hand.%s" % (who, about, _outlook(fact)))
    elif kind == "duplicate":
        head = "> [!note] Another agenda arrived"
        body = ("> %s sent an agenda%s after this note already had one. It was "
                "not imported.%s" % (who, about, _outlook(fact)))
    else:
        head = "> [!warning] Agenda email not imported"
        body = ("> An email from %s%s may contain instructions aimed at the "
                "agenda assistant. Nothing from it was imported.%s" % (who, about, _outlook(fact)))
    return head + "\n" + body


# ---------------------------------------------------------------- writing

def append_block(path: Path, block: str) -> None:
    """Append `block` to the note, atomically, keeping its permissions. The
    block is sanitized and neutralized like any other outside text."""
    block, _counts = output_sanitizer.sanitize_report(block)
    block = templater_guard.neutralize(block)
    text = path.read_text(encoding="utf-8")
    new = text.rstrip("\n") + "\n\n" + block.rstrip("\n") + "\n"
    tmp = path.with_name("." + path.name + ".agenda.tmp")
    tmp.write_text(new, encoding="utf-8")
    try:
        os.chmod(str(tmp), stat.S_IMODE(path.stat().st_mode))
    except OSError:
        pass
    os.replace(str(tmp), str(path))


def write(agendas: list, flagged: list, cands: dict, config: dict) -> dict:
    """Write each entry to its note; returns counts and the handled ids.

    The note is re-read at write time: one that gained an agenda since the
    candidates were built (a manual import, an earlier entry in this run)
    gets the duplicate notice rather than a second agenda."""
    hosts = link_hosts(config)
    counts = {"agenda": 0, "attachment_only": 0, "duplicate": 0, "flagged": 0}
    handled = []
    for entry in flagged:
        path = cands[entry["note"]]["path"]
        if not path.is_file():
            continue
        append_block(path, render_notice("flagged", entry))
        counts["flagged"] += 1
        handled.append(entry["key"])
    for entry in agendas:
        path = cands[entry["note"]]["path"]
        if not path.is_file():
            continue
        try:
            fm, body = split_note(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        if not fm:
            continue
        if AGENDA_HEADING_RE.search(body):
            kind = "duplicate"
            block = render_notice("duplicate", entry)
        elif entry["kind"] == "attachment_only":
            kind = "attachment_only"
            block = render_notice("attachment_only", entry)
        else:
            kind = "agenda"
            block = render_agenda(entry, hosts)
        append_block(path, block)
        counts[kind] += 1
        handled.append(entry["key"])
    counts["handled"] = handled
    return counts
