#!/usr/bin/env python3
"""meeting_prepopulate.py — Generate Obsidian meeting placeholders + People
stubs from a producer agent's weekly schedule handoff JSON (e.g. a
Microsoft 365 / Power Automate flow — see docs/Meeting-Pre-Population.md).

Docs: docs/Meeting-Pre-Population.md — feature overview, configuration,
      and the JSON handoff contract a producer must implement.

Triggered by launchd `WatchPaths` on the local handoff-drop folder (populated
by meeting_pull.py or any other drop-folder relay — see
docs/HANDOFF-ARCHITECTURE.md), plus a Sunday 21:00 belt-and-suspenders timer.

Manual usage:
    /usr/bin/python3 ~/Obsidian/Templates/Scripts/meeting_prepopulate.py                   # process all .ready
    /usr/bin/python3 ~/Obsidian/Templates/Scripts/meeting_prepopulate.py --dry-run
    /usr/bin/python3 ~/Obsidian/Templates/Scripts/meeting_prepopulate.py --handoff <path>
    /usr/bin/python3 ~/Obsidian/Templates/Scripts/meeting_prepopulate.py --no-move --verbose
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from zoneinfo import ZoneInfo

# Cross-platform: force UTF-8 on stdout/stderr so non-ASCII meeting subjects or
# attendee names can't crash logging on Windows' legacy cp1252 console. No-op
# on macOS/Linux.
try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except Exception:
    pass

# Pluggable handoff ingestion (contract vs transport). Ensure this script's own
# directory is importable so the sibling module resolves under any working dir.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import script_lock  # noqa: E402  (needs the path insert above)
import security_common  # noqa: E402
import handoff_source as hs  # noqa: E402
# Invite text, attendee names and locations are written into new notes; none
# of it may run as Templater code (see templater_guard).
import templater_guard  # noqa: E402

# ============================================================
# Paths and constants
# ============================================================

def _path_env(env_key: str, default: Path) -> Path:
    """Allow overrides via env vars for testability (e.g., sandbox runs)."""
    v = os.environ.get(env_key)
    return Path(v) if v else default


HOME = Path.home()
VAULT = _path_env('MEETING_PREPOP_VAULT', HOME / 'Obsidian')
PEOPLE_DIR = _path_env('MEETING_PREPOP_PEOPLE_DIR', VAULT / 'People')
# Sub-folder for low-confidence stubs (e.g., external attendees whose only
# identifier was an email or an unsplit display name). Quarantined here so
# they don't pollute the main People/ list but stay wikilink-resolvable.
PEOPLE_UNRESOLVED_DIR = PEOPLE_DIR / '_Unresolved'
MEETINGS_DIR = _path_env('MEETING_PREPOP_MEETINGS_DIR', VAULT / 'Meetings')
MEETINGS_SERIES_DIR = MEETINGS_DIR / 'Series'

SCRIPTS_DIR = _path_env(
    'MEETING_PREPOP_SCRIPTS_DIR',
    HOME / 'Obsidian' / 'Templates' / 'Scripts')

# Local handoff-drop folder. Populated by meeting_pull.py or any other
# drop-folder relay (rsync, SFTP, manual import) - see
# docs/HANDOFF-ARCHITECTURE.md. Override with MEETING_PREPOP_HANDOFF_DIR.
# ~/MeetingIngest rather than a folder under the vault: the drop folder sits OUTSIDE the vault on purpose: raw handoff JSON is
# ingest staging, not content, and a folder under Templates/Scripts/ would be
# carried to every device by Obsidian Sync and walked by every vault scan.
HANDOFF_DIR = _path_env('MEETING_PREPOP_HANDOFF_DIR',
                        Path.home() / 'MeetingIngest')
PROCESSED_SUBDIR = '_processed'

LOCK_DIR = SCRIPTS_DIR / '.locks'
LOG_DIR = _path_env('MEETING_PREPOP_LOG_DIR', SCRIPTS_DIR / 'logs')
LOG_FILE = LOG_DIR / 'meeting_prepopulate.log'

DEFAULT_TZ = 'America/New_York'

# Supported schema versions
SUPPORTED_SCHEMA_VERSIONS = {1}

# Fence markers (this pipeline's; meeting_prep.py owns its own)
FENCE_AGENDA_START = '<!-- meeting-prepopulate:agenda:start -->'
FENCE_AGENDA_END = '<!-- meeting-prepopulate:agenda:end -->'
FENCE_PREP_START = '<!-- meeting-prepopulate:prep:start -->'
FENCE_PREP_END = '<!-- meeting-prepopulate:prep:end -->'
FENCE_INVITE_START = '<!-- meeting-prepopulate:invite:start -->'
FENCE_INVITE_END = '<!-- meeting-prepopulate:invite:end -->'

# Personal email domains (for stub Email-Personal vs Email-Work routing)
PERSONAL_DOMAINS = {
    'gmail.com', 'yahoo.com', 'outlook.com', 'hotmail.com',
    'icloud.com', 'me.com', 'aol.com', 'protonmail.com',
    'msn.com', 'comcast.net', 'verizon.net', 'live.com',
    'mac.com', 'sbcglobal.net', 'cox.net', 'att.net',
    # Also shared free-mail / multi-tenant providers. Besides stub routing,
    # this set is what organic backfill refuses to treat as identifying:
    # a domain anyone can sign up for vouches for no one.
    'googlemail.com', 'proton.me', 'pm.me', 'ymail.com', 'rocketmail.com',
    'yahoo.co.uk', 'hotmail.co.uk', 'live.co.uk', 'outlook.co.uk',
    'gmx.com', 'gmx.net', 'gmx.de', 'mail.com', 'email.com',
    'yandex.com', 'yandex.ru', 'mail.ru', 'zoho.com', 'zohomail.com',
    'fastmail.com', 'fastmail.fm', 'hey.com', 'tutanota.com', 'tuta.io',
    'duck.com', 'hushmail.com', 'qq.com', '163.com', '126.com',
}

# Group/office mailbox heuristics (Handoff Contract §1a; defense-in-depth)
GROUP_MAILBOX_DOMAIN_RE = re.compile(r'@exchange\.[a-z0-9-]+\.[a-z]+$', re.I)
GROUP_MAILBOX_DISPLAY_PREFIXES = ('grp-', 'dg-', 'dl-', 'org-')
GROUP_MAILBOX_DIRECTORY_TYPES = {
    'DistributionList', 'MailUniversalDistributionGroup',
    'MailUniversalSecurityGroup', 'RoomMailbox', 'EquipmentMailbox',
}

# Video credential patterns (Pre-Pop Spec §15)
VIDEO_PATTERNS = [
    ('zoom', re.compile(r'https?://[a-z0-9.-]*zoom\.us/\S+', re.I)),
    ('zoom', re.compile(r'Meeting ID:\s*[\d\s]+', re.I)),
    ('zoom', re.compile(r'Passcode:\s*\S+', re.I)),
    ('teams', re.compile(
        r'https?://teams\.microsoft\.com/l/meetup-join/\S+', re.I)),
    ('teams', re.compile(r'Conference ID:\s*[\d\s]+', re.I)),
    ('webex', re.compile(r'https?://[a-z0-9.-]*\.webex\.com/\S+', re.I)),
    ('meet', re.compile(r'https?://meet\.google\.com/\S+', re.I)),
]

# Email regex (RFC 5322 simplified)
EMAIL_RE = re.compile(r'\b[\w.+-]+@[\w-]+\.[\w.-]+\b')

# Cleanliness regexes for name normalization (Pre-Pop Spec §8.2)
# No surrounding \s*: _strip_clean collapses whitespace afterwards anyway,
# and a leading \s* made both patterns quadratic on a run of spaces (4.5 s
# at 50k). The email pattern excludes '<' and '@' from its first class so a
# failed attempt stays local: '<[^>]*@[^>]*>' was cubic on "<@" repeated
# (finding 5278624, >30 s at 20k). An address cannot contain '<' or '>'.
PAREN_STRIP_RE = re.compile(r'\([^)]*\)')
EMBEDDED_EMAIL_STRIP_RE = re.compile(r'<[^<>@]*@[^<>]*>')
CREDENTIAL_SUFFIX_RE = re.compile(
    r',\s*(MD|PhD|Ph\.D\.|MBA|RN|MPH|DO|DDS|JD|EdD|MS|MA)'
    r'(\s+(MD|PhD|Ph\.D\.|MBA|RN|MPH|DO|DDS|JD|EdD|MS|MA))*\s*$',
    re.I,
)

# Filename time prefix (also enforced by meeting_prep.py)
FILENAME_TIME_FMT = '%Y-%m-%d %H%M'


# ============================================================
# Logging
# ============================================================

log = logging.getLogger('meeting_prepopulate')


def setup_logging(verbose: bool, dry_run: bool) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter(
        '%(asctime)s %(levelname)s [%(funcName)s] %(message)s')
    fh = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=5_000_000, backupCount=5, encoding='utf-8')
    fh.setFormatter(fmt)
    log.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    log.info('---- run start (dry_run=%s, verbose=%s) ----',
             dry_run, verbose)


# ============================================================
# Concurrency: single-instance lock
# ============================================================

def acquire_lock() -> 'object':
    """Single-instance guard; logs and exits 0 if another run holds it.

    Lock lives under SCRIPTS_DIR, which honours MEETING_PREPOP_SCRIPTS_DIR, so
    a relocated install keeps its own lock instead of sharing the default.
    Caller holds the returned handle for the lifetime of the run -- the flock
    is tied to the open file description, so dropping it releases silently.
    """
    return script_lock.acquire_or_exit(
        'meeting_prepopulate', warn=log.warning, dir=LOCK_DIR)


# ============================================================
# Filtering and classification (Pre-Pop Spec §5)
# ============================================================

def parse_iso(s: str) -> dt.datetime:
    # Python <3.11 fromisoformat rejects 'Z' suffix; accept it explicitly.
    if isinstance(s, str) and s.endswith('Z'):
        s = s[:-1] + '+00:00'
    return dt.datetime.fromisoformat(s)


def is_group_mailbox(email: str, display: str | None,
                     directory_type: str | None = None) -> bool:
    """Defense-in-depth: catch any office/group mailbox that slipped past
    the producer's filter (Handoff Contract §1a, Pre-Pop Spec §5.5)."""
    if email and GROUP_MAILBOX_DOMAIN_RE.search(email):
        return True
    if directory_type in GROUP_MAILBOX_DIRECTORY_TYPES:
        return True
    if display:
        d = display.lower()
        if any(d.startswith(p) for p in GROUP_MAILBOX_DISPLAY_PREFIXES):
            return True
        if d.startswith('office of '):
            return True
    return False


# Vocabulary of things that are a personal block rather than a meeting, seeded
# from a month of real calendar data: travel legs, time off, errands, and
# heads-down work. This list is only a SEED -- it is consulted solely for
# events that carry no participants at all, and the learning store below picks
# up whatever it misses from the user's own corrections. Resist growing it by
# hand; deleting the note teaches it instead.
PERSONAL_BLOCK_RE = re.compile(
    r'\b('
    # Plural forms are spelled out deliberately: \b after a singular stem
    # will not match "installers", and a block that slips through generates a
    # junk note rather than failing loudly.
    r'pto|ooo|out of office|vacation|holidays?|'                   # time off
    r'flights?|fly to|airlines?|airport|departs?|layovers?|'       # travel
    r'hold|block(?:ed)?|placeholder|no meetings|busy|focus|'       # blocks
    r'work on|working on|finish up|finalize|write up|writing|'     # heads-down
    r'appts?|appointments?|dentist|dental|doctors?|physical|'      # errands
    r'haircuts?|repairs?|installers?|deliver(?:y|ies)|'
    r'pick ?ups?|drop ?offs?|lunch|dinner|breakfast|gym|'
    r'workouts?|commute|drive to'
    r')\b', re.I)

# Confirmation codes, flight numbers and clock times make every occurrence of
# a repeating block look unique, which would defeat subject-keyed learning.
_KEY_PAREN_RE = re.compile(r'\([^)]*\)')
_KEY_DIGIT_RE = re.compile(r'\d+')


def block_key(subject: str) -> str:
    """Normalize a subject into a stable learning key.

    Collapses the variable parts of a repeating entry so that all its
    occurrences share one key::

        "Delta Air Lines flight 2712 to Atlanta (G5WFPS)" -> delta air lines flight to atlanta
        "Delta Air Lines flight 1149 to Atlanta (G7QJ21)" -> delta air lines flight to atlanta
        "PTO - offsite" / "PTO- offsite"                   -> pto offsite

    Keys are for machine matching, not display; the original subject is stored
    alongside so the state file stays readable.
    """
    s = (subject or '').lower()
    while True:
        new = _SUBJECT_PREFIX_RE.sub('', s)
        if new == s:
            break
        s = new
    s = _KEY_PAREN_RE.sub(' ', s)
    s = _KEY_DIGIT_RE.sub(' ', s)
    s = re.sub(r'[^a-z]+', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def looks_like_personal_block(subject: str) -> bool:
    """Seed heuristic: does this subject read as a personal block?"""
    return bool(subject) and bool(PERSONAL_BLOCK_RE.search(subject))


# Hosted-meeting join URLs. A calendar entry carrying one of these is a real
# meeting someone will show up to, even when nobody was formally invited.
JOIN_LINK_RE = re.compile(
    r'(?:\b[\w.-]*zoom\.us/|teams\.microsoft\.com/l/meetup-join|'
    r'teams\.live\.com/meet|\bmeet\.google\.com/|\b[\w.-]*webex\.com/|'
    r'\bmeet\.jit\.si/|\bwhereby\.com/)',
    re.I)


def has_join_link(m: dict) -> bool:
    """True if the event carries a hosted-meeting join URL.

    Used to rescue self-organized working sessions from the solo-block skip:
    someone who blocks time on their own calendar and pastes a Zoom link into
    it is holding a meeting, not reserving quiet time. Checks the structured
    location fields first, then the body.

    Note the body is redacted upstream for `private`/`confidential`
    sensitivity, so a link appearing only in the body of a sensitive event is
    invisible here and the event keeps its solo classification.
    """
    loc = m.get('location') or {}
    if loc.get('is_teams_meeting') or loc.get('teams_join_url'):
        return True
    for field in (loc.get('display'), m.get('body_preview')):
        if field and JOIN_LINK_RE.search(field):
            return True
    return False


def organizer_is_group_mailbox(m: dict) -> bool:
    """True when the invite came from a shared/departmental mailbox rather
    than from a person. The producer already decides this (it needs the same
    answer to attribute an organizer), so trust its flag and fall back to
    the local heuristic only when the field is absent."""
    org = m.get('organizer') or {}
    if org.get('is_group_mailbox'):
        return True
    return is_group_mailbox(org.get('email') or '', org.get('display_name'))


def count_optional_as_participants(m: dict) -> bool:
    """Whether optional attendees count toward this meeting's participant set.

    Normally they must not: an optional attendee is a courtesy copy, and
    counting them would turn every 1:1 into a crowd (Pre-Pop Spec §5.5).

    A departmental-mailbox blast inverts that convention. The coordinator is
    booked `required` and the entire distribution — the user included — is
    `optional`. Counting required-only there leaves exactly one participant,
    so the invite is filed as a 1:1 with whoever holds the required slot.
Seen in the wild on a recurring
    announcement from a finance-office mailbox: 1 required + 7-8 optional,
    filed as a 1:1 with the lone required attendee on every occurrence for
    months.

    This is a property of the invite, not of any one integration path, which
    is why it survived every producer the pipeline has had.
    """
    return organizer_is_group_mailbox(m)


def should_skip_meeting(m: dict, now: dt.datetime,
                        tz: ZoneInfo, treat_as_utc: bool,
                        skip_subject_re: 're.Pattern | None' = None,
                        learned: dict | None = None
                        ) -> str | None:
    """Apply §5.1 skip rules. Return reason or None."""
    if m.get('my_response_status') == 'declined':
        return 'declined'
    if m.get('is_cancelled'):
        return 'cancelled'
    if m.get('is_private_appointment'):
        return 'private'
    if skip_subject_re and skip_subject_re.match(m.get('subject') or ''):
        return 'informational-subject'
    hint = (m.get('producer_classification_hint') or {}).get('class')
    if hint == 'solo':
        # An event with no participants is usually a personal block, but not
        # always -- exec offices book working sessions through delegate access
        # and they arrive looking identical to self-booked time. Silently
        # dropping the ambiguous ones is how the user walks into a meeting
        # with nowhere to type, so the benefit of the doubt goes to creating
        # the note. Order matters: certainty first, learned rules next, seed
        # heuristic last, and anything still unresolved becomes a flagged note.
        subject = m.get('subject') or ''
        if has_join_link(m):
            pass                                   # hosted meeting: certain
        elif block_key(subject) in (learned or {}).get('suppress', {}):
            return 'learned-block'                 # user deleted it before
        elif looks_like_personal_block(subject):
            return 'solo-block'                    # reads as a block
        # else: fall through and generate a flagged note
    if hint == 'personal_block':
        return 'personal-block-others-pto'
    try:
        start = normalize_event_time(
            m['start'], bool(m.get('is_all_day')), tz, treat_as_utc)
    except (KeyError, ValueError, TypeError):
        return 'unparseable-start'
    # Judged on the END time, not the start: a meeting already under way
    # is in progress, not past, and that is exactly the moment a note is
    # wanted. Comparing against the start meant any run after the hour
    # struck refused to create the note for the meeting being sat in.
    # max() guards an end time that parses earlier than the start.
    try:
        finish = normalize_event_time(
            m['end'], bool(m.get('is_all_day')), tz, treat_as_utc)
    except (KeyError, ValueError, TypeError):
        finish = start
    if max(start, finish) < now:
        return 'in-the-past'
    return None


def classify(m: dict, user_email: str, groups_idx: 'GroupsIndex',
             contact_by_email: dict, admin_emails: set[str]
             ) -> tuple[str, str | None, int]:
    """Return (meeting_type, group_link_or_none, n_others).

    Classification (Pre-Pop Spec §5.2 revised 2026-05-15 to match canonical
    meeting-note convention):
      - n_others == 1 → 'Individual'
      - n_others >= 2 AND Groups/X.md matched by subject or attendee set → 'Group'
      - n_others >= 2 AND no Group match → 'Ad-hoc'

    Admin-assistant emails (config-driven) are treated as effectively-
    optional and excluded from n_others.

    Optional attendees are excluded too, EXCEPT on group-mailbox invites --
    see count_optional_as_participants() for why that exception exists.
    """
    include_optional = count_optional_as_participants(m)
    others_emails: set[str] = set()
    for a in m.get('attendees') or []:
        if a.get('is_resource'):
            continue
        if a.get('response_status') == 'declined':
            continue
        if a.get('is_optional') and not include_optional:
            continue
        if is_group_mailbox(a.get('email') or '', a.get('display_name')):
            continue
        e = (a.get('email') or '').lower()
        if not e or e == user_email:
            continue
        if e in admin_emails:
            continue  # admin-assistant demotion (Pre-Pop Spec §5.5)
        others_emails.add(e)
    n_others = len(others_emails)

    if n_others <= 1:
        return 'Individual', None, n_others

    subject = m.get('subject') or ''
    group_stem = groups_idx.match(subject, others_emails,
                                  participants=n_others + 1,
                                  user_email=user_email)
    if group_stem:
        return 'Group', group_stem, n_others

    return 'Ad-hoc', None, n_others


# ============================================================
# Name normalization (Pre-Pop Spec §8.2, §8.3)
# ============================================================

def _strip_clean(s: str) -> str:
    s = EMBEDDED_EMAIL_STRIP_RE.sub(' ', s)
    # Only up to the last ')': a '(' with no ')' after it can never match,
    # and each one used to rescan to the end of the string (quadratic).
    last = s.rfind(')')
    if last >= 0:
        s = PAREN_STRIP_RE.sub(' ', s[:last + 1]) + s[last + 1:]
    s = CREDENTIAL_SUFFIX_RE.sub('', s)
    s = s.replace("'", '').replace('"', '')
    s = re.sub(r'\s+', ' ', s).strip()
    return s


# Characters that cannot appear in a People-note filename stem. The stem comes
# from an attendee's display name or email local part -- text any outsider can
# author, because anyone can send a meeting invite. Unsanitized, a display name
# like "../../Somewhere/evil" made `target_dir / f"{stem}.md"` resolve outside
# People/ and write a stub there. Path separators, drive colons, the
# Windows-reserved set and control characters are all refused; with no
# separators left, ".." can no longer be a path segment.
#
# Found by Microsoft M-DASH, 2026-09-23 (five findings, CWE-22). Applied at the
# one place a stem becomes a filename rather than at each of the canonical_name
# branches that produce one, so a future branch cannot reintroduce it.
_UNSAFE_STEM_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


# Windows device names, refused as a whole stem whatever the extension:
# "CON.md" opens the console, not a file. Characters alone do not catch these.
_RESERVED_STEMS = frozenset(
    ['CON', 'PRN', 'AUX', 'NUL'] + [f'COM{i}' for i in range(1, 10)]
    + [f'LPT{i}' for i in range(1, 10)])

# A filename component is limited to 255 BYTES on APFS, ext4 and NTFS. A
# longer display name raised "File name too long" mid-handoff, the handoff
# was never acked, and every later run failed on the same invite -- one
# outsider-authored name stalled all meeting pre-population. Leave room for
# a " 12" collision suffix and ".md". Adversarial review, 2026-09-25.
_MAX_STEM_BYTES = 200


def _safe_stem(s: str) -> str:
    """Reduce an attendee-derived name to one safe filename component."""
    s = _UNSAFE_STEM_RE.sub(' ', s or '')
    # Drop tokens made only of dots: the remains of "../" once the separator
    # is gone. "A." in "Jane A. Doe" is not dot-only and is kept.
    s = ' '.join(t for t in s.split() if t.strip('.'))
    s = s.strip('.').strip() or 'Unknown'
    if len(s.encode('utf-8')) > _MAX_STEM_BYTES:
        s = s.encode('utf-8')[:_MAX_STEM_BYTES].decode('utf-8', 'ignore')
        s = s.rstrip('. ') or 'Unknown'
    head, dot, tail = s.partition('.')
    if head.strip().upper() in _RESERVED_STEMS:
        # Windows matches the name before the FIRST dot: "aux.md (name)" is
        # still the AUX device, so the marker goes on that part.
        s = f'{head.strip()} (name){dot}{tail}'
    return s


# Windows' classic MAX_PATH is 260 characters for the WHOLE path, including
# the terminating NUL, unless long paths are enabled machine-wide (not
# something a template can assume). The 200-byte stem cap above keeps a
# filename legal on every filesystem, but on Windows the vault path plus
# People\_Unresolved\ plus 200 characters still exceeded 260, the write
# failed, and the invite stalled the handoff there -- found on the Windows
# ARM64 test laptop, 2026-09-25. Leave room for a " 99" collision suffix.
_WIN_MAX_PATH = 259
_COLLISION_ROOM = len(" 99.md")


def _fit_path_limit(stem: str, target_dir: Path) -> str:
    """Shorten `stem` so target_dir/<stem 99>.md fits Windows' path limit.
    A no-op elsewhere."""
    if sys.platform != "win32":
        return stem
    budget = _WIN_MAX_PATH - len(str(target_dir.resolve())) - 1 - _COLLISION_ROOM
    if len(stem) <= budget:
        return stem
    return stem[:max(budget, 8)].rstrip(". ") or "Unknown"


def _is_credential_token(s: str) -> bool:
    return bool(re.fullmatch(
        r'(MD|PhD|Ph\.D\.|MBA|RN|MPH|DO|DDS|JD|EdD|MS|MA)', s, re.I))


def _is_email_like(s: str) -> bool:
    return '@' in s and EMAIL_RE.fullmatch(s) is not None


def _parse_email_local_as_name(email: str) -> tuple[str, str] | None:
    """jane.doe@example.edu -> ('Jane', 'Doe'). Returns None if local-part
    doesn't look like first.last."""
    local = email.split('@', 1)[0]
    if '.' not in local:
        return None
    parts = local.split('.')
    if len(parts) < 2:
        return None
    if not all(p.isalpha() and len(p) >= 2 for p in parts):
        return None
    first = parts[0].capitalize()
    last = parts[-1].capitalize()
    return first, last


def canonical_name(given: str | None, surname: str | None,
                   display: str | None, email: str
                   ) -> tuple[str, str]:
    """Apply the Pre-Pop §8.2 + §8.3 waterfall. Return (canonical, source)
    where canonical is 'Last, First' or similar suitable as a People filename
    stem, and source is one of: gn+sn-clean, display-comma, display-split,
    display-single, email-local-parsed, email-local-fallback."""

    # §8.3 cleanliness checks on producer-supplied gn/sn
    g_clean = _strip_clean(given) if given else ''
    s_clean = _strip_clean(surname) if surname else ''

    # Reject if gn or sn contains corruption
    if any(ch in (g_clean or '') for ch in '<@') or _is_credential_token(g_clean):
        g_clean = ''
    if any(ch in (s_clean or '') for ch in '<@') or _is_credential_token(s_clean):
        s_clean = ''

    if g_clean and s_clean:
        return f'{s_clean}, {g_clean}', 'gn+sn-clean'

    # Display-name parsing
    if display:
        d = _strip_clean(display)
        if d:
            if ',' in d:
                left, _, right = d.partition(',')
                left = left.strip()
                right = right.strip()
                if left and right:
                    return f'{left}, {right}', 'display-comma'
                return d, 'display-comma-malformed'
            if _is_email_like(d):
                # Email-format display - fall through to email-local parse
                pass
            else:
                parts = d.rsplit(' ', 1)
                if len(parts) == 2:
                    return f'{parts[1]}, {parts[0]}', 'display-split'
                return d, 'display-single'

    # Email-local parsing (§8.2 step 3)
    parsed = _parse_email_local_as_name(email)
    if parsed:
        first, last = parsed
        return f'{last}, {first}', 'email-local-parsed'

    # Final fallback (§8.2 step 4)
    return email.split('@', 1)[0], 'email-local-fallback'


def normalize_name_for_match(name: str) -> str:
    """Lowercase, strip middle initials, collapse whitespace, strip
    credential suffixes. Used for the §8.1 step 2 secondary match."""
    n = CREDENTIAL_SUFFIX_RE.sub('', name)
    n = re.sub(r'\b[A-Z]\.\s*', '', n)  # middle initials
    n = re.sub(r'\s+', ' ', n).lower().strip()
    return n


# ============================================================
# Video credential stripping (Pre-Pop Spec §15)
# ============================================================

def strip_video_credentials(text: str | None
                            ) -> tuple[str, str | None, int]:
    """Strip Zoom/Teams/Webex/Meet URLs, IDs, passcodes from `text`.
    Return (cleaned_text, provider_detected, redactions). The provider is
    derived from URL patterns seen *before* stripping, so it can be written
    to frontmatter even when the URL itself is removed."""
    if not text:
        return text or '', None, 0
    provider: str | None = None
    redactions = 0
    cleaned = text
    for prov, pat in VIDEO_PATTERNS:
        matches = pat.findall(cleaned)
        if matches:
            redactions += len(matches)
            if provider is None:
                provider = prov
            cleaned = pat.sub('[video credentials redacted]', cleaned)
    # Collapse multiple consecutive redaction markers
    cleaned = re.sub(
        r'(\[video credentials redacted\]\s*){2,}',
        '[video credentials redacted] ', cleaned)
    return cleaned.strip(), provider, redactions


def strip_location_credentials(location_display: str | None,
                               is_teams: bool, provider_hint: str | None
                               ) -> tuple[str, str | None]:
    """For location.display, replace stripped credentials with a generic
    `[Provider meeting]` marker so the meeting-type info is preserved."""
    if not location_display:
        return '', provider_hint
    provider = provider_hint
    cleaned = location_display
    for prov, pat in VIDEO_PATTERNS:
        if pat.search(cleaned):
            if provider is None:
                provider = prov
            cleaned = pat.sub('', cleaned)
    if is_teams and provider is None:
        provider = 'teams'
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if provider and not cleaned:
        cleaned = f'[{provider.capitalize()} meeting]'
    elif provider and cleaned:
        cleaned = f'{cleaned} ({provider.capitalize()})'
    return cleaned, provider


# ============================================================
# People index and dedup (Pre-Pop Spec §8.1)
# ============================================================

# Every People frontmatter field that holds an address, in match order.
# Email-Work-2 is a second work address (a university and a health-system
# one, say). It is matched on everywhere the other two are, but organic
# backfill never writes it: see organic_email_backfill.
PEOPLE_EMAIL_FIELDS = ('Email-Work', 'Email-Work-2', 'Email-Personal')
# The fields organic backfill may fill when empty.
BACKFILL_EMAIL_FIELDS = ('Email-Work', 'Email-Personal')


def _fm_field_re(key: str) -> re.Pattern:
    """`key: value` on one frontmatter line. [ \\t]*, not \\s*: \\s matches a
    newline, so an empty `Email-Work:` used to capture the NEXT line
    ("Mobile Phone: ...") as its value -- junk index keys, and a backfill
    that saw every empty field as populated."""
    return re.compile(rf'(?m)^{re.escape(key)}[ \t]*:[ \t]*(.*)$')


class PeopleIndex:
    """Holds email -> filename and normalized-name -> filename maps,
    plus alias and preferred_name lookups, built from People/*.md."""

    def __init__(self) -> None:
        self.email_to_stem: dict[str, str] = {}
        self.name_to_stem: dict[str, str] = {}
        self.stem_to_emptyfields: dict[str, set[str]] = {}
        # The user's own org domains (load_org_domains); organic backfill
        # writes only addresses in one of these or a domain already on the
        # note. Empty means only the latter.
        self.org_domains: frozenset[str] = frozenset()
        self._loaded = False

    def load(self) -> None:
        if not PEOPLE_DIR.is_dir():
            log.warning('People dir does not exist: %s', PEOPLE_DIR)
            return
        # Scan both People/ and the low-confidence quarantine subfolder so
        # subsequent runs dedup against previously-quarantined stubs.
        candidate_paths = list(PEOPLE_DIR.glob('*.md'))
        if PEOPLE_UNRESOLVED_DIR.is_dir():
            candidate_paths.extend(PEOPLE_UNRESOLVED_DIR.glob('*.md'))
        n_aliases = 0
        n_unverified = 0
        for p in candidate_paths:
            try:
                text = p.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            stem = p.stem
            fm_lines = self._extract_fm(text)
            if fm_lines is None:
                continue
            fm = '\n'.join(fm_lines)

            empties: set[str] = set()
            vm = _fm_field_re(EMAIL_UNVERIFIED_KEY).search(fm)
            unverified = bool(vm) and vm.group(1).strip().strip('"\'').lower() == 'false'
            if unverified:
                n_unverified += 1
            for key in PEOPLE_EMAIL_FIELDS:
                m = _fm_field_re(key).search(fm)
                if not m:
                    continue
                val = m.group(1).strip()
                if val and not unverified:
                    self.email_to_stem[val.lower()] = stem
                elif key in BACKFILL_EMAIL_FIELDS:
                    empties.add(key)
            if empties:
                self.stem_to_emptyfields[stem] = empties

            # Name indices: filename + aliases + preferred_name
            self.name_to_stem[normalize_name_for_match(stem)] = stem
            # Aliases are name synonyms for this person. The first alias to
            # claim a normalized key keeps it -- silently remapping an
            # already-indexed name would move attendees between People notes
            # on the next run (same rule as GroupsIndex.load()).
            for alias in parse_fm_aliases(fm):
                key = normalize_name_for_match(alias)
                if not key:
                    continue
                owner = self.name_to_stem.get(key)
                if owner and owner != stem:
                    log.warning(
                        'PeopleIndex: alias %r on [[%s]] already maps to '
                        '[[%s]] -- ignored', alias, stem, owner)
                    continue
                self.name_to_stem[key] = stem
                n_aliases += 1
            pref = self._parse_preferred_name(fm)
            if pref:
                self.name_to_stem[normalize_name_for_match(pref)] = stem

        log.info('PeopleIndex: %d files, %d email keys, %d name keys '
                 '(%d from aliases), %d files with empty email fields, '
                 '%d unverified stub(s) not email-indexed',
                 len(candidate_paths),
                 len(self.email_to_stem),
                 len(self.name_to_stem),
                 n_aliases,
                 len(self.stem_to_emptyfields),
                 n_unverified)
        self._loaded = True

    @staticmethod
    def _extract_fm(text: str) -> list[str] | None:
        if not text.startswith('---'):
            return None
        lines = text.splitlines()
        for i in range(1, len(lines)):
            if lines[i].rstrip() == '---':
                return lines[1:i]
        return None

    @staticmethod
    def _parse_preferred_name(fm: str) -> str | None:
        m = _fm_field_re('preferred_name').search(fm)
        if not m:
            return None
        v = m.group(1).strip().strip("'").strip('"')
        return v or None

    def lookup_by_email(self, email: str) -> str | None:
        return self.email_to_stem.get(email.lower()) if email else None

    def lookup_by_name(self, name: str) -> str | None:
        return self.name_to_stem.get(normalize_name_for_match(name))


# ============================================================
# Groups index and fuzzy subject matching (Pre-Pop Spec §5)
# ============================================================

GROUPS_DIR = _path_env('MEETING_PREPOP_GROUPS_DIR', VAULT / 'Groups')

# Common prefixes to strip from meeting subjects (groups don't have these,
# but stripping is benign there). Suffix-stripping is deliberately NOT
# done — collapsing "Microsoft Biweekly" → "microsoft" produces false
# positives against any subject containing "Microsoft".
_SUBJECT_PREFIX_RE = re.compile(
    r'^\s*(fyi|save the date|reminder|invitation|invite|'
    r'action required|hold)\s*[:\-]\s*',
    re.I)


def normalize_for_group_match(s: str) -> str:
    s = s.lower()
    # Strip prefixes repeatedly (catch nested "FYI: Reminder: foo")
    while True:
        new = _SUBJECT_PREFIX_RE.sub('', s)
        if new == s:
            break
        s = new
    s = s.replace('&', ' and ')
    s = s.replace('-', '')  # bi-weekly → biweekly
    s = re.sub(r'[^a-z0-9]+', ' ', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def parse_fm_aliases(fm: str) -> list[str]:
    r"""Read an `aliases:` value out of a frontmatter block.

    Tolerant of the three shapes Obsidian and hand-editing produce:
    an indented block list (what the Properties editor writes), an
    unindented block list, and an inline flow list (`aliases: [a, b]`)
    or bare scalar. Shared by PeopleIndex and GroupsIndex -- both index
    notes the Properties editor is free to rewrite.

    Whitespace between the colon and the value is matched with
    [^\S\n]* rather than \s*: a plain \s* crosses the newline, so an
    empty `aliases:` followed by another key would report that key's
    line as the alias (e.g. 'classification: confidential').
    """
    # `-(?:[ \t].*)?` and not `-[ \t].*`: a blank list item is a bare '-',
    # and requiring the space there would fail the whole block match and
    # drop every sibling alias with it.
    m = re.search(r'(?m)^aliases[^\S\n]*:[^\S\n]*\n((?:^[ \t]*-(?:[ \t].*)?\n?)+)',
                  fm)
    if m:
        out: list[str] = []
        for line in m.group(1).splitlines():
            ln = line.strip()
            if ln.startswith('-'):
                v = ln[1:].strip().strip("'").strip('"')
                if v:
                    out.append(v)
        return out
    m = re.search(r'(?m)^aliases[^\S\n]*:[^\S\n]*(.*)$', fm)
    if m:
        raw = m.group(1).strip()
        if raw.startswith('[') and raw.endswith(']'):
            return [v.strip().strip("'").strip('"')
                    for v in raw[1:-1].split(',') if v.strip()]
        v = raw.strip("'").strip('"')
        return [v] if v else []
    return []


def split_frontmatter(text: str) -> tuple[str, str]:
    """Return (frontmatter_body, note_body). Both '' when there is no block."""
    if not text.startswith('---'):
        return '', text
    end = text.find('\n---', 3)
    if end < 0:
        return '', text
    return text[3:end], text[end + 4:]


# Tier 3 trusts group coverage only when at least this share of the group's
# linked members has an email on file (see GroupsIndex.match).
COVERAGE_MIN_RESOLVABLE = 0.7


class GroupsIndex:
    """Index of Groups/*.md files: normalized title → stem, plus member-email
    sets for each group (built by resolving body wikilinks against the
    PeopleIndex). Used for fuzzy subject match and attendee-overlap fallback
    when classifying meetings.

    A group's `aliases:` are indexed exactly like its filename, so an
    Outlook subject that does not resemble the group's name ("Compute
    Infrastructure Executive Oversight Committee" for Groups/Compute
    Infrastructure Exec.md) can be taught to the matcher without renaming
    the group note.
    """

    def __init__(self, people_idx: 'PeopleIndex') -> None:
        self._people = people_idx
        self.stems: list[str] = []
        self.norm_to_stem: dict[str, str] = {}
        self.stem_to_members: dict[str, set[str]] = {}  # emails
        # People stems the group note links, with or without an email on
        # file, and the subset that has one. A member with no email is
        # UNKNOWN to tier 3, not absent: see match().
        self.stem_to_people: dict[str, set[str]] = {}
        self.stem_to_resolvable: dict[str, set[str]] = {}
        self.stem_to_aliases: dict[str, list[str]] = {}

    def load(self) -> None:
        if not GROUPS_DIR.is_dir():
            log.warning('Groups dir does not exist: %s', GROUPS_DIR)
            return
        wikilink_re = re.compile(r'\[\[([^\]|]+)(?:\|[^\]]+)?\]\]')
        with_email = set(self._people.email_to_stem.values())
        n_aliases = 0
        for p in GROUPS_DIR.glob('*.md'):
            stem = p.stem
            self.stems.append(stem)
            self.norm_to_stem[normalize_for_group_match(stem)] = stem
            members: set[str] = set()
            people: set[str] = set()
            try:
                text = p.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue

            # Aliases are calendar-subject synonyms for this group. A stem
            # always wins over an alias, and the first alias to claim a
            # normalized key keeps it -- silently remapping an already-indexed
            # subject would move meetings between groups on the next run.
            aliases = parse_fm_aliases(split_frontmatter(text)[0])
            self.stem_to_aliases[stem] = aliases
            for alias in aliases:
                key = normalize_for_group_match(alias)
                if not key:
                    continue
                owner = self.norm_to_stem.get(key)
                if owner and owner != stem:
                    log.warning(
                        'GroupsIndex: alias %r on [[%s]] already maps to '
                        '[[%s]] -- ignored', alias, stem, owner)
                    continue
                self.norm_to_stem[key] = stem
                n_aliases += 1

            # Strip frontmatter for member-link parsing
            if text.startswith('---'):
                end = text.find('\n---', 4)
                if end >= 0:
                    body = text[end + 4:]
                else:
                    body = text
            else:
                body = text
            for link in wikilink_re.findall(body):
                link = link.strip()
                # Skip ![[image.png]] (these don't appear as link.group(1) here
                # because findall captures the text inside [[...]]; however
                # the same regex catches them, so filter by file-extension).
                if link.lower().endswith(('.png', '.jpg', '.jpeg', '.svg',
                                          '.webp', '.gif')):
                    continue
                if link.startswith('Meetings.base') or link == 'Meetings':
                    continue
                # Resolve link → email via PeopleIndex
                stem_match = self._people.lookup_by_name(link)
                if stem_match:
                    people.add(stem_match)
                    # find any email associated with that stem
                    for email, s in self._people.email_to_stem.items():
                        if s == stem_match:
                            members.add(email)
            self.stem_to_members[stem] = members
            self.stem_to_people[stem] = people
            self.stem_to_resolvable[stem] = people & with_email
        log.info('GroupsIndex: %d groups, %d with at least one resolved '
                 'member, %d alias key(s)',
                 len(self.stems),
                 sum(1 for v in self.stem_to_members.values() if v),
                 n_aliases)

    def attendee_people(self, attendee_emails: set[str]) -> set[str]:
        """The people behind a set of addresses, as tier 3 counts them: one
        People stem per person however many addresses they appear at. An
        address with no People note stays a distinct (unmatchable) person
        keyed by the address. meeting_group_backfill.py reports overlap
        through this too, so its numbers are the ones the match was made on.
        """
        return {self._people.email_to_stem.get(e.lower(), '\0' + e.lower())
                for e in attendee_emails}

    def too_small(self, stem: str, participants: int,
                  user_email: str = '') -> bool:
        """True when the meeting has 4+ participants (the user included) and
        the group is a small one of at most 3 people (its linked members plus
        the user). A 3-person group never describes a meeting that size,
        however the subject or the attendee overlap scored."""
        if participants < 4:
            return False
        linked = set(self.stem_to_people.get(stem, ()))
        if not linked:
            return False  # roster unknown: nothing to compare against
        me = self._people.email_to_stem.get((user_email or '').lower())
        if me:
            linked.add(me)
        else:
            linked.add('\0user')
        return len(linked) <= 3

    def match(self, subject: str, attendee_emails: set[str],
              participants: int = 0, user_email: str = '') -> str | None:
        """Match a meeting to a Groups/ entry. Three-tier:

        When `participants` (everyone on the meeting, user included) is
        given, a group of 3 or fewer people is never matched to a meeting of
        4 or more (see too_small).

        Tiers 1 and 2 run over group filenames *and* their `aliases:`, so
        an alias behaves as a first-class name for matching purposes.

        1. Exact normalized-title match.
        2. All title-tokens ⊆ subject-tokens (most specific match wins —
           prefer larger token sets to avoid 'Microsoft' matching 'Microsoft
           Biweekly' when the subject is 'Microsoft CAB').
        3. Attendee-set Jaccard/coverage fallback (Jaccard ≥ 0.5 OR group-
           coverage ≥ 0.7, with at least 2 people overlapping), counted in
           people rather than addresses and over the members that have an
           email on file. Coverage is trusted only when at least
           COVERAGE_MIN_RESOLVABLE of the group's linked members are
           resolvable; otherwise only Jaccard can match.
        """
        norm_subj = normalize_for_group_match(subject)
        subject_tokens = set(norm_subj.split())

        # 1. Exact normalized match
        if (norm_subj in self.norm_to_stem
                and not self.too_small(self.norm_to_stem[norm_subj],
                                       participants, user_email)):
            return self.norm_to_stem[norm_subj]

        # 2. All title-tokens contained in subject-tokens
        candidates: list[tuple[int, str]] = []
        for norm_title, stem in self.norm_to_stem.items():
            title_tokens = set(norm_title.split())
            if not title_tokens:
                continue
            # Avoid false positives on single short tokens like "it" or "ai"
            if len(title_tokens) == 1:
                only = next(iter(title_tokens))
                if len(only) < 4:
                    continue
            if (title_tokens.issubset(subject_tokens)
                    and not self.too_small(stem, participants, user_email)):
                candidates.append((len(title_tokens), stem))
        if candidates:
            candidates.sort(reverse=True)  # prefer largest (most specific)
            return candidates[0][1]

        # 3. Attendee-set overlap fallback, counted in people.
        attendees = self.attendee_people(attendee_emails)
        best_stem: str | None = None
        best_score = 0.0
        for stem, members in self.stem_to_members.items():
            if not members:
                continue
            if self.too_small(stem, participants, user_email):
                continue
            people = self.stem_to_resolvable.get(stem, set())
            linked = self.stem_to_people.get(stem, set())
            overlap = len(attendees & people)
            if overlap < 2:
                continue
            union = len(attendees | people)
            jaccard = overlap / union if union else 0.0
            # Coverage counts only the resolvable members, so on its own it
            # let a 3-person group with one blank Email-Work match any meeting
            # the other two attended (2/2). It is evidence only when most of
            # the group is visible; otherwise the unknowns could be anyone.
            if len(people) >= COVERAGE_MIN_RESOLVABLE * len(linked):
                coverage = overlap / len(people)
            else:
                coverage = 0.0
            score = max(jaccard, coverage * 0.8)
            if (jaccard >= 0.5 or coverage >= 0.7) and score > best_score:
                best_score = score
                best_stem = stem
        return best_stem


# ============================================================
# People stub creation / organic backfill (Pre-Pop Spec §8)
# ============================================================

def _email_domain(value: str) -> str:
    v = value.strip().strip('"\'').lower()
    return v.rsplit('@', 1)[1] if '@' in v else ''


def _ascii_letters(s: str) -> str:
    """Lower-case ASCII letters only, accents folded (Jos\u00e9 -> jose)."""
    import unicodedata
    folded = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z]', '', folded.lower())


def local_part_matches_name(stem: str, email: str) -> bool:
    """Does the address's local part plausibly belong to the person `stem`
    names? Conservative on purpose (finding 5278620): organic backfill binds
    an address to a note found by NAME, so a vouched domain alone let any
    mailbox there -- a shared one, a colleague's -- be written onto whoever
    the invite's display name matched.

    The rule: the local part, letters only and without a +tag, must contain
    the surname -- or a prefix of it at least five letters long, since
    directories truncate (smith, jsmith, john.smith, smithj, jsmit2) -- and
    whatever letters are left over must be empty, the first name, or begin
    or end with the first initial. A local part that is exactly the first
    name (pat@, as small organisations do) also matches. `stem` is "Last,
    First" or "First Last";
    a trailing collision number (" 2") is ignored. A one-word stem matches
    only when the local part is that word. Anything else is skipped and
    logged; the field stays empty for the user to fill.
    """
    local = email.strip().lower().rsplit('@', 1)[0].split('+', 1)[0]
    letters = _ascii_letters(local)
    name = re.sub(r'\s+\d+$', '', stem).strip()
    if ',' in name:
        last_raw, first_raw = name.split(',', 1)
    else:
        words = name.split()
        if len(words) < 2:
            return bool(letters) and letters == _ascii_letters(name)
        first_raw, last_raw = words[0], words[-1]
    first = _ascii_letters(first_raw.split()[0] if first_raw.split() else '')
    last_words = [_ascii_letters(w) for w in re.split(r'[\s-]+', last_raw)]
    candidates = {_ascii_letters(last_raw)} | {w for w in last_words if len(w) >= 3}
    if len(first) >= 2 and letters == first:
        return True
    for last in sorted((c for c in candidates if len(c) >= 2), key=len, reverse=True):
        for n in range(len(last), min(len(last), 5) - 1, -1):
            idx = letters.find(last[:n])
            if idx < 0:
                continue
            rest = letters[:idx] + letters[idx + n:]
            if not rest or (first and (rest == first or rest[0] == first[0]
                                       or rest[-1] == first[0])):
                return True
    return False


def organic_email_backfill(stem: str, email: str, dry_run: bool,
                           is_personal: bool,
                           org_domains: frozenset[str] = frozenset()) -> bool:
    """If the existing People file `stem.md` has empty Email-Work / Email-
    Personal that corresponds to this email's category, write it. Returns
    True if a change was made.

    The match that brings us here is by NAME, and an invite's display name is
    whatever its sender typed. So an address is written only when its domain
    is one of the user's org domains or a domain already on this note, and
    never when it is a shared free-mail domain (PERSONAL_DOMAINS);
    otherwise "Pat Quinn <pat@attacker.example>" would plant the attacker's
    address on the real Pat Quinn, and every later invite from it would
    email-match to that note. And the local part must plausibly be this
    person's (local_part_matches_name): a vouched domain alone let
    "Pat Quinn <frontdesk@org.example>" bind the front desk to Pat."""
    target_field = 'Email-Personal' if is_personal else 'Email-Work'
    path = PEOPLE_DIR / f'{stem}.md'
    if not path.exists():
        return False
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return False
    fm, _ = split_frontmatter(text)
    if not fm:
        return False
    fm_end = 3 + len(fm)          # backfill only ever edits the frontmatter
    fm_match = _fm_field_re(target_field).search(text, 0, fm_end)
    if not fm_match:
        return False
    current = fm_match.group(1).strip()
    if current:
        return False  # already populated, never overwrite
    email = templater_guard.neutralize(_yaml_email(email) or '')
    if not email:
        return False
    note_domains = set()
    for key in PEOPLE_EMAIL_FIELDS:
        m = _fm_field_re(key).search(text, 0, fm_end)
        if m and _email_domain(m.group(1)):
            note_domains.add(_email_domain(m.group(1)))
    domain = _email_domain(email)
    # A shared free-mail domain identifies no one, whichever list it is in.
    vouched = (domain in org_domains or domain in note_domains)
    if domain in PERSONAL_DOMAINS or not vouched:
        log.info('  organic-backfill SKIPPED %s on %s.md: domain %s is free '
                 'mail, or neither an org domain nor already on the note',
                 target_field, stem, domain)
        return False
    if not local_part_matches_name(stem, email):
        log.info('  organic-backfill SKIPPED %s on %s.md: the address\'s '
                 'local part does not match the name', target_field, stem)
        return False
    new_line = f'{target_field}: {email}'
    new_text = (text[:fm_match.start()] + new_line +
                text[fm_match.end():])
    log.info('  organic-backfill %s=%s on %s.md',
             target_field, email, stem)
    if not dry_run:
        path.write_text(new_text, encoding='utf-8')
    return True


# A stub whose address the user's organisation does not vouch for (shared
# free mail, or a domain outside org_domains) carries this line. PeopleIndex
# does not index the address of a note carrying it, so an outsider's invite
# cannot make its address resolve to a person by email (finding 5277579);
# the note still matches by name. Promote the stub by deleting the line (or
# setting it true) once the address is known to be that person's.
EMAIL_UNVERIFIED_KEY = 'email_verified'


def stub_email_verified(email: str, org_domains: frozenset) -> bool:
    domain = _email_domain(email or '')
    return bool(domain) and domain in org_domains and domain not in PERSONAL_DOMAINS


def render_people_stub(canonical: str, contact: dict, attendee_display: str,
                       source_subsource: str, now_iso: str,
                       email_verified: bool = True) -> str:
    """Render the People stub markdown per Pre-Pop Spec §8.4."""
    email = (contact.get('email') or '').strip()
    is_personal = email.split('@', 1)[1].lower() in PERSONAL_DOMAINS \
        if '@' in email else False
    work_email = '' if is_personal else email
    pers_email = email if is_personal else ''

    title = contact.get('title') or ''
    org = contact.get('company') or ''
    phone = contact.get('phone') or ''

    aliases_set: list[str] = []
    if attendee_display:
        aliases_set.append(attendee_display)
    disp = contact.get('display_name')
    if disp and disp not in aliases_set:
        aliases_set.append(disp)
    aliases_set = [a for a in aliases_set if a and a != canonical]

    aliases_yaml = '\n'.join(f'  - {_yaml_quoted(a)}' for a in aliases_set)
    unverified_line = ('' if email_verified or not email
                       else f'{EMAIL_UNVERIFIED_KEY}: false\n')

    fm = f'''---
categories:
  - "[[Categories/People]]"
Title: {_yaml_scalar(title)}
Organization: {_yaml_scalar(org)}
Email-Personal: {_yaml_email(pers_email)}
Email-Work: {_yaml_email(work_email)}
Email-Work-2:
Email-Priority: false
Mobile Phone: {_yaml_scalar(phone)}
preferred_name:
aliases:
{aliases_yaml if aliases_set else ''}
classification: confidential
tags: []
created: {now_iso}
updated: {now_iso}
status: stub
source: meeting-prepopulate
source_subsource: {_yaml_scalar(source_subsource)}
{unverified_line}---


## Photo



## Notes



## Bio

> Stub created automatically by meeting-prepopulate ({_yaml_text(source_subsource)}). Bio pending — next People-bio pass will enrich.

## Meetings

![[Meetings.base#Person]]

## Referenced In

![[Notes.base#Person]]
'''
    return fm


# Frontmatter is written from handoff text: meeting subjects, attendee names,
# directory titles. All of it is authored by whoever sent the invite. The old
# writer quoted only on a few YAML metacharacters and escaped nothing, so a
# subject or display name containing `"` and a newline could close its string
# and add lines of its own -- `classification: public` among them, ABOVE the
# note's real `classification: confidential`. The export gate and RAG sync
# read the first classification line, so an outsider could relabel the
# confidential notes Rich later writes in that meeting. Adversarial review of
# the M-DASH fixes, 2026-09-25.
#
# One rule now: control characters (every line break included) collapse to a
# space, and anything that is not plainly safe is emitted as a JSON string,
# which is a valid YAML double-quoted scalar with every escape correct.
_YAML_CTRL_RE = re.compile(r'[\x00-\x1f\x7f\x85\u2028\u2029]+')
_YAML_PLAIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,()'/+-]*[A-Za-z0-9.)]|[A-Za-z0-9]")
_YAML_WORDS = frozenset({'true', 'false', 'yes', 'no', 'on', 'off', 'null', 'y', 'n', '~'})


def _yaml_text(s) -> str:
    """Untrusted text reduced to one line."""
    return _YAML_CTRL_RE.sub(' ', str(s or '')).strip()


def _yaml_quoted(s) -> str:
    """Always a double-quoted YAML scalar (for list items and links)."""
    return json.dumps(_yaml_text(s), ensure_ascii=False)


def _yaml_scalar(s) -> str:
    """A YAML value: plain when that is unambiguous, quoted otherwise."""
    s = _yaml_text(s)
    if not s:
        return ''
    if _YAML_PLAIN_RE.fullmatch(s) and s.lower() not in _YAML_WORDS \
            and not re.fullmatch(r'[-+.\d ]+', s):
        return s
    return json.dumps(s, ensure_ascii=False)


def _yaml_email(s) -> str:
    """An address, or nothing: never free text in an email field."""
    s = _yaml_text(s)
    return s if EMAIL_RE.fullmatch(s) else ''


def resolve_or_create_person(attendee: dict, contact_by_email: dict,
                             people_idx: PeopleIndex, now_iso: str,
                             dry_run: bool, counters: Counter,
                             ) -> tuple[str, str]:
    """Resolve an attendee to a People-file stem, creating a stub if needed.
    Returns (stem, status) where status ∈ {'email-match', 'name-match',
    'created', 'created-low-confidence'}."""
    email = (attendee.get('email') or '').lower()
    display = attendee.get('display_name')
    contact = contact_by_email.get(email, {}) if email else {}

    # Build canonical first (we may need it for name match)
    canonical, name_source = canonical_name(
        contact.get('given_name'),
        contact.get('surname'),
        display or contact.get('display_name'),
        email or '')
    # Trailing periods from middle initials (e.g., 'Last, First A.') would
    # otherwise produce filenames like 'Last, First A..md'. No existing
    # People file in the vault uses that pattern; strip the trailing dot.
    canonical = canonical.rstrip('.').rstrip()

    # Low-confidence stubs go to a quarantine subfolder so they don't
    # pollute the main People/ list. Wikilinks still resolve by filename.
    is_low_confidence = name_source in (
        'display-single', 'email-local-fallback', 'display-comma-malformed')
    target_dir = PEOPLE_UNRESOLVED_DIR if is_low_confidence else PEOPLE_DIR

    # Step 1: email-keyed match (§8.1 step 1)
    if email:
        stem = people_idx.lookup_by_email(email)
        if stem:
            counters['dedup-email-match'] += 1
            return stem, 'email-match'

    # Step 2: name-normalized match (§8.1 step 2)
    stem = people_idx.lookup_by_name(canonical)
    if stem:
        counters['dedup-name-match'] += 1
        # Organic email backfill on the matched file
        if email:
            is_personal = email.split('@', 1)[1] in PERSONAL_DOMAINS
            if organic_email_backfill(stem, email, dry_run, is_personal,
                                      people_idx.org_domains):
                counters['organic-email-backfill'] += 1
        return stem, 'name-match'

    # Step 3: create new stub (§8.1 step 3)
    canonical = _fit_path_limit(_safe_stem(canonical), target_dir)
    stem = canonical
    # Handle filename collision (different person with same canonical name).
    # Check both the target dir AND the alternate dir, since the same person
    # could plausibly have a high- and low-confidence stub from different
    # data sources across runs.
    def _stub_exists(candidate: str) -> bool:
        return ((PEOPLE_DIR / f'{candidate}.md').exists() or
                (PEOPLE_UNRESOLVED_DIR / f'{candidate}.md').exists())
    suffix = 2
    while _stub_exists(stem):
        stem = f'{canonical} {suffix}'
        suffix += 1
    path = target_dir / f'{stem}.md'
    # Defence in depth behind _safe_stem: refuse any stub whose resolved path
    # is not inside the directory it was meant for.
    if not path.resolve().is_relative_to(target_dir.resolve()):
        log.warning('  REFUSED stub outside %s: %r', target_dir, stem)
        counters['stub-refused-unsafe-path'] += 1
        return None, 'refused-unsafe-path'

    email_ok = stub_email_verified(email, people_idx.org_domains)
    content = render_people_stub(
        canonical, contact, display or '', name_source, now_iso,
        email_verified=email_ok)
    rel = 'People/_Unresolved' if is_low_confidence else 'People'
    log.info('  CREATE-STUB %s/%s.md  (source=%s)', rel, stem, name_source)
    if not dry_run:
        target_dir.mkdir(parents=True, exist_ok=True)
        try:
            path.write_text(templater_guard.neutralize(content), encoding='utf-8')
        except OSError as exc:
            # A stub that cannot be written is skipped, never raised: an
            # exception here withheld the handoff's ack, so the same invite
            # failed every later run. The meeting note still gets written.
            log.warning('  SKIPPED stub %s: %s', path.name, type(exc).__name__)
            counters['stub-write-failed'] += 1
            return None, 'stub-write-failed'
    # Always update in-memory index so subsequent attendees in the same
    # run don't re-create the same stub (matters in dry-run especially).
    if email and email_ok:
        people_idx.email_to_stem[email] = stem
    elif email:
        counters['stub-email-unverified'] += 1
    people_idx.name_to_stem[normalize_name_for_match(canonical)] = stem

    if is_low_confidence:
        counters['stub-created-low-confidence'] += 1
        return stem, 'created-low-confidence'
    counters['stub-created'] += 1
    return stem, 'created'


# ============================================================
# Meeting file rendering (Pre-Pop Spec §6, §7)
# ============================================================

def slugify_subject(subject: str) -> str:
    s = subject.lower()
    s = re.sub(r'[^a-z0-9]+', '-', s)
    s = s.strip('-')
    return s[:60] or 'meeting'


def meeting_filename(start: dt.datetime, meetings_dir: Path) -> Path:
    base = start.strftime(FILENAME_TIME_FMT)
    path = meetings_dir / f'{base}.md'
    suffix = 2
    while path.exists():
        path = meetings_dir / f'{base}-{suffix}.md'
        suffix += 1
    return path


STATE_DIR = SCRIPTS_DIR / '.state'
STATE_FILE = STATE_DIR / 'meeting_prepopulate_seen.json'

CONFIG_DIR = SCRIPTS_DIR / '.config'
CONFIG_FILE = CONFIG_DIR / 'meeting_prepopulate.json'


def load_config() -> dict:
    """Read the full config dict, or {} if missing/unreadable."""
    if not CONFIG_FILE.exists():
        return {}
    try:
        # utf-8-sig: the Windows installer wrote this with a byte-order mark,
        # which plain utf-8 keeps as U+FEFF and json.loads then rejects.
        return json.loads(CONFIG_FILE.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as e:     # JSONDecodeError, UnicodeDecodeError
        log.warning('config file unreadable, ignoring: %s (%s)',
                    CONFIG_FILE, e)
        return {}


def load_admin_emails() -> set[str]:
    """Load admin-assistant emails to demote to effectively-optional. These
    are people (admins, EAs) the user does not want appearing as required
    attendees on their meetings — they're scheduling on the user's behalf
    rather than being meeting participants. Lowercased on load.

    Config shape: {"admin_emails": ["assistant@example.com", ...]}
    """
    return {e.lower() for e in (load_config().get('admin_emails') or [])}


def _domain_list(value) -> list[str]:
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, list):
        return []
    return [d.strip().lower() for d in value
            if isinstance(d, str) and d.strip()]


def load_org_domains(user_email: str) -> frozenset[str]:
    """The user's own organisation's email domains, from local config only.

    Union of: the handoff user's own domain; `tenant_domains` in
    .config/meeting_prepopulate.json (for producers other than meeting_pull);
    and `tenant_domains` in .config/meeting_pull.json, which the installer
    (54-meeting-pull / install.ps1) already writes for the MCP producer.
    """
    domains = set(_domain_list(load_config().get('tenant_domains')))
    pull_cfg = CONFIG_FILE.parent / 'meeting_pull.json'   # i.e. CONFIG_DIR
    if pull_cfg.is_file():
        try:
            cfg = json.loads(pull_cfg.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as e:
            log.warning('config file unreadable, ignoring: %s (%s)',
                        pull_cfg, e)
        else:
            if isinstance(cfg, dict):
                domains.update(_domain_list(cfg.get('tenant_domains')))
    own = _email_domain(user_email or '')
    if own:
        domains.add(own)
    # A user on gmail.com (or a config listing outlook.com) must not make
    # every stranger's gmail address an "org" address.
    shared = domains & PERSONAL_DOMAINS
    if shared:
        log.info('org domains: ignoring shared free-mail domain(s) %s',
                 sorted(shared))
    return frozenset(domains - PERSONAL_DOMAINS)


DEFAULT_SKIP_SUBJECT_PREFIXES = ('fyi',)


def load_skip_subject_re() -> 're.Pattern | None':
    """Compile the informational-subject gate, or None if disabled.

    Some invites are calendar placeholders to be aware of rather than
    meetings to take notes in; the sender flags them in the subject line.
    Matching reuses the `PREFIX:` / `PREFIX -` shape Outlook users actually
    type, so "FYI: Budget Review" is gated and "FYI Roundtable" is not.

    Config shape: {"skip_subject_prefixes": ["fyi", "save the date"]}
    Omit the key for the default (["fyi"]); set it to [] to disable.
    """
    prefixes = load_config().get('skip_subject_prefixes')
    if prefixes is None:
        prefixes = list(DEFAULT_SKIP_SUBJECT_PREFIXES)
    cleaned = [str(p).strip().lower() for p in prefixes if str(p).strip()]
    if not cleaned:
        return None
    return re.compile(
        r'^\s*(%s)\s*[:\-]\s*' % '|'.join(re.escape(p) for p in cleaned),
        re.I)


def load_treat_start_as_utc() -> bool:
    """Workaround for a known producer bug (handoff contract pre-v0.5):
    the producer sends the UTC instant value in the `start` / `end` fields
    but stamps them with the user's local tz offset (e.g., `-04:00`)
    instead of `+00:00`. Result: every non-all-day meeting is 4 hours late.

    When this flag is true, the consumer reinterprets the numerical time
    as UTC and converts to the user's tz. Default false to stay backward-
    compatible once the producer is fixed.
    """
    return bool(load_config().get('treat_start_as_utc', False))


def normalize_event_time(iso_str: str, is_all_day: bool,
                         tz: ZoneInfo, treat_as_utc: bool) -> dt.datetime:
    """Parse an ISO datetime string from the handoff and return a tz-aware
    datetime in the user's local tz. Applies the UTC-relabel workaround
    when treat_as_utc is True AND the event is not all-day."""
    parsed = parse_iso(iso_str)
    if treat_as_utc and not is_all_day:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def strip_subject_prefixes(s: str) -> str:
    """Strip common Outlook prefixes ('FYI:', 'Save the Date:', etc.) from
    a meeting subject. Used for the Ad-hoc title field. Case-insensitive
    match, preserves original casing of the remaining text."""
    if not s:
        return s
    prev = None
    while prev != s:
        prev = s
        s = _SUBJECT_PREFIX_RE.sub('', s).lstrip()
    return s.strip()


def load_seen_state() -> dict[str, dict]:
    """Load the source_uid → {filename, generated_at} state. Empty on first
    run or if the file is missing/corrupt."""
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        log.warning('state file unreadable; treating as empty: %s',
                    STATE_FILE)
        return {}


def save_seen_state(state: dict[str, dict], dry_run: bool) -> None:
    if dry_run:
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True),
                          encoding='utf-8')


LEARNING_FILE = STATE_DIR / 'meeting_block_learning.json'


def load_learning() -> dict:
    """Load the subject-keyed learning store.

    Two maps, both keyed by block_key():

      suppress     -- subjects whose generated note the user deleted, so the
                      next occurrence is not generated again.
      participants -- subjects where the user filled in `people:` by hand, so
                      the next occurrence inherits them.

    This is how the pipeline absorbs a scheduling practice it cannot change:
    the identification cost is paid once per recurring subject rather than
    once per occurrence.
    """
    if not LEARNING_FILE.exists():
        return {'version': 1, 'suppress': {}, 'participants': {}, 'types': {}}
    try:
        d = json.loads(LEARNING_FILE.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        log.warning('learning store unreadable; starting empty: %s', LEARNING_FILE)
        return {'version': 1, 'suppress': {}, 'participants': {}, 'types': {}}
    d.setdefault('version', 1)
    d.setdefault('suppress', {})
    d.setdefault('participants', {})
    d.setdefault('types', {})
    return d


def save_learning(learned: dict, dry_run: bool) -> None:
    if dry_run:
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LEARNING_FILE.write_text(json.dumps(learned, indent=2, sort_keys=True) + '\n',
                             encoding='utf-8')


def read_note_people(path: 'Path') -> list[str] | None:
    """Return the `people:` wikilinks in a note's frontmatter.

    None means the note is unreadable or has no frontmatter; [] means the list
    is present but empty. Only the `people:` block is read -- a `group:` list
    directly above it must not bleed in, so scanning stops at the next key.
    """
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return None
    fm = re.match(r'^---\n(.*?)\n---', text, re.S)
    if not fm:
        return None
    out: list[str] = []
    in_people = False
    for line in fm.group(1).splitlines():
        if re.match(r'^people\s*:', line):
            in_people = True
            continue
        if in_people:
            item = re.match(r'^\s*-\s*"?\[\[(.+?)\]\]"?\s*$', line)
            if item:
                out.append('[[%s]]' % item.group(1))
                continue
            if re.match(r'^\S', line):    # next frontmatter key
                break
    return out


MEETING_TYPES = ('Individual', 'Group', 'Ad-hoc')


def read_note_type(path: 'Path') -> tuple[str | None, str | None]:
    """Return (type, group_stem) from a note's frontmatter.

    (None, None) when the note is unreadable or has no frontmatter. The group
    link is read alongside the type because they are one decision: correcting
    a note to `type: Group` without its `group:` roster produces a Group note
    that belongs to no group.
    """
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return None, None
    fm = re.match(r'^---\n(.*?)\n---', text, re.S)
    if not fm:
        return None, None
    body = fm.group(1)
    m = re.search(r'(?m)^type[ \t]*:[ \t]*(.+)$', body)
    mtype = m.group(1).strip().strip('"\'') if m else None
    group = None
    in_group = False
    for line in body.splitlines():
        if re.match(r'^group\s*:', line):
            in_group = True
            continue
        if in_group:
            item = re.match(r'^\s*-\s*"?\[\[(.+?)\]\]"?\s*$', line)
            if item:
                group = item.group(1)
                break
            if re.match(r'^\S', line):
                break
    return mtype, group


def apply_taught_type(mtype: str, group_stem: 'str | None',
                      taught: dict) -> 'tuple[str, str | None]':
    """Apply a learned type rule to the computed (type, group).

    The rule outranks the computed TYPE. Its group applies when it names
    one. A rule that says Group but names no group (the user changed
    `type:` without adding the `group:` link) must not erase a group the
    classifier matched on this run: that produced Group notes belonging
    to no group (2026-11-10 1300, University IT operations and planning
    council). Any other taught type carries no group.
    """
    new_type = taught['type']
    group = taught.get('group') or None
    if group is None and new_type == 'Group':
        group = group_stem
    return new_type, group


def harvest_type_corrections(seen_state: dict, learned: dict,
                             counters: 'Counter') -> None:
    """Adopt a hand-corrected `type:` for the subject that carries it.

    Separate from harvest_learning() because it applies to EVERY note this
    pipeline wrote, not only the flagged ones. The case it exists for has a
    person on it and so was never flagged: a recurring slot where the only
    invitees are the two people presenting. The attendee data is
    indistinguishable from a genuine 1:1 -- two required humans, one of them
    the user -- so classify() calls it Individual and no inference on the
    event could do better. The user knows it is a presentation; this is how
    they get to say so once instead of every week.

    Only a change AWAY from what was written counts, and only into the known
    vocabulary, so a typo in the frontmatter cannot become a standing rule.
    """
    for entry in seen_state.values():
        key = entry.get('block_key')
        written = entry.get('type')
        fname = entry.get('filename')
        # Entries from before subject-keyed learning have no block_key; they
        # cannot be attributed to a subject, so they teach nothing.
        if not key or not written or not fname:
            continue
        current, group = read_note_type(MEETINGS_DIR / fname)
        if current is None or current == written:
            continue
        if current not in MEETING_TYPES:
            log.warning('  ignoring unknown type %r in %s (expected one of %s)',
                        current, fname, ', '.join(MEETING_TYPES))
            continue
        prior = learned['types'].get(key) or {}
        if prior.get('type') == current and prior.get('group') == group:
            continue
        learned['types'][key] = {
            'subject': entry.get('subject') or key,
            'type': current,
            'group': group,
            'learned_at': entry.get('generated_at'),
        }
        log.info('  LEARNED type for %r: %s -> %s%s',
                 entry.get('subject') or key, written, current,
                 f' [[{group}]]' if group else '')
        counters['learned-type'] += 1


def harvest_learning(seen_state: dict, learned: dict, dry_run: bool,
                     counters: 'Counter') -> None:
    """Turn the user's edits to flagged notes into durable rules.

    Only notes this pipeline flagged as low-confidence are inspected, and only
    two edits are meaningful:

      the note is gone      -> the user did not want it; suppress the subject
      `people:` was filled  -> adopt those people for the subject

    Keyed on the subject rather than the uid, because a recurring block gets a
    fresh uid every occurrence -- suppressing this instance's uid would teach
    nothing about next week's.
    """
    for entry in seen_state.values():
        if not entry.get('low_confidence'):
            continue
        # The pipeline's own cancellation moves the note away; that is not
        # the user deleting it, and must not suppress the subject for good
        # (finding 5268417). A suppressed entry has already been learned.
        if entry.get('status') in ('cancelled', 'suppressed'):
            continue
        key = entry.get('block_key')
        if not key:
            continue
        subject = entry.get('subject') or key
        fname = entry.get('filename')
        if not fname:
            continue
        people = read_note_people(MEETINGS_DIR / fname)
        if people is None:
            if key not in learned['suppress']:
                learned['suppress'][key] = {
                    'subject': subject, 'learned_at': entry.get('generated_at'),
                    'reason': 'generated note was deleted',
                }
                log.info('  LEARNED suppress: %r (note removed)', subject)
                counters['learned-suppress'] += 1
            entry['status'] = 'suppressed'
        elif people:
            prior = (learned['participants'].get(key) or {}).get('people')
            if prior != people:
                learned['participants'][key] = {
                    'subject': subject, 'people': people,
                    'learned_at': entry.get('generated_at'),
                }
                log.info('  LEARNED participants for %r: %s', subject, ', '.join(people))
                counters['learned-participants'] += 1
    harvest_type_corrections(seen_state, learned, counters)
    save_learning(learned, dry_run)


def build_people_wikilinks(attendees: list[dict],
                           contact_by_email: dict,
                           people_idx: PeopleIndex,
                           now_iso: str, dry_run: bool,
                           counters: Counter,
                           user_email: str,
                           admin_emails: set[str],
                           include_optional: bool = False,
                           ) -> list[str]:
    """Return list of required-attendee wikilinks for the meeting's
    `people:` frontmatter list. Optional attendees and configured admin-
    assistant emails are excluded entirely (Pre-Pop Spec §5.5).

    `include_optional` must be passed the same value classify() used, or the
    note's `type:` and its `people:` list disagree -- an Ad-hoc meeting
    listing a single person is exactly the bug this pair of call sites
    caused before the two filters were kept in step."""
    required: list[str] = []
    seen: set[str] = set()
    for a in attendees:
        if a.get('is_resource'):
            continue
        if a.get('response_status') == 'declined':
            continue
        if a.get('is_optional') and not include_optional:
            continue
        email = (a.get('email') or '').lower()
        if not email or email == user_email:
            continue
        if email in admin_emails:
            counters['attendee-admin-demoted'] += 1
            continue
        if is_group_mailbox(email, a.get('display_name')):
            continue

        stem, _status = resolve_or_create_person(
            a, contact_by_email, people_idx, now_iso, dry_run, counters)
        if stem is None:          # refused: unsafe path, already logged
            continue
        link = f'[[{stem}]]'
        if link not in seen:
            required.append(link)
            seen.add(link)
    return required


def render_meeting_file(m: dict, mtype: str, group_stem: str | None,
                        required_people: list[str], now_iso: str,
                        needs_attendees: bool = False) -> str:
    """Compose the meeting Markdown file in the canonical minimal form
    (Pre-Pop Spec §7 revised 2026-05-15). Matches the shape of the three
    canonical examples in ~/Obsidian/Meetings/History/:

      - Individual: 2026-05-13 1500.md
      - Group:      2026-05-16 0900.md
      - Ad-hoc:     2026-05-08 0930.md

    Only the canonical frontmatter is written. Body is empty — user fills
    as they take notes. Tags are empty initially; the tagger pipeline
    populates them from body content later.
    """
    fm_lines = [
        '---',
        'categories:',
        '  - "[[Meetings]]"',
        f'type: {mtype}',
    ]
    if mtype == 'Ad-hoc':
        # Ad-hoc carries a descriptive title; strip Outlook prefixes
        # ("FYI:", "Save the Date:", etc.) to keep the title clean.
        subject = strip_subject_prefixes((m.get('subject') or '').strip())
        if subject:
            fm_lines.append(f'title: {_yaml_scalar(subject)}')
    if mtype == 'Group' and group_stem:
        fm_lines.append('group:')
        fm_lines.append(f'  - {_yaml_quoted(f"[[{group_stem}]]")}')
    fm_lines.append('people:')
    for p in required_people:
        fm_lines.append(f'  - {_yaml_quoted(p)}')
    if needs_attendees:
        # The one thing the pipeline could not work out, surfaced in the vault
        # so it is reviewable at a glance. Filling in `people:` here is what
        # teaches harvest_learning() the answer for every later occurrence.
        fm_lines.append('tags:')
        fm_lines.append('  - needs-attendees')
    else:
        fm_lines.append('tags: []')
    fm_lines.append('classification: confidential')
    fm_lines.append(f'created: {now_iso[:16]}')
    fm_lines.append(f'updated: {now_iso[:16]}')
    fm_lines.append('---')
    fm_lines.append('')
    return '\n'.join(fm_lines)


# ============================================================
# Series root (Pre-Pop Spec §10)
# ============================================================

def series_link_for(m: dict) -> str | None:
    if not m.get('is_recurring_instance'):
        return None
    slug = slugify_subject(m.get('subject') or 'series')
    return f'Meetings/Series/{slug}'


def ensure_series_root(m: dict, slug_path: str, required_people: list[str],
                       now_iso: str, dry_run: bool) -> None:
    """Lazy-create the series root at `Meetings/Series/<slug>.md`."""
    path = MEETINGS_DIR / f'{slug_path.replace("Meetings/", "")}.md'
    if path.exists():
        return
    subject = m.get('subject') or '(untitled series)'
    series_uid = m.get('series_uid') or ''
    recur_human = m.get('recurrence_human') or ''
    rrule = m.get('rrule_raw') or ''
    people_yaml = '\n'.join(f"  - {_yaml_quoted(p)}" for p in required_people)
    content = f'''---
categories:
  - '[[Meetings]]'
type: meeting-series
subject: {_yaml_scalar(subject)}
series_uid: {_yaml_scalar(series_uid)}
recurrence_human: {_yaml_scalar(recur_human)}
rrule_raw: {_yaml_scalar(rrule)}
people:
{people_yaml}
created_by: meeting-prepopulate
generated: {now_iso}
---

# {_yaml_text(subject)}

Recurrence: **{_yaml_text(recur_human)}**

## Standing Agenda

## Ongoing Threads

## Per-instance Notes

(Each instance under Meetings/YYYY-MM-DD HHMM.md links back here via `series_link:` in frontmatter.)
'''
    log.info('  CREATE-SERIES-ROOT %s', path.name)
    if not dry_run:
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(templater_guard.neutralize(content), encoding='utf-8')


# ============================================================
# Run summary
# ============================================================



def _split_frontmatter(text: str) -> tuple[str, str]:
    """Return (frontmatter_block_including_fences, body). ('', text) if none."""
    if text.startswith('---'):
        end = text.find('\n---', 3)
        if end != -1:
            fm_end = text.find('\n', end + 1)
            if fm_end == -1:
                fm_end = len(text) - 1
            return text[:fm_end + 1], text[fm_end + 1:]
    return '', text


def _fm_set_or_add(fm: str, key: str, value: str) -> str:
    """Set `key: value` inside a frontmatter block (fences included), adding it
    just before the closing '---' if the key is absent."""
    pat = re.compile(rf'(?m)^{re.escape(key)}\s*:.*$')
    line = f'{key}: {value}'
    if pat.search(fm):
        return pat.sub(line, fm, count=1)
    lines = fm.rstrip('\n').split('\n')
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip() == '---':
            lines.insert(i, line)
            break
    return '\n'.join(lines) + '\n'


# Fences for the reschedule banner injected into an existing meeting note.
# (Restored after the run-summary removal in 85740af swept these out while
# the reschedule machinery below still uses them — a NameError on the first
# rescheduled meeting. Pinned by test_meeting_prepopulate.py.)
RESCHEDULE_FENCE_START = '<!-- prepop:reschedule:start -->'
RESCHEDULE_FENCE_END = '<!-- prepop:reschedule:end -->'


def _reschedule_banner(old_slot: str, new_slot: str, now_iso: str) -> str:
    return (f'{RESCHEDULE_FENCE_START}\n'
            f'> [!warning] Rescheduled\n'
            f'> Moved from `{old_slot}` to `{new_slot}` '
            f'(updated {now_iso[:10]}).\n'
            f'{RESCHEDULE_FENCE_END}\n')


def _inject_banner(body: str, banner: str,
                   start: str = RESCHEDULE_FENCE_START,
                   end: str = RESCHEDULE_FENCE_END) -> str:
    """Replace an existing fence (reschedule by default) in body, else
    prepend a fresh one."""
    if start in body and end in body:
        pat = re.compile(
            re.escape(start) + r'.*?' + re.escape(end) + r'\n?', re.DOTALL)
        return pat.sub(banner, body, count=1)
    stripped = body.lstrip('\n')
    lead = body[:len(body) - len(stripped)]
    return f'{lead}{banner}\n{stripped}' if stripped else f'{lead}{banner}'


def _redirect_stub(new_slot: str, now_iso: str) -> str:
    return (
        '---\n'
        'categories:\n'
        '  - "[[Meetings]]"\n'
        'type: redirect\n'
        f'moved_to: "[[{new_slot}]]"\n'
        'classification: confidential\n'
        f'created: {now_iso[:16]}\n'
        f'updated: {now_iso[:16]}\n'
        '---\n'
        '\n'
        '> [!info] Rescheduled\n'
        f'> This meeting moved to [[{new_slot}]].\n'
    )


# Seen-state names every meeting note this pipeline owns, and a reschedule or
# a cancellation then reads, rewrites or DELETES the file it names. The state
# file lives inside the vault (Templates/Scripts/.state/), so it is exactly as
# trustworthy as a synced vault file, and a name like "../../anything" in it
# deleted or overwrote a file anywhere the user can write. The pipeline only
# ever writes names of one shape -- meeting_filename() below -- so that shape
# is the whole whitelist. Outsiders cannot reach this (the name is built from
# the start time, never the subject); M-DASH filed it low, CWE-22 x7.
_OWNED_NOTE_RE = re.compile(r'\d{4}-\d{2}-\d{2} \d{4}(?:-\d+)?')


def _owned_note_path(stem_or_name: str) -> Path | None:
    """MEETINGS_DIR/<name>.md if `name` is one this pipeline could have
    written, else None (and a warning)."""
    stem = (stem_or_name or '')
    if stem.endswith('.md'):
        stem = stem[:-3]
    if not _OWNED_NOTE_RE.fullmatch(stem):
        if stem:
            log.warning('  seen-state names %r, not a pipeline-owned meeting '
                        'note; leaving it alone', stem_or_name)
        return None
    path = MEETINGS_DIR / f'{stem}.md'
    if path.is_symlink() or path.resolve().parent != MEETINGS_DIR.resolve():
        log.warning('  refusing %s: not a regular note inside Meetings/', path)
        return None
    return path


def apply_reschedule(prev: dict, start: dt.datetime, now_iso: str,
                     dry_run: bool, changes: list[str]) -> Path | None:
    """Move an owned meeting note to its new time slot, preserving the body and
    leaving a redirect stub at the old name. Returns the new path, or None if
    the old note is missing (caller should recreate it fresh)."""
    old_fname = prev.get('filename') or ''
    old_path = _owned_note_path(old_fname)
    old_slot = old_path.name[:-3] if old_path else ''
    if not old_path or not old_path.exists():
        return None
    try:
        text = old_path.read_text(encoding='utf-8')
    except OSError:
        return None

    new_path = meeting_filename(start, MEETINGS_DIR)
    new_slot = new_path.name[:-3]

    untouched = _note_untouched(prev, text)
    fm, body = _split_frontmatter(text)
    if fm:
        fm = _fm_set_or_add(fm, 'updated', now_iso[:16])
        fm = _fm_set_or_add(fm, 'rescheduled_from', old_slot)
    body = _inject_banner(body, _reschedule_banner(old_slot, new_slot, now_iso))
    moved = fm + body
    # The moved note is still the pipeline's own text only if the old one was.
    if untouched:
        prev['body_sha256'] = _body_digest(moved)
    else:
        prev.pop('body_sha256', None)

    log.info('  RESCHEDULED %s -> %s', old_slot, new_slot)
    changes.append(f'RESCHEDULED `{old_slot}` -> `{new_slot}`')
    if not dry_run:
        MEETINGS_DIR.mkdir(parents=True, exist_ok=True)
        new_path.write_text(moved, encoding='utf-8')
        old_path.write_text(_redirect_stub(new_slot, now_iso),
                            encoding='utf-8')
    return new_path


def _body_digest(text: str) -> str:
    """SHA-256 of a note's body, frontmatter excluded: Obsidian rewrites the
    frontmatter of a note changed outside it, so only the body says whether
    the user wrote anything."""
    body = _split_frontmatter(text.replace('\r\n', '\n'))[1]
    return hashlib.sha256(body.strip().encode('utf-8')).hexdigest()


def _note_untouched(prev: dict, text: str) -> bool:
    """True if the note's body is still exactly what this pipeline wrote.

    Seen-state records the body digest of every write. An entry from before
    that has none; render_meeting_file() always writes an empty body, so for
    those an empty body is the pipeline's and anything else is the user's.
    """
    recorded = prev.get('body_sha256')
    if recorded:
        return _body_digest(text) == recorded
    return not _split_frontmatter(text.replace('\r\n', '\n'))[1].strip()


CANCEL_FENCE_START = '<!-- prepop:cancelled:start -->'
CANCEL_FENCE_END = '<!-- prepop:cancelled:end -->'
_CANCEL_TEXT = {
    'cancelled': 'The organizer cancelled this meeting.',
    'declined': 'You declined this meeting.',
}


def _cancel_banner(reason: str, now_iso: str) -> str:
    # Fixed text only: nothing from the invite reaches the banner.
    what = _CANCEL_TEXT.get(reason, _CANCEL_TEXT['cancelled'])
    return (f'{CANCEL_FENCE_START}\n'
            f'> [!warning] {reason.capitalize()}\n'
            f'> {what} Kept because this note has your edits '
            f'(noted {now_iso[:10]}); delete it yourself if you no longer '
            f'need it.\n'
            f'{CANCEL_FENCE_END}\n')


def _vault_trash() -> Path:
    """Obsidian's own trash folder: `.trash` beside Meetings/ (the vault root)."""
    return MEETINGS_DIR.parent / '.trash'


def _move_to_trash(p: Path) -> Path | None:
    """Move `p` into the vault's .trash/, never overwriting a file already
    there. Returns the new path, or None if the trash is unusable."""
    trash = _vault_trash()
    if security_common.is_link(trash) or (trash.exists() and not trash.is_dir()):
        log.warning('  refusing %s as the trash folder: not a real directory', trash)
        return None
    trash.mkdir(parents=True, exist_ok=True)
    dest = trash / p.name
    n = 1
    while dest.exists() or security_common.is_link(dest):
        dest = trash / f'{p.stem} {n}{p.suffix}'
        n += 1
    shutil.move(str(p), str(dest))
    return dest


def delete_cancelled(prev: dict, reason: str, dry_run: bool,
                     changes: list[str], now_iso: str | None = None) -> str:
    """Retire an owned meeting note that has been cancelled/declined, plus any
    redirect stub left over from a prior reschedule. Returns what was done:
    'trashed', 'kept', or 'missing'.

    Nothing is unlinked (finding 5277583): an organizer's cancellation is not
    the user's decision, and Obsidian's File Recovery does not see external
    deletes. A note whose body is still the pipeline's own goes to the vault
    .trash/; one the user wrote in stays where it is, marked with a
    `status:` line and a banner.
    """
    now_iso = now_iso or dt.datetime.now().astimezone().isoformat(timespec='seconds')
    fname = prev.get('filename') or ''
    p = _owned_note_path(fname)
    action = 'missing'
    if p and p.exists():
        try:
            text = p.read_text(encoding='utf-8')
        except OSError:
            text = None
        action = 'kept'
        if text is not None and _note_untouched(prev, text):
            if dry_run or _move_to_trash(p) is not None:
                log.info('  CANCELLED (%s) -> TRASH %s', reason, p.name)
                changes.append(f'CANCELLED ({reason}) -> moved `{p.name}` to .trash')
                action = 'trashed'
        if action == 'kept' and text is None:
            log.warning('  CANCELLED (%s): %s unreadable, left alone', reason, p.name)
        elif action == 'kept':
            log.info('  CANCELLED (%s) -> KEEP %s (has user edits)', reason, p.name)
            changes.append(f'CANCELLED ({reason}) -> kept `{p.name}` (has your edits)')
            fm, body = _split_frontmatter(text)
            if fm:
                fm = _fm_set_or_add(fm, 'status', reason)
                fm = _fm_set_or_add(fm, 'updated', now_iso[:16])
            body = _inject_banner(body, _cancel_banner(reason, now_iso),
                                  CANCEL_FENCE_START, CANCEL_FENCE_END)
            if not dry_run:
                p.write_text(fm + body, encoding='utf-8')
    orig = prev.get('rescheduled_from')
    if orig:
        stub = _owned_note_path(orig)
        if stub and stub.exists():
            try:
                if 'type: redirect' in stub.read_text(encoding='utf-8'):
                    log.info('  CANCELLED -> trash redirect stub %s.md', orig)
                    if not dry_run:
                        _move_to_trash(stub)
            except OSError:
                pass
    return action


def restore_uncancelled(prev: dict, now_iso: str, dry_run: bool,
                        changes: list[str]) -> bool:
    """A meeting cancelled earlier is live again. If its note was kept (it
    had the user's edits), take the banner and `status:` back out and resume
    tracking it; returns False when there is no kept note to restore."""
    if prev.get('cancel_action') != 'kept':
        return False
    p = _owned_note_path(prev.get('filename') or '')
    if not p or not p.exists():
        return False
    try:
        text = p.read_text(encoding='utf-8')
    except OSError:
        return False
    fm, body = _split_frontmatter(text)
    if fm:
        fm = re.sub(r'(?m)^status: (?:cancelled|declined)\n', '', fm, count=1)
        fm = _fm_set_or_add(fm, 'updated', now_iso[:16])
    pat = re.compile(re.escape(CANCEL_FENCE_START) + r'.*?' +
                     re.escape(CANCEL_FENCE_END) + r'\n?\n?', re.DOTALL)
    body = pat.sub('', body, count=1)
    log.info('  UN-CANCELLED -> restore %s', p.name)
    changes.append(f'UN-CANCELLED -> restored `{p.name}`')
    if not dry_run:
        p.write_text(fm + body, encoding='utf-8')
    return True


def _is_cancelled(m: dict) -> tuple[bool, str]:
    """Return (cancelled, reason). A meeting counts as cancelled for an
    already-created note if the calendar source marks it cancelled or the user has declined it."""
    if m.get('is_cancelled'):
        return True, 'cancelled'
    if m.get('my_response_status') == 'declined':
        return True, 'declined'
    return False, ''


# ============================================================
# Main
# ============================================================

MAX_ATTENDEES = 250


def _meeting_shape_problem(m) -> str | None:
    """Why a handoff meeting cannot be processed, or None if it can."""
    if not isinstance(m, dict):
        return f'not an object ({type(m).__name__})'
    for key in ('uid', 'subject', 'start', 'end'):
        if m.get(key) is not None and not isinstance(m[key], str):
            return f'`{key}` is {type(m[key]).__name__}, not a string'
    att = m.get('attendees')
    if att is not None and (not isinstance(att, list)
                            or not all(isinstance(a, dict) for a in att)):
        return '`attendees` is not a list of objects'
    return None


def process_handoff(record: 'hs.HandoffRecord', source: 'hs.HandoffSource',
                    dry_run: bool, no_move: bool) -> int:
    # Integrity (SHA-256), producer signature, and schema were already verified
    # by source.load(); we operate on the validated payload here. The source
    # also owns acknowledgement (drop: move-to-processed; MCP: server ack).
    payload = record.payload
    handoff_name = record.id

    tz_name = payload.get('user', {}).get('timezone', DEFAULT_TZ)
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo(DEFAULT_TZ)
    now = dt.datetime.now(tz=tz)
    now_iso = now.isoformat(timespec='seconds')

    user_email = (payload.get('user', {}).get('email') or '').lower()
    contact_by_email = {c['email'].lower(): c
                        for c in payload.get('contacts') or []
                        if isinstance(c, dict) and isinstance(c.get('email'), str)
                        and c['email']}

    people_idx = PeopleIndex()
    people_idx.load()
    people_idx.org_domains = load_org_domains(user_email)
    groups_idx = GroupsIndex(people_idx)
    groups_idx.load()
    admin_emails = load_admin_emails()
    if admin_emails:
        log.info('Admin-demote list: %s', sorted(admin_emails))
    skip_subject_re = load_skip_subject_re()
    if skip_subject_re:
        log.info('Informational-subject gate active: %s',
                 skip_subject_re.pattern)
    treat_as_utc = load_treat_start_as_utc()
    if treat_as_utc:
        log.info('treat_start_as_utc=True — reinterpreting non-all-day '
                 'start/end times as UTC then converting to user tz '
                 '(producer-bug workaround, pre-Handoff-Contract-v0.5)')

    seen_state = load_seen_state()
    counters: Counter = Counter()
    errors: list[str] = []
    changes: list[str] = []

    # Absorb whatever the user taught us by editing last run's flagged notes
    # before deciding anything about this run's events.
    learned = load_learning()
    harvest_learning(seen_state, learned, dry_run, counters)
    if learned['suppress'] or learned['participants'] or learned['types']:
        log.info('Learned rules: %d suppressed subject(s), %d with '
                 'participants, %d with a corrected type',
                 len(learned['suppress']), len(learned['participants']),
                 len(learned['types']))

    for m in payload.get('meetings') or []:
        # A malformed meeting is skipped and counted, never retried: it will
        # not become well-formed on the next run, and treating it as an error
        # withheld the ack for the whole handoff forever.
        bad = _meeting_shape_problem(m)
        if bad:
            log.warning('  SKIP malformed meeting: %s', bad)
            counters['meeting-invalid'] += 1
            continue
        uid = m.get('uid') or ''
        prev = seen_state.get(uid) if uid else None
        cancelled, cancel_reason = _is_cancelled(m)

        try:
            # --- Tombstone: a note we previously deleted on cancellation ---
            if prev and prev.get('status') == 'cancelled':
                if cancelled:
                    continue                 # still cancelled, nothing to do
                if restore_uncancelled(prev, now_iso, dry_run, changes):
                    prev['status'] = 'active'
                    prev.pop('cancel_action', None)
                    prev['updated'] = now_iso
                    counters['uncancelled-restored'] += 1
                    continue
                prev = None                  # un-cancelled -> recreate fresh

            # --- Owned, live note: handle cancellation / reschedule ---
            if prev:
                if cancelled:
                    action = delete_cancelled(prev, cancel_reason, dry_run,
                                              changes, now_iso)
                    prev['status'] = 'cancelled'
                    prev['cancel_action'] = action
                    prev['updated'] = now_iso
                    counters[f'cancelled-{cancel_reason}-{action}'] += 1
                    continue

                try:
                    start = normalize_event_time(
                        m['start'], bool(m.get('is_all_day')),
                        tz, treat_as_utc)
                except (KeyError, ValueError, TypeError):
                    counters['re-run-same-uid-skipped'] += 1
                    continue

                new_slot = start.strftime(FILENAME_TIME_FMT)
                old_slot = prev.get('slot')
                if not old_slot:
                    # Pre-existing state entry from before slot tracking: record
                    # the slot now (no move) so future runs can detect changes.
                    prev['slot'] = new_slot
                    prev['start'] = start.isoformat(timespec='seconds')
                    prev.setdefault('status', 'active')
                    counters['state-backfilled'] += 1
                    continue
                if new_slot == old_slot:
                    counters['re-run-same-uid-skipped'] += 1
                    continue

                # Time changed -> move the note (preserve body, leave a stub).
                new_path = apply_reschedule(
                    prev, start, now_iso, dry_run, changes)
                if new_path is None:
                    prev = None              # old note gone -> recreate fresh
                else:
                    prev['filename'] = new_path.name
                    prev['slot'] = new_slot
                    prev['start'] = start.isoformat(timespec='seconds')
                    prev['updated'] = now_iso
                    counters['rescheduled-moved'] += 1
                    continue

            # --- New meeting (or recreate after un-cancel / vanished note) ---
            skip = should_skip_meeting(m, now, tz, treat_as_utc,
                                       skip_subject_re, learned)
            if skip:
                counters[f'skipped-{skip}'] += 1
                log.info('SKIP (%s): uid=%s', skip, uid[:24])
                continue

            start = normalize_event_time(
                m['start'], bool(m.get('is_all_day')), tz, treat_as_utc)

            mtype, group_stem, n_others = classify(
                m, user_email, groups_idx, contact_by_email, admin_emails)

            # Resolve attendees -> stubs / wikilinks (required only;
            # optional and admin-demoted attendees excluded)
            attendees = m.get('attendees') or []
            if len(attendees) > MAX_ATTENDEES:
                # One invite could otherwise write thousands of People stubs
                # into the synced vault, and every later run rescans them.
                log.warning('  %d attendees; resolving the first %d only',
                            len(attendees), MAX_ATTENDEES)
                counters['attendees-truncated'] += 1
                attendees = attendees[:MAX_ATTENDEES]
            required = build_people_wikilinks(
                attendees, contact_by_email, people_idx,
                now_iso, dry_run, counters, user_email, admin_emails,
                count_optional_as_participants(m))

            # The calendar object names nobody. Either it is a block we chose
            # to keep, or a working session booked without invitations. Adopt
            # whatever this subject taught us previously; failing that, flag
            # it rather than guessing -- an inferred [[Person]] link would
            # propagate into the follow-up scanner and the People graph.
            bkey = block_key(m.get('subject') or '')
            needs_attendees = False
            if not required:
                inherited = (learned['participants'].get(bkey) or {}).get('people') or []
                if inherited:
                    required = list(inherited)
                    counters['participants-inherited'] += 1
                else:
                    needs_attendees = True
                    counters['flagged-needs-attendees'] += 1
                # Ad-hoc is the only type carrying a title, and a note with
                # neither people nor a title says nothing about what it is.
                mtype, group_stem = 'Ad-hoc', None

            # A type the user corrected by hand outranks everything computed
            # above, including the zero-participant override: they have seen
            # the meeting and the classifier has only seen the invite.
            taught = learned['types'].get(bkey)
            if taught and taught.get('type') in MEETING_TYPES:
                if taught['type'] != mtype:
                    counters['type-from-learned'] += 1
                mtype, group_stem = apply_taught_type(
                    mtype, group_stem, taught)
            if mtype == 'Group' and group_stem:
                counters['group-matched'] += 1

            # Meeting file path
            path = meeting_filename(start, MEETINGS_DIR)
            content = render_meeting_file(
                m, mtype, group_stem, required, now_iso, needs_attendees)

            log.info('  WRITE-MEETING %s  (type=%s%s, n_others=%d%s)',
                     path.name, mtype,
                     f', group=[[{group_stem}]]' if group_stem else '',
                     n_others,
                     ', NEEDS-ATTENDEES' if needs_attendees else '')
            written = templater_guard.neutralize(content)
            if not dry_run:
                MEETINGS_DIR.mkdir(parents=True, exist_ok=True)
                path.write_text(written, encoding='utf-8')
            counters['meeting-file-written'] += 1

            if uid:
                seen_state[uid] = {
                    'filename': path.name,
                    'slot': start.strftime(FILENAME_TIME_FMT),
                    'start': start.isoformat(timespec='seconds'),
                    'generated_at': now_iso,
                    'type': mtype,
                    'group': group_stem,
                    'status': 'active',
                    # harvest_learning() reads these back next run. The subject
                    # is stored because a suppressed event stops appearing in
                    # the handoff, so it could not be recovered later.
                    'low_confidence': needs_attendees,
                    'block_key': bkey,
                    'subject': m.get('subject') or '',
                    # What a cancellation compares against to tell the
                    # pipeline's text from the user's (finding 5277583).
                    'body_sha256': _body_digest(written),
                }
        except Exception as e:  # noqa: BLE001
            msg = f'Error processing meeting uid={(m.get("uid") or "")[:24]}: {e}'
            log.exception(msg)
            errors.append(msg)
            counters['meeting-error'] += 1

    save_seen_state(seen_state, dry_run)
    # Producer notes used to reach the operator only through a run-summary
    # note written into the vault. That note duplicated the counts, reschedules
    # and errors already logged here, was never linked or read, and accumulated
    # without bound — so it was removed. These notes were the one thing it
    # carried that the log did not, so they are logged instead.
    for _n in (payload.get('notes') or []):
        log.info('Producer note [%s]: %s',
                 _n.get('level', 'info').upper(), _n.get('text', ''))
    if not no_move and not errors:
        source.ack(record.handle, dry_run)

    log.info('Handoff complete: %s', handoff_name)
    log.info('Counts: %s', dict(counters))
    return 0 if not errors else 2


# ============================================================
# Handoff source selection (pluggable transport)
# ============================================================

def select_handoff_source() -> 'hs.HandoffSource':
    """Pick the transport from MEETING_PREPOP_SOURCE (default 'drop'):
      drop : generic signed-drop folder (meeting_pull.py / relay / SFTP /
             manual import)
      mcp  : tenant MCP server (stub until the endpoint is wired)
    Signing: set HANDOFF_HMAC_KEY[_FILE] to verify producer authenticity;
    HANDOFF_REQUIRE_SIGNATURE=1 makes a missing/invalid signature fatal."""
    mode = os.environ.get('MEETING_PREPOP_SOURCE', 'drop').strip().lower()
    hmac_key = hs.load_hmac_key()
    require_sig = os.environ.get(
        'HANDOFF_REQUIRE_SIGNATURE', '').strip().lower() in ('1', 'true', 'yes')

    if mode in ('', 'drop', 'folder'):
        # Auto-create: an empty folder discovers as "no handoffs" (exit 0), same as before
        # any producer has ever run, rather than DropFolderSource.discover()
        # raising because the folder doesn't exist yet.
        HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
        return hs.DropFolderSource(HANDOFF_DIR, hmac_key=hmac_key,
                                   require_signature=require_sig)
    if mode == 'mcp':
        endpoint = os.environ.get('HANDOFF_MCP_ENDPOINT', '')
        token = os.environ.get('HANDOFF_MCP_TOKEN', '')
        return hs.MCPSource(endpoint, token, hmac_key=hmac_key,
                            require_signature=True)
    raise hs.HandoffError(f'unknown MEETING_PREPOP_SOURCE={mode!r}')


def refresh_unmatched_digest(dry_run: bool) -> None:
    """Regenerate the unmatched-subject digest after a run.

    A subject that no Groups/ entry claims produces an Ad-hoc note, and an
    Ad-hoc note that recurs weekly is a group nobody has declared yet. Left
    alone that just accumulates silently -- which is how a year of
    "AI bootcamp for Leadership Planning Meeting" ended up unattached. The
    digest surfaces those so the fix is a one-line `aliases:` edit.

    Run out-of-process on purpose: the digest is a reporting nicety and must
    never be able to fail, hang, or raise its way into the ingestion path
    that writes the meeting notes. It runs on this process's own interpreter:
    a hardcoded /usr/bin/python3 failed every run on Windows ([WinError 2],
    2026-10-11), and on macOS it is the interpreter the agent already uses.
    """
    if dry_run:
        log.info('Digest refresh skipped (dry run).')
        return
    script = SCRIPTS_DIR / 'meeting_group_backfill.py'
    if not script.is_file():
        log.debug('Digest script not present: %s', script)
        return
    try:
        proc = subprocess.run(
            [sys.executable, str(script), '--digest', '--apply'],
            capture_output=True, text=True, timeout=120)
        if proc.returncode == 0:
            log.info('Digest refreshed: %s',
                     (proc.stdout or '').strip().splitlines()[-1:] or '')
        else:
            log.warning('Digest refresh rc=%d: %s', proc.returncode,
                        (proc.stderr or '').strip()[:400])
    except subprocess.TimeoutExpired:
        log.warning('Digest refresh timed out; skipped.')
    except Exception as e:  # noqa: BLE001
        log.warning('Digest refresh failed: %s', e)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true',
                    help="Don't write any files; report what would happen.")
    ap.add_argument('--handoff', type=Path, default=None,
                    help='Process a specific .ready sentinel (otherwise '
                         'scan the handoff-drop folder).')
    ap.add_argument('--no-move', action='store_true',
                    help="Don't move processed handoffs to _processed/.")
    ap.add_argument('--verbose', action='store_true',
                    help='DEBUG-level logging.')
    args = ap.parse_args()

    setup_logging(args.verbose, args.dry_run)

    _lock = acquire_lock()  # noqa: F841  hold for run lifetime

    try:
        source = select_handoff_source()
    except hs.HandoffError as e:
        log.error('%s', e)
        return 1
    log.info('Handoff source: %s', source.describe())

    if args.handoff:
        handles = [args.handoff]
    else:
        try:
            handles = source.discover()
        except hs.HandoffError as e:
            log.error('Handoff discovery failed: %s', e)
            return 1

    if not handles:
        log.info('No handoffs to process.')
        return 0

    rc = 0
    for h in handles:
        try:
            record = source.load(h)
        except hs.HandoffError as e:
            log.error('Skipping handoff: %s', e)
            rc = max(rc, 1)
            continue
        ec = process_handoff(record, source, args.dry_run, args.no_move)
        rc = max(rc, ec)

    refresh_unmatched_digest(args.dry_run)

    log.info('---- run end (rc=%d) ----', rc)
    return rc


if __name__ == '__main__':
    sys.exit(main())
