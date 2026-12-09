#!/usr/bin/env python3
"""
obsidian-rag-sync.py

Syncs an Obsidian vault to an Open WebUI "Knowledge" collection.

State (path -> hash + Open WebUI file_id) is kept at
~/.local/share/obsidian-rag-sync/state.json so re-runs only push
new/modified/deleted files, not the whole vault every time.

------------------------------------------------------------
SAFETY GUARDRAILS
------------------------------------------------------------
Bulk destructive operations are gated:

  1. Pre-mutation backup. Before each real run, state.json is copied to
     state.bak.YYYYMMDD-HHMMSS.json (last STATE_BACKUP_KEEP retained).

  2. Deletion ceiling. A run that would delete more than
     max(MAX_DELETIONS_ABS, MAX_DELETIONS_PCT * indexed_corpus_size) files
     refuses to proceed without --allow-bulk-delete.

  3. Insanity check. If a run would delete more files than it leaves
     untouched, refuse regardless of flags — that pattern is almost
     always a logic bug, not a real intent.

------------------------------------------------------------
THIN-CONTENT FILTERING
------------------------------------------------------------
Files whose extractable body text falls below MIN_BODY_CHARS are skipped on
*new add* (they're typically Obsidian template/placeholder notes with no
prose). Files already in the collection are NEVER removed just because they
fell below the threshold — only true filesystem deletions remove from the
collection.

A note over the shared 1 MiB read cap (classification_tier.MAX_NOTE_BYTES) is
never read or uploaded: it is excluded like a blocked tier, logged, and
deindexed if an earlier, smaller version was indexed.

------------------------------------------------------------
CLASSIFICATION GATING (optional — degrades gracefully if unused)
------------------------------------------------------------
If you tag notes with a `classification` frontmatter property (your own
convention — see e.g. Knowledge/Data Classification.md if you keep one),
this sync excludes any file whose classification is in
EXCLUDED_CLASSIFICATIONS from the local Open WebUI index. A previously-
indexed file that is later elevated to a blocked tier is deindexed on
the next sync — logged as DEINDEXED (classification) to distinguish from
true filesystem deletions.

Default policy: only `restricted` is blocked. A middle tier such as
`confidential` (board materials, vendor negotiations, personnel matters —
whatever your own scheme calls sensitive-but-authorized) is still allowed
into the local RAG by default, because the user is already cleared to view
it and the RAG is a single-user index on the user's own authorized
hardware. `restricted` is blocked because that tier is meant for
PHI/PII/credentials/regulated data, where mere presence in an LLM context
can carry compliance implications (e.g. HIPAA/GLBA) even for an authorized
user. Adjust INDEXABLE_CLASSIFICATIONS / EXCLUDED_CLASSIFICATIONS below to
match your own scheme.

If you don't use a `classification` property at all, every file simply
falls back to the default (`internal-use-only`) and is indexable — this
section is inert until you opt in. Unknown classification values fail
secure: they are blocked from indexing and a warning is logged so you can
fix the typo.

------------------------------------------------------------
QUARANTINE
------------------------------------------------------------
After MAX_FAILURES consecutive failures on the same file hash, a file is
quarantined until its content actually changes. --reset-quarantine clears it.

------------------------------------------------------------
RUN REPORTS
------------------------------------------------------------
Each run writes a human-readable status report into the vault at
Creations/RAG-Sync-YYYY-MM-DD_HHMMSS.md — scan counts, the new/modified/
deleted/deindexed diff, warnings, and any failures. A run that dies before
it starts (no API key, Key Vault unreachable off VPN, embedding backend down)
still writes a FAIL report with a "Startup failure" section, so the last
PASS never stays newest. Report filenames use
REPORT_FILENAME_PREFIX, which is also in EXCLUDE_FILENAME_PREFIXES so a
report never gets indexed back into its own collection on the next run.
A report carries `classification:` -- the highest tier among the paths it
lists, `restricted` for a listed path of unknown tier -- because the list of
deindexed notes is itself an index of the vault's most sensitive ones.

One run at a time: a second, overlapping run (a dashboard "sync now" during
the nightly job) finds the script_lock held, logs it and exits 0.

------------------------------------------------------------
CONFIGURATION
------------------------------------------------------------
Configuration via env vars:
    OBSIDIAN_VAULT          Path to vault root          (default: ~/Obsidian)
    OPEN_WEBUI_URL          Open WebUI base URL         (default: http://localhost:3000)
    OPEN_WEBUI_API_KEY      Required.
    OBSIDIAN_COLLECTION_ID  Required.

Env vars are also auto-loaded from ~/dev/secrets/.env when present, so launchd
agents and manual shell runs see the same configuration without sourcing the
file by hand. Edit the load_dotenv() path below if your secrets live elsewhere.

Usage:
    python3 obsidian-rag-sync.py
    python3 obsidian-rag-sync.py --dry-run
    python3 obsidian-rag-sync.py --reset-quarantine
    python3 obsidian-rag-sync.py --allow-bulk-delete    # explicit consent for large deletes

Requirements:
    requests, python-dotenv (in requirements.lock; the installer installs it
    hash-checked into the venv)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import classification_tier  # noqa: E402
import script_lock  # noqa: E402
import templater_guard  # noqa: E402
import output_sanitizer  # noqa: E402

try:
    from dotenv import load_dotenv
    # Load API keys from the canonical secrets file. Edit this path if your
    # secrets live elsewhere. If python-dotenv isn't installed, we silently
    # fall back to the existing os.environ — useful when the launchd plist
    # still supplies env vars directly.
    load_dotenv(Path.home() / "dev" / "secrets" / ".env")
except ImportError:
    pass

# ----- configuration -----

VAULT_PATH = Path(os.environ.get("OBSIDIAN_VAULT", str(Path.home() / "Obsidian"))).expanduser()
WEBUI_URL = os.environ.get("OPEN_WEBUI_URL", "http://localhost:3000").rstrip("/")
try:
    from secret_store import get_secret as _get_secret
    WEBUI_API_KEY = _get_secret("OPEN_WEBUI_API_KEY") or ""
except ImportError:  # keystore helper absent: env/.env only, as before
    WEBUI_API_KEY = os.environ.get("OPEN_WEBUI_API_KEY", "")
COLLECTION_ID = os.environ.get("OBSIDIAN_COLLECTION_ID", "")


def _state_dir() -> Path:
    """Runtime state dir: %LOCALAPPDATA% on Windows, ~/.local/share elsewhere."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "obsidian-rag-sync"
    return Path.home() / ".local" / "share" / "obsidian-rag-sync"


STATE_DIR = _state_dir()
STATE_FILE = STATE_DIR / "state.json"
LOG_FILE = STATE_DIR / "sync.log"

EXCLUDE_DIRS = {
    ".obsidian",
    ".trash",
    "Templates",
    "Excalidraw",
    "VoiceInbox",
    "Z_attachments",
}

# Files whose name starts with any of these prefixes are skipped by scan_vault.
# Used to exclude this script's own per-run reports (see write_run_report) so
# they don't self-index back into the knowledge collection on subsequent runs.
EXCLUDE_FILENAME_PREFIXES = ("RAG-Sync-",)

# The template's own files, excluded at the vault ROOT only. The repo IS the
# vault, so a clone carries the template's documentation and installer next to
# the user's notes; indexing them put ~25 template docs into the knowledge
# collection. Root-only on purpose: a user's Knowledge/docs/ or a README.md
# inside a project folder is the user's content and stays indexed.
EXCLUDE_ROOT_DIRS = {"docs", "installers"}
EXCLUDE_ROOT_FILES = {"CLAUDE.md", "ONBOARDING.md", "README.md"}
EXCLUDE_ROOT_FILE_PREFIXES = ("LICENSE",)


def is_excluded_path(rel: Path) -> bool:
    """True when a vault-relative .md path is outside the index by location.

    EXCLUDE_DIRS matches a folder name at any depth, and so does any
    dot-folder (.obsidian, .trash, .pytest_cache, ...): tool state, never
    notes. EXCLUDE_ROOT_DIRS / EXCLUDE_ROOT_FILES match only at the root."""
    folders = rel.parts[:-1]
    if any(part in EXCLUDE_DIRS or part.startswith(".") for part in folders):
        return True
    # A note whose own name starts with a dot is hidden in Obsidian: never
    # one the user can see they are indexing (F37, review B4).
    if rel.name.startswith("."):
        return True
    if folders and folders[0] in EXCLUDE_ROOT_DIRS:
        return True
    if not folders and (rel.name in EXCLUDE_ROOT_FILES
                        or rel.name.startswith(EXCLUDE_ROOT_FILE_PREFIXES)):
        return True
    return rel.name.startswith(EXCLUDE_FILENAME_PREFIXES)

MIN_BODY_CHARS = 100
MAX_FAILURES = 3

# Pending purges retried per run, oldest first. Each costs up to two 60s
# requests before any normal work, so an outage that piled up hundreds must
# not turn every later run into hours of retries. The rest stay pending and
# are reported as errors until their turn comes.
MAX_PURGE_RETRIES_PER_RUN = 25

# Open WebUI 0.11.0 made upload processing asynchronous: POST /api/v1/files/
# returns as soon as the bytes land, with data.status == "pending", and text
# extraction happens on a background queue. How long to wait for that queue
# before giving up on a single file.
PROCESSING_TIMEOUT_SECONDS = 120
PROCESSING_POLL_SECONDS = 1.0

# Classification values that are SAFE to send to the local Open WebUI
# index. Anything outside this set (including unknown / typo'd values)
# is blocked at scan time. See the CLASSIFICATION GATING section above
# for the rationale: only `restricted` is excluded by default; `confidential`
# material is permitted because the local RAG is single-user and the
# user is already cleared for that tier. Adjust to match your own scheme.
INDEXABLE_CLASSIFICATIONS = frozenset({"public", "internal-use-only", "confidential"})
EXCLUDED_CLASSIFICATIONS = frozenset({"restricted"})
KNOWN_CLASSIFICATIONS = INDEXABLE_CLASSIFICATIONS | EXCLUDED_CLASSIFICATIONS
# What an oversize note (classification_tier.MAX_NOTE_BYTES) is excluded as.
OVERSIZE_MARKER = "(over the note read cap)"

# Per-run report destination inside the vault, for visibility into sync
# health. Reports use REPORT_FILENAME_PREFIX so EXCLUDE_FILENAME_PREFIXES
# can skip them on subsequent scans. Reports live in Creations/ alongside
# other vault output; bulk-delete by filename prefix when triaged.
REPORT_DIR_REL = Path("Creations")
REPORT_FILENAME_PREFIX = "RAG-Sync-"
REPORT_LIST_LIMIT = 25  # cap each operation list at this size in the report

# ----- safety guardrails -----

# Refuse runs that would delete more than this many files (absolute floor).
MAX_DELETIONS_ABS = 50
# ...or more than this fraction of the indexed corpus.
MAX_DELETIONS_PCT = 0.05
# Keep this many state backups before pruning.
STATE_BACKUP_KEEP = 10

# ----- setup -----

STATE_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
)
log = logging.getLogger("obsidian-rag-sync")

session = requests.Session()


# ----- text extraction -----

FRONTMATTER_RE = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
# Neither class admits a bracket (nor the image URL a paren): the old
# `[^\]]*` forms were quadratic on "[[" * n, 84 s at 500k (5278610).
WIKILINK_RE = re.compile(r"!?\[\[[^\[\]]*\]\]")
IMG_RE = re.compile(r"!\[[^\[\]]*\]\([^()]*\)")
WS_RE = re.compile(r"\s+")


def extractable_body_chars(text: str) -> int:
    body = FRONTMATTER_RE.sub("", text, count=1)
    body = WIKILINK_RE.sub("", body)
    body = IMG_RE.sub("", body)
    body = WS_RE.sub(" ", body).strip()
    return len(body)


def parse_classification(text: str) -> str | None:
    """Return the lowercased classification value from frontmatter, or None
    if there is no frontmatter or no `classification:` key.

    The value is parsed only from within the leading `---...---` frontmatter
    block so a stray "classification: ..." line in the body cannot influence
    the gate. Strings are not unquoted — `confidential` and `"confidential"`
    both resolve to `confidential`.
    """
    # One reader for every gate (classification_tier): all declared values,
    # YAML comment and quoting rules, most restrictive wins. The first-match
    # regex this replaced let a `public` line above the real tier win, and
    # read `restricted  # PHI` as an unknown value. Anything unrecognised is
    # returned as-is so the caller's fail-secure branch excludes the note.
    tier, unknown = classification_tier.effective(text)
    if unknown and tier != "restricted":
        return unknown[0]
    return tier


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_vault() -> tuple[dict[str, dict], dict[str, str]]:
    """Walk the vault and return (all_files, excluded_by_classification).

    `all_files` contains every .md file that is eligible for the RAG index,
    keyed by vault-relative path. Each entry includes 'indexable' indicating
    whether the file passes the body-chars threshold for fresh indexing.

    `excluded_by_classification` is a separate dict mapping vault-relative
    paths of files whose `classification` is in EXCLUDED_CLASSIFICATIONS,
    or whose value is unknown (fail-secure). These paths are NOT in
    all_files. The value is the (lowercased) classification string for log
    output. If a previously-indexed file is in this dict, the caller is
    expected to deindex it on this sync.
    """
    out: dict[str, dict] = {}
    excluded: dict[str, str] = {}
    for md in VAULT_PATH.rglob("*.md"):
        rel = md.relative_to(VAULT_PATH)
        if is_excluded_path(rel):
            continue
        try:
            stat = md.stat()
        except OSError:
            continue
        if stat.st_size == 0:
            continue
        try:
            text = classification_tier.read_note(md, errors="replace")
        except classification_tier.NoteTooLarge:
            # Never uploaded (and deindexed if it was): no real note is this
            # big, and the extraction regexes and the server are not where to
            # find out what one is. Reported, like a blocked tier.
            log.warning(f"{rel.as_posix()} is over the {classification_tier.MAX_NOTE_BYTES}"
                        f"-byte note read cap; excluding from index")
            excluded[rel.as_posix()] = OVERSIZE_MARKER
            continue
        except Exception:
            continue

        # Classification gate (see CLASSIFICATION GATING in module docstring).
        # Missing → indexable (default == internal-use-only).
        # Known indexable value → indexable.
        # Known excluded value → blocked.
        # Unknown value → blocked + warning (fail-secure).
        classification = parse_classification(text)
        if classification is not None:
            if classification in EXCLUDED_CLASSIFICATIONS:
                excluded[rel.as_posix()] = classification
                continue
            if classification not in KNOWN_CLASSIFICATIONS:
                log.warning(
                    f"unknown classification '{classification}' on {rel.as_posix()}; "
                    f"excluding from index (fail-secure). Expected one of: "
                    f"{', '.join(sorted(KNOWN_CLASSIFICATIONS))}."
                )
                excluded[rel.as_posix()] = classification
                continue

        body_chars = extractable_body_chars(text)
        out[rel.as_posix()] = {
            "hash": file_hash(md),
            "mtime": stat.st_mtime,
            "size": stat.st_size,
            "body_chars": body_chars,
            "indexable": body_chars >= MIN_BODY_CHARS,
            "classification": classification or "internal-use-only",
        }
    return out, excluded


def _normalize_keys(mapping: dict) -> dict:
    """Rewrite any backslash-separated key to forward slashes.

    State keys are relative vault paths. They were written with str(Path),
    which yields "Knowledge\\note.md" on Windows and "Knowledge/note.md"
    everywhere else, so a state file was not portable and the two forms did
    not compare equal. Keys are written with as_posix() now; this converts
    what older Windows runs already persisted, so upgrading does not read as
    "every note is new" and re-upload the whole vault.
    """
    if not isinstance(mapping, dict):
        return mapping
    return {(k.replace("\\", "/") if isinstance(k, str) else k): v
            for k, v in mapping.items()}


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            log.warning("state file corrupt, starting fresh")
        else:
            for section in ("files", "quarantine"):
                if section in state:
                    state[section] = _normalize_keys(state[section])
            return state
    return {"files": {}, "quarantine": {}}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True))


def backup_state() -> Path | None:
    """Create a timestamped backup of state.json. Prune older than STATE_BACKUP_KEEP."""
    if not STATE_FILE.exists():
        return None
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = STATE_DIR / f"state.bak.{ts}.json"
    shutil.copy2(STATE_FILE, backup_path)
    # Prune old backups
    backups = sorted(STATE_DIR.glob("state.bak.*.json"))
    for old in backups[:-STATE_BACKUP_KEEP]:
        try:
            old.unlink()
        except OSError:
            pass
    return backup_path


def safe_filename(rel_path: str) -> str:
    return rel_path.replace("/", "__")


def upload_file(local_path: Path, rel_path: str) -> str:
    url = f"{WEBUI_URL}/api/v1/files/"
    with open(local_path, "rb") as f:
        files = {"file": (safe_filename(rel_path), f, "text/markdown")}
        r = session.post(url, files=files, timeout=120)
    r.raise_for_status()
    return r.json()["id"]


class DuplicateContent(Exception):
    """The collection already holds a file with exactly this content.

    0.11.0 rejects such an add with a 400. It means the index is already
    correct for this note, so it is a no-op, not a failure.
    """


def add_to_collection(file_id: str) -> None:
    url = f"{WEBUI_URL}/api/v1/knowledge/{COLLECTION_ID}/file/add"
    r = session.post(url, json={"file_id": file_id}, timeout=60)
    if r.status_code == 400 and "Duplicate content" in r.text:
        raise DuplicateContent(r.text[:200])
    if not r.ok:
        # requests' HTTPError carries only the status line and the URL. Both
        # 400s this endpoint returns look identical there, which is exactly
        # what made a wave of them impossible to tell apart in the log.
        raise requests.HTTPError(
            f"{r.status_code} from /file/add: {r.text[:200]}", response=r)


# Open WebUI's ERROR_MESSAGES.NOT_FOUND, exactly as v0.11.3 defines it
# (open_webui/constants.py). It is the only evidence a copy is already gone:
#   - /knowledge/{id}/file/remove sends it with a 400 for a missing file or
#     one not in the collection, but ALSO sends 400s for refusals
#     (ACCESS_PROHIBITED), so a bare 400 proves nothing;
#   - DELETE /files/{id} sends it with a 404, but a moved route, a proxy, or
#     an upgrade that renames the API also answers 404 -- FastAPI's own
#     {"detail":"Not Found"} -- so a bare 404 proves nothing either.
# The detail is compared exactly after JSON decoding, so it does not matter
# whether the apostrophe arrives escaped.
_NOT_FOUND_DETAIL = "We could not find what you're looking for :/"


def _is_not_found(r) -> bool:
    """Whether a 400/404 carries Open WebUI's own not-found detail."""
    if r.status_code not in (400, 404):
        return False
    try:
        body = json.loads(r.text or "")
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("detail") == _NOT_FOUND_DETAIL


def remove_from_collection(file_id: str) -> None:
    """Remove a file from the collection. Success, or Open WebUI's not-found
    detail (already gone), returns; any other non-2xx raises."""
    url = f"{WEBUI_URL}/api/v1/knowledge/{COLLECTION_ID}/file/remove"
    r = session.post(url, json={"file_id": file_id}, timeout=60)
    if r.ok or _is_not_found(r):
        return
    raise requests.HTTPError(
        f"{r.status_code} from /file/remove: {(r.text or '')[:200]}", response=r)


def delete_file(file_id: str) -> None:
    """Delete a file. Success, or Open WebUI's not-found detail (already
    gone), returns; any other non-2xx raises -- including a 400 "Error
    deleting files" and a 404 that is not Open WebUI's own."""
    url = f"{WEBUI_URL}/api/v1/files/{file_id}"
    r = session.delete(url, timeout=60)
    if r.ok or _is_not_found(r):
        return
    raise requests.HTTPError(
        f"{r.status_code} from /files/{{id}}: {(r.text or '')[:200]}", response=r)


def quarantine_blocks(entry: dict | None, current_hash: str) -> bool:
    """Whether a quarantine entry should keep a file out of this run.

    Both conditions matter, and the failure count is the one that was
    missing: record_failure() writes an entry from the very FIRST failure,
    so testing only for the entry's presence exiled a note after a single
    transient error and kept it out until its content happened to change.
    One bad run dropped ~40% of a vault out of the index that way.

    A stale entry (recorded against different content) never blocks — the
    file has changed since it failed and deserves a fresh attempt.
    """
    if not entry:
        return False
    return (entry.get("hash") == current_hash
            and entry.get("failures", 0) >= MAX_FAILURES)


def wait_for_processing(file_id: str) -> str:
    """Block until Open WebUI has extracted the uploaded file's text.

    Since 0.11.0 the upload returns immediately with data.status "pending"
    and extraction runs on a background queue. Calling /file/add before that
    finishes fails with 400 "The content provided is empty", and in a bulk
    run — where the queue falls far behind the uploads — that is the common
    case rather than the rare one. Poll until the status leaves "pending".
    """
    url = f"{WEBUI_URL}/api/v1/files/{file_id}"
    deadline = time.monotonic() + PROCESSING_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        r = session.get(url, timeout=60)
        r.raise_for_status()
        status = ((r.json().get("data") or {}).get("status")) or "unknown"
        if status != "pending":
            return status
        time.sleep(PROCESSING_POLL_SECONDS)
    raise TimeoutError(
        f"upload {file_id} still 'pending' after {PROCESSING_TIMEOUT_SECONDS}s"
    )


def push_file(local_path: Path, rel_path: str) -> str:
    file_id = upload_file(local_path, rel_path)
    try:
        wait_for_processing(file_id)
        add_to_collection(file_id)
    except Exception:
        try:
            delete_file(file_id)
        except Exception:
            pass
        raise
    return file_id


# ----- safeguard checks -----

def evaluate_safeguards(new: list, modified: list, deleted: list, previous_count: int,
                        allow_bulk_delete: bool) -> tuple[bool, list[str]]:
    """Return (ok_to_proceed, warnings). If not ok and warnings, the run aborts."""
    blockers: list[str] = []
    warnings: list[str] = []

    deletion_ceiling = max(MAX_DELETIONS_ABS,
                           int(MAX_DELETIONS_PCT * previous_count) if previous_count > 0 else 0)

    # Insanity check — refuse regardless of flags
    unchanged_or_modified = previous_count - len(deleted)
    if previous_count > 50 and len(deleted) > unchanged_or_modified:
        blockers.append(
            f"INSANITY CHECK: would delete {len(deleted)} files but only "
            f"{unchanged_or_modified} would remain. This pattern is almost "
            f"certainly a logic bug, not a legitimate sync. Refusing regardless of flags. "
            f"To override, restore state from a backup or manually edit state.json."
        )

    # Deletion ceiling — overridable with --allow-bulk-delete
    if len(deleted) > deletion_ceiling and not allow_bulk_delete:
        blockers.append(
            f"DELETION CEILING: would delete {len(deleted)} files, ceiling is "
            f"{deletion_ceiling} (max({MAX_DELETIONS_ABS}, {MAX_DELETIONS_PCT:.0%} of "
            f"{previous_count} indexed)). Re-run with --allow-bulk-delete if intentional."
        )

    # Soft warning when not blocking
    if len(deleted) > 0 and len(deleted) <= deletion_ceiling and len(deleted) >= MAX_DELETIONS_ABS // 2:
        warnings.append(
            f"approaching deletion ceiling: {len(deleted)} of {deletion_ceiling} allowed"
        )

    return (len(blockers) == 0, blockers + warnings)


# ----- run report -----

def _fmt_list(items: list, limit: int = REPORT_LIST_LIMIT) -> str:
    if not items:
        return "_(none)_"
    shown = items[:limit]
    out = "\n".join(f"- `{p}`" for p in shown)
    if len(items) > limit:
        out += f"\n- _… and {len(items) - limit} more_"
    return out


def _fmt_error_list(items: list, limit: int = REPORT_LIST_LIMIT) -> str:
    if not items:
        return "_(none)_"
    shown = items[:limit]
    out = "\n".join(f"- `{p}` — {err}" for p, err in shown)
    if len(items) > limit:
        out += f"\n- _… and {len(items) - limit} more_"
    return out


# Every summary key whose paths the report prints. A file name is itself
# disclosure: the report inherits the highest tier among the paths it lists.
_REPORT_PATH_KEYS = (
    "added_paths", "updated_paths", "deleted_fs_paths", "deindexed_by_class_paths",
    "purge_retried_paths", "new_quarantine_entries", "new_dry_run",
    "modified_dry_run", "deleted_fs_dry_run", "deindexed_by_class_dry_run",
    "quarantined_skip_dry_run", "update_failures", "add_failures", "purge_failures",
)
REPORT_TIER_FLOOR = "internal-use-only"


def report_tier(summary: dict) -> str:
    """The highest tier among the paths the report lists (finding 5278612),
    as classify_notes does for its review report. A listed path whose tier is
    unknown or unrecognised counts as restricted: fail closed."""
    tiers = summary.get("path_tiers") or {}
    rank = classification_tier.TIER_RANK
    best = REPORT_TIER_FLOOR
    for key in _REPORT_PATH_KEYS:
        for item in summary.get(key) or []:
            path = item[0] if isinstance(item, (tuple, list)) else item
            tier = str(tiers.get(str(path), "")).strip().lower()
            if tier not in rank:
                return "restricted"
            if rank[tier] > rank[best]:
                best = tier
    return best


def write_run_report(start_time: datetime, summary: dict, dry_run: bool) -> Path | None:
    """Write a per-run human-readable status report into the vault.

    Lives at <vault>/Creations/RAG-Sync-YYYY-MM-DD_HHMMSS.md so it's
    visible in Obsidian alongside other Creations output. The filename
    prefix is in EXCLUDE_FILENAME_PREFIXES so reports are not re-indexed
    into the knowledge collection.

    Wrapped in try/except — a report failure must never crash the sync.
    Returns the written path, or None on failure.
    """
    try:
        end_time = datetime.now()
        duration = (end_time - start_time).total_seconds()

        errors = summary.get("errors", 0)
        safeguard_blocked = summary.get("safeguard_blocked", False)
        startup_failure = summary.get("startup_failure")
        if safeguard_blocked:
            status = "ABORT"
        elif errors > 0:
            status = "FAIL"
        elif summary.get("warnings"):
            status = "WARN"
        else:
            status = "PASS"

        ts_filename = start_time.strftime("%Y-%m-%d_%H%M%S")
        ts_human = start_time.strftime("%Y-%m-%d %H:%M:%S")
        target = VAULT_PATH / REPORT_DIR_REL / f"{REPORT_FILENAME_PREFIX}{ts_filename}.md"
        target.parent.mkdir(parents=True, exist_ok=True)

        lines: list[str] = []
        lines.append("---")
        lines.append(f"title: RAG Sync Report — {ts_human}")
        lines.append(f"date: {ts_human}")
        lines.append(f"classification: {report_tier(summary)}")
        lines.append("tags:")
        lines.append("  - rag-sync")
        lines.append("  - system-log")
        lines.append(f"sync_status: {status}")
        lines.append(f"errors: {errors}")
        lines.append(f"quarantined_total: {summary.get('quarantined_total', 0)}")
        lines.append(f"pending_purge_total: {summary.get('pending_purge_total', 0)}")
        if dry_run:
            lines.append("dry_run: true")
        lines.append("---")
        lines.append("")
        lines.append(f"# RAG Sync Report — {ts_human}")
        lines.append("")
        suffix = "  *(dry run)*" if dry_run else ""
        lines.append(f"**Status:** {status}{suffix}")
        lines.append(f"**Duration:** {duration:.1f}s")
        lines.append("")
        if startup_failure:
            lines.append("## Startup failure")
            lines.append(f"- {startup_failure}")
            lines.append("")
            lines.append("_The sync did not start: nothing was scanned, added, "
                         "updated or deleted. The previous passing report is "
                         "no longer current._")
            lines.append("")
        else:
            lines.append("## Scan")
            lines.append(f"- Total markdown files: {summary.get('total_files', 0)}")
            lines.append(f"- Indexable: {summary.get('indexable', 0)}")
            lines.append(f"- Below threshold: {summary.get('below_threshold', 0)}")
            lines.append(f"- Excluded by classification: {summary.get('excluded_by_classification', 0)}")
            lines.append("")
            lines.append("## Diff")
            lines.append(f"- New: {summary.get('new_count', 0)}")
            lines.append(f"- Modified: {summary.get('modified_count', 0)}")
            lines.append(f"- Deleted (filesystem): {summary.get('deleted_fs_count', 0)}")
            lines.append(f"- Deindexed (classification): {summary.get('deindexed_by_class_count', 0)}")
            lines.append(f"- Unchanged: {summary.get('unchanged_count', 0)}")
            lines.append(f"- Quarantined (skipped): {summary.get('quarantined_skip_count', 0)}")
            lines.append("")

            if summary.get("warnings"):
                lines.append("## Warnings")
                for w in summary["warnings"]:
                    lines.append(f"- {w}")
                lines.append("")

            if safeguard_blocked:
                lines.append("## Safeguard Block")
                for b in summary.get("blockers", []):
                    lines.append(f"- {b}")
                lines.append("")
                lines.append("_No files were mutated this run._")
                lines.append("")
            elif dry_run:
                lines.append("## Operations (would-be)")
                lines.append("### Would Add")
                lines.append(_fmt_list(summary.get("new_dry_run", [])))
                lines.append("")
                lines.append("### Would Update")
                lines.append(_fmt_list(summary.get("modified_dry_run", [])))
                lines.append("")
                lines.append("### Would Delete (filesystem)")
                lines.append(_fmt_list(summary.get("deleted_fs_dry_run", [])))
                lines.append("")
                lines.append("### Would Deindex (classification)")
                lines.append(_fmt_list(summary.get("deindexed_by_class_dry_run", [])))
                lines.append("")
                lines.append("### Quarantined (would skip)")
                lines.append(_fmt_list(summary.get("quarantined_skip_dry_run", [])))
                lines.append("")
            else:
                lines.append("## Operations")
                lines.append("### Added")
                lines.append(_fmt_list(summary.get("added_paths", [])))
                lines.append("")
                lines.append("### Updated")
                lines.append(_fmt_list(summary.get("updated_paths", [])))
                lines.append("")
                lines.append("### Deleted (filesystem)")
                lines.append(_fmt_list(summary.get("deleted_fs_paths", [])))
                lines.append("")
                lines.append("### Deindexed (classification)")
                lines.append(_fmt_list(summary.get("deindexed_by_class_paths", [])))
                lines.append("")
                if summary.get("purge_retried_paths"):
                    lines.append("### Pending purges completed")
                    lines.append(_fmt_list(summary["purge_retried_paths"]))
                    lines.append("")

            if (summary.get("update_failures") or summary.get("add_failures")
                    or summary.get("purge_failures")):
                lines.append("## Failures")
                if summary.get("purge_failures"):
                    lines.append("### Purge failures (still in the index, retried next run)")
                    lines.append(_fmt_error_list(summary["purge_failures"]))
                    lines.append("")
                if summary.get("update_failures"):
                    lines.append("### Update failures")
                    lines.append(_fmt_error_list(summary["update_failures"]))
                    lines.append("")
                if summary.get("add_failures"):
                    lines.append("### Add failures")
                    lines.append(_fmt_error_list(summary["add_failures"]))
                    lines.append("")

            if summary.get("new_quarantine_entries"):
                lines.append("## Newly Quarantined This Run")
                lines.append(_fmt_list(summary["new_quarantine_entries"]))
                lines.append("")

        lines.append("## Metadata")
        if summary.get("reset_quarantine"):
            lines.append(
                f"- Quarantine reset: yes (cleared "
                f"{summary.get('reset_quarantine_count', 0)} entries)"
            )
        if summary.get("backup"):
            lines.append(f"- State backup: `{summary['backup']}`")
        lines.append(f"- Vault: `{VAULT_PATH}`")
        lines.append(f"- Collection: `{COLLECTION_ID}`")
        lines.append(f"- Started: {ts_human}")
        lines.append(f"- Completed: {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append("")

        # Server errors and file names are echoed here, and a file name can
        # come from an outside document: nothing in one may load or act when
        # the report opens (F15), nor run as Templater code.
        report, _counts = output_sanitizer.sanitize_report("\n".join(lines))
        target.write_text(templater_guard.neutralize(report), encoding="utf-8")
        log.info(f"run report written to {target.relative_to(VAULT_PATH)}")
        return target
    except Exception as exc:
        log.warning(f"could not write run report: {exc}")
        return None


def write_startup_failure_report(reason: str, dry_run: bool = False) -> Path | None:
    """Leave a FAIL report when the sync dies before it starts (no API key,
    Key Vault unreachable off VPN, embedding backend down).

    Without it the newest report in Creations/ is the last PASS, which reads
    as current while the nightly job has actually been failing (12/9: Key
    Vault refused the connection at 03:15 and yesterday's PASS stayed on top).
    Never for a dry run, which is not the scheduled job. Never raises."""
    if dry_run:
        return None
    return write_run_report(
        datetime.now(),
        {"errors": 1, "startup_failure": reason},
        dry_run=False,
    )


# ----- embedding backend pre-flight -----

# Open WebUI embeds through Ollama. When Ollama is down every /file/add fails
# with a 400 "Cannot connect to host.docker.internal:11434", one line per note,
# and the run looks like a pile of per-file errors (11/28-29 2026: an Ollama
# self-update restart left it dead for two nights). Check it once, up front.
# OLLAMA_URL="" disables the check (embeddings served from elsewhere).
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
OLLAMA_START_WAIT_S = 30


def _ollama_up() -> bool:
    try:
        # A fresh get, not `session`: no Open WebUI bearer token to Ollama.
        return requests.get(f"{OLLAMA_URL}/api/version", timeout=5).ok
    except requests.RequestException:
        return False


def ensure_embedding_backend() -> bool:
    """True when Ollama answers, starting the macOS app once if it does not."""
    if not OLLAMA_URL or _ollama_up():
        return True
    if sys.platform == "darwin" and shutil.which("open"):
        log.warning("Ollama is not answering at %s; launching Ollama.app", OLLAMA_URL)
        import subprocess  # noqa: PLC0415
        subprocess.run(["open", "-a", "Ollama"], check=False, timeout=30)  # nosec B603 B607
        deadline = time.monotonic() + OLLAMA_START_WAIT_S
        while time.monotonic() < deadline:
            time.sleep(2)
            if _ollama_up():
                log.info("Ollama is up")
                return True
    log.error("Ollama is not running at %s; Open WebUI cannot embed. "
              "Start it and re-run. No files were touched.", OLLAMA_URL)
    return False


# ----- main -----

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                        help="Show diff without pushing")
    parser.add_argument("--reset-quarantine", action="store_true",
                        help="Clear the quarantine list and retry all files")
    parser.add_argument("--allow-bulk-delete", action="store_true",
                        help="Permit deletions exceeding the safety ceiling. Use with caution.")
    args = parser.parse_args()

    if not WEBUI_API_KEY:
        try:
            from secret_store import not_found_hint
            hint = not_found_hint("OPEN_WEBUI_API_KEY")
        except ImportError:
            hint = "store it with: python3 secret_store.py set OPEN_WEBUI_API_KEY"
        log.error("OPEN_WEBUI_API_KEY is not available; %s", hint)
        write_startup_failure_report(
            "OPEN_WEBUI_API_KEY is not available; %s" % hint, args.dry_run)
        return 1
    if not COLLECTION_ID:
        log.error("OBSIDIAN_COLLECTION_ID env var not set")
        write_startup_failure_report(
            "OBSIDIAN_COLLECTION_ID env var not set", args.dry_run)
        return 1
    if not VAULT_PATH.is_dir():
        log.error(f"vault not found: {VAULT_PATH}")
        return 1

    session.headers.update({"Authorization": f"Bearer {WEBUI_API_KEY}"})

    log.info(f"vault={VAULT_PATH} webui={WEBUI_URL} collection={COLLECTION_ID}")

    if not args.dry_run and not ensure_embedding_backend():
        write_startup_failure_report(
            "the embedding backend (Ollama) pre-flight failed; the log "
            "line above it says why", args.dry_run)
        return 1

    # Per-run summary accumulator (consumed by write_run_report at every
    # completion path after this point — success, errors, safeguard abort,
    # and dry-run).
    start_time = datetime.now()
    summary: dict = {
        "errors": 0,
        "warnings": [],
        "blockers": [],
        "safeguard_blocked": False,
        "added_paths": [],
        "updated_paths": [],
        "deleted_fs_paths": [],
        "deindexed_by_class_paths": [],
        "update_failures": [],
        "add_failures": [],
        "purge_failures": [],
        "purge_retried_paths": [],
        "new_quarantine_entries": [],
        "reset_quarantine": False,
        "reset_quarantine_count": 0,
    }

    # One sync at a time (finding 5268413). Two overlapping runs -- the
    # nightly job and a dashboard "sync now", say -- each read the same state,
    # each pushed, and the later save dropped the other's file_ids, leaving
    # copies in the collection that no state entry pointed at and no deindex
    # would ever purge. Held until the process exits; a second run logs and
    # exits 0 (the guard doing its job, not a failed sync).
    _lock = script_lock.acquire_or_exit("obsidian-rag-sync", warn=log.warning)  # noqa: F841

    state = load_state()
    if args.reset_quarantine:
        n = len(state.get("quarantine", {}))
        state["quarantine"] = {}
        log.info(f"cleared quarantine ({n} files)")
        summary["reset_quarantine"] = True
        summary["reset_quarantine_count"] = n

    quarantine = state.setdefault("quarantine", {})
    previous = state.setdefault("files", {})
    # file_id -> {path, kind, attempts, first_failed, last_error}: copies
    # in Open WebUI that a removal could not purge. Retried every run.
    pending_purge = state.setdefault("pending_purge", {})
    if not isinstance(pending_purge, dict):
        pending_purge = state["pending_purge"] = {}
    summary["pending_purge_total"] = len(pending_purge)
    previous_count = len(previous)

    all_files, excluded_by_class = scan_vault()
    # Every path's tier, for the run report's own classification: taken
    # before any removal pops a path out of `previous`.
    path_tiers: dict[str, str] = {}
    for entry in pending_purge.values():
        if isinstance(entry, dict) and entry.get("path") and entry.get("classification"):
            path_tiers[str(entry["path"])] = str(entry["classification"])
    for p_, entry in previous.items():
        if isinstance(entry, dict) and entry.get("classification"):
            path_tiers[p_] = str(entry["classification"])
    for p_, d_ in all_files.items():
        path_tiers[p_] = d_.get("classification") or "internal-use-only"
    path_tiers.update(excluded_by_class)
    summary["path_tiers"] = path_tiers
    indexable = {p: d for p, d in all_files.items() if d["indexable"]}
    log.info(
        f"scanned {len(all_files) + len(excluded_by_class)} markdown files "
        f"({len(indexable)} indexable, "
        f"{len(all_files) - len(indexable)} below threshold, "
        f"{len(excluded_by_class)} excluded by classification)"
    )
    summary["total_files"] = len(all_files) + len(excluded_by_class)
    summary["indexable"] = len(indexable)
    summary["below_threshold"] = len(all_files) - len(indexable)
    summary["excluded_by_classification"] = len(excluded_by_class)

    new = sorted(set(indexable) - set(previous))
    modified = sorted(p for p in (set(indexable) & set(previous))
                      if indexable[p]["hash"] != previous[p]["hash"])
    # Files needing removal from Open WebUI on this run:
    #   (a) truly gone from the filesystem
    #   (b) still on disk but newly excluded by classification (e.g., user
    #       elevated `internal-use-only` → `confidential`)
    # A file cannot be in both — scan_vault routes by classification first.
    deleted_fs = sorted(set(previous) - set(all_files) - set(excluded_by_class))
    deindexed_by_class = sorted(set(previous) & set(excluded_by_class))
    deleted = deleted_fs + deindexed_by_class  # combined for API + safeguard accounting

    # Quarantine filter — see quarantine_blocks() for the rule.
    def is_quarantined(p: str) -> bool:
        return quarantine_blocks(quarantine.get(p), indexable[p]["hash"])

    quarantined_skip = []
    for p in list(new):
        if is_quarantined(p):
            quarantined_skip.append(p)
            new.remove(p)
    for p in list(modified):
        if is_quarantined(p):
            quarantined_skip.append(p)
            modified.remove(p)

    unchanged = len(set(indexable) & set(previous)) - len(modified)

    log.info(
        f"diff: new={len(new)} modified={len(modified)} "
        f"deleted_fs={len(deleted_fs)} deindexed_by_class={len(deindexed_by_class)} "
        f"unchanged={unchanged} quarantined_skip={len(quarantined_skip)}"
    )
    summary["new_count"] = len(new)
    summary["modified_count"] = len(modified)
    summary["deleted_fs_count"] = len(deleted_fs)
    summary["deindexed_by_class_count"] = len(deindexed_by_class)
    summary["unchanged_count"] = unchanged
    summary["quarantined_skip_count"] = len(quarantined_skip)

    # Safeguard evaluation
    ok, messages = evaluate_safeguards(new, modified, deleted, previous_count,
                                       args.allow_bulk_delete)
    for m in messages:
        if not ok:
            log.error(m)
            summary["blockers"].append(m)
        else:
            log.warning(m)
            summary["warnings"].append(m)

    if not ok:
        if args.dry_run:
            log.error("DRY-RUN ABORT: safeguards would block this sync. See errors above.")
        else:
            log.error("ABORT: safeguards triggered. No changes made. See errors above.")
        # Also show what would have happened, for debugging
        for p in deleted[:10]:
            log.error(f"  would-delete: {p}")
        if len(deleted) > 10:
            log.error(f"  ... and {len(deleted) - 10} more")
        summary["safeguard_blocked"] = True
        summary["quarantined_total"] = len(quarantine)
        write_run_report(start_time, summary, args.dry_run)
        return 3

    if args.dry_run:
        for p in new:
            log.info(f"NEW      {p}")
        for p in modified:
            log.info(f"MODIFIED {p}")
        for p in deleted_fs:
            log.info(f"DELETED  {p}")
        for p in deindexed_by_class:
            log.info(f"DEINDEXED (classification: {excluded_by_class[p]}) {p}")
        for p in quarantined_skip:
            log.info(f"QUARANTINED (skip) {p}")
        summary["new_dry_run"] = list(new)
        summary["modified_dry_run"] = list(modified)
        summary["deleted_fs_dry_run"] = list(deleted_fs)
        summary["deindexed_by_class_dry_run"] = list(deindexed_by_class)
        summary["quarantined_skip_dry_run"] = list(quarantined_skip)
        summary["quarantined_total"] = len(quarantine)
        write_run_report(start_time, summary, dry_run=True)
        return 0

    # Backup state before any mutation
    if new or modified or deleted or pending_purge:
        backup = backup_state()
        if backup:
            log.info(f"state backed up to {backup.name}")
            summary["backup"] = backup.name

    errors = 0

    def record_failure(path: str, exc: Exception) -> None:
        h = (indexable.get(path) or all_files.get(path) or previous.get(path, {})).get("hash", "")
        existing = quarantine.get(path, {})
        prev_failures = existing.get("failures", 0) if existing.get("hash") == h else 0
        new_failures = prev_failures + 1
        quarantine[path] = {
            "hash": h,
            "failures": new_failures,
            "last_error": str(exc)[:200],
            "last_attempt": datetime.now().isoformat(),
        }
        if new_failures >= MAX_FAILURES:
            log.warning(f"  quarantined after {new_failures} failures: {path}")
            summary["new_quarantine_entries"].append(path)

    def purge(file_id: str) -> list[str]:
        """Remove one file from the collection and the file store. Both calls
        are always attempted; returns the failures. Already-gone counts as
        success (see the helpers), so a copy is cleared only once the file
        delete has succeeded or the server says the file no longer exists."""
        failures: list[str] = []
        try:
            remove_from_collection(file_id)
        except Exception as exc:
            failures.append(f"remove_from_collection: {exc}")
        try:
            delete_file(file_id)
        except Exception as exc:
            failures.append(f"delete_file: {exc}")
        return failures

    def purge_failed(file_id: str, path: str, kind: str, failures: list[str]) -> None:
        """Keep a copy we could not remove on the retry list, and say so.

        A note raised to restricted whose purge failed is still searchable
        in Open WebUI. Forgetting its file_id would leave it there for good
        with no run ever trying again, so it stays pending until a delete
        actually succeeds, and every run it stays pending is an error.
        """
        nonlocal errors
        prior = pending_purge.get(file_id, {})
        detail = " | ".join(failures)
        pending_purge[file_id] = {
            "path": path,
            "kind": kind,
            "attempts": prior.get("attempts", 0) + 1,
            "first_failed": prior.get("first_failed", datetime.now().isoformat()),
            "last_attempt": datetime.now().isoformat(),
            "last_error": detail[:200],
            # So a later run's report can still state its tier once the
            # note itself is gone.
            "classification": prior.get("classification") or path_tiers.get(path, ""),
        }
        errors += 1
        summary["purge_failures"].append((path, detail[:200]))
        summary["warnings"].append(
            f"still in the index, purge pending ({kind}): {path}")
        log.error(f"{kind} FAILED, purge pending: {path} | {detail}")

    # Retry copies an earlier run could not purge, before anything else --
    # at most MAX_PURGE_RETRIES_PER_RUN of them, oldest first.
    # Least recently attempted first (ties by first_failed), so a backlog of
    # permanent failures rotates instead of starving newer entries: every
    # entry is retried at least once every ceil(N / cap) runs.
    def retry_order(fid: str) -> tuple[str, str, str]:
        e = pending_purge[fid]
        first = str(e.get("first_failed", ""))
        return (str(e.get("last_attempt") or first), first, fid)

    queue = sorted(pending_purge, key=retry_order)
    deferred = queue[MAX_PURGE_RETRIES_PER_RUN:]
    for file_id in deferred:
        entry = pending_purge[file_id]
        path = entry.get("path", "?")
        errors += 1
        summary["purge_failures"].append(
            (path, f"not retried this run (cap {MAX_PURGE_RETRIES_PER_RUN}); "
                   f"last error: {str(entry.get('last_error', ''))[:120]}"))
    if deferred:
        msg = (f"{len(deferred)} pending purge(s) not retried this run "
               f"(cap {MAX_PURGE_RETRIES_PER_RUN}); still in the index")
        summary["warnings"].append(msg)
        log.error(msg)
    for file_id in queue[:MAX_PURGE_RETRIES_PER_RUN]:
        entry = pending_purge[file_id]
        path = entry.get("path", "?")
        kind = entry.get("kind", "deleted")
        failures = purge(file_id)
        if failures:
            purge_failed(file_id, path, kind, failures)
        else:
            pending_purge.pop(file_id, None)
            summary["purge_retried_paths"].append(path)
            log.info(f"{kind} (pending purge completed): {path}")

    # Removals. The state entry is released either way, so the diff stops
    # offering the path every run; but a copy whose purge failed moves to
    # state["pending_purge"] (retried above on every later run) and is
    # reported as a failure, never as deindexed. Distinguish
    # filesystem-deletes from classification-driven deindexing in the log
    # (and report) so the operator can audit either category cleanly.
    for path in deleted:
        is_class_deindex = path in excluded_by_class
        kind = (f"deindexed (classification: {excluded_by_class[path]})"
                if is_class_deindex else "deleted")
        file_id = previous[path].get("file_id")
        failures = purge(file_id) if file_id else []
        previous.pop(path, None)
        quarantine.pop(path, None)
        if failures:
            purge_failed(file_id, path, kind, failures)
            continue
        if is_class_deindex:
            summary["deindexed_by_class_paths"].append(path)
        else:
            summary["deleted_fs_paths"].append(path)
        log.info(f"{kind}: {path}")

    # Modifications. Push the new copy FIRST, and purge the old one only
    # once the new one is actually in the collection. The previous ordering
    # removed the old file up front, so any failure on the way back in — a
    # 400 from an upload the server had not finished processing, a dropped
    # connection — left the note with no copy in the index at all, and the
    # loss was silent because the file still existed in the vault.
    for path in modified:
        old_id = previous[path].get("file_id")
        try:
            new_id = push_file(VAULT_PATH / path, path)
        except DuplicateContent:
            # The collection already holds this exact content, so the local
            # state was stale rather than the index. Keep the association we
            # have and leave the collection untouched — re-pushing would
            # only trade a good entry for a rejected one.
            if not old_id:
                log.warning(f"duplicate content, no known file id: {path}")
                continue
            previous[path] = {**indexable[path], "file_id": old_id}
            quarantine.pop(path, None)
            log.info(f"already current: {path}")
            summary["updated_paths"].append(path)
            continue
        except Exception as exc:
            log.error(f"update failed {path}: {exc}")
            record_failure(path, exc)
            errors += 1
            summary["update_failures"].append((path, str(exc)[:200]))
            continue
        if old_id:
            # The pre-edit copy may hold text the edit removed, so a failed
            # purge goes on the retry list rather than being forgotten when
            # old_id is overwritten below.
            failures = purge(old_id)
            if failures:
                purge_failed(old_id, path, "superseded copy", failures)
        previous[path] = {**indexable[path], "file_id": new_id}
        quarantine.pop(path, None)
        log.info(f"updated: {path}")
        summary["updated_paths"].append(path)

    # New files
    for path in new:
        try:
            file_id = push_file(VAULT_PATH / path, path)
            previous[path] = {**indexable[path], "file_id": file_id}
            quarantine.pop(path, None)
            log.info(f"added: {path}")
            summary["added_paths"].append(path)
        except DuplicateContent:
            # Byte-identical to a note already in the collection. Not an
            # error worth quarantining over, but worth seeing in the log.
            log.warning(f"duplicate of an already-indexed note, skipped: {path}")
            continue
        except Exception as exc:
            log.error(f"add failed {path}: {exc}")
            record_failure(path, exc)
            errors += 1
            summary["add_failures"].append((path, str(exc)[:200]))

    state["files"] = previous
    state["quarantine"] = quarantine
    state["pending_purge"] = pending_purge
    state["last_sync"] = datetime.now().isoformat()
    save_state(state)

    log.info(f"sync complete. errors={errors} quarantined_total={len(quarantine)}")
    summary["errors"] = errors
    summary["quarantined_total"] = len(quarantine)
    summary["pending_purge_total"] = len(pending_purge)
    write_run_report(start_time, summary, args.dry_run)
    return 0 if errors == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
