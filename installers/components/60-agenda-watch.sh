#!/usr/bin/env bash
# 60-agenda-watch.sh - OPT-IN agenda import.
#
# Every 30 minutes in working hours a confined headless Claude session reads
# recent mail from the attendees of today's and the next working day's
# meetings (mail search and item read through the Microsoft 365 connector,
# nothing else) and agenda_watch.py appends any agenda it returns to the
# matching meeting note.
#
# OFF by default. It depends on what an installer cannot provision: the
# Claude Code CLI, authenticated, with a Microsoft 365 connector your tenant
# has approved. Full design and limits: docs/Agenda-Watch.md

set -euo pipefail

source "$REPO_ROOT/installers/lib/plist.sh"

VAULT="$HOME/Obsidian"
SCRIPTS="$VAULT/Templates/Scripts"
RUNNER="$SCRIPTS/agenda_watch.py"
PLIST_SRC="$SCRIPTS/com.obsidian.agenda-watch.plist"
LABEL="com.obsidian.agenda-watch"
CONFIG_DIR="$SCRIPTS/.config"
CONFIG_FILE="$CONFIG_DIR/agenda_watch.json"
PULL_CONFIG="$CONFIG_DIR/meeting_pull.json"

for required in "$RUNNER" "$SCRIPTS/agenda_transform.py" "$SCRIPTS/agenda_watch_prompt.txt" \
                "$SCRIPTS/email_tasks.py" "$SCRIPTS/email_task_transform.py" "$PLIST_SRC"; do
    if [[ ! -f "$required" ]]; then
        warn "  $required not found; skipping agenda watch"
        return 0 2>/dev/null || exit 0
    fi
done

if ! pconfirm AGENDA_WATCH \
        "Set up agenda import? (a Claude session reads meeting attendees' mail every 30 min in working hours; needs the Claude CLI + the Microsoft 365 connector)" N; then
    info "  skipped; enable later with: ./install.sh --only 60-agenda-watch"
    return 0 2>/dev/null || exit 0
fi

if ! has_cmd claude && [[ ! -x "$HOME/.local/bin/claude" ]] && [[ ! -x "$HOME/.claude/local/claude" ]]; then
    warn "  Claude CLI not found on PATH or in the usual user-level locations"
    info "     install it, then verify the connector with: claude mcp list"
fi

# The meeting pull already asked who you are; reuse its answers as defaults.
pull_get() {
    [[ -f "$PULL_CONFIG" ]] || return 0
    python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' \
        "$PULL_CONFIG" "$1" 2>/dev/null || true
}
display_name="$(prompt "  Your display name" "$(pdefault DISPLAY_NAME "$(pull_get display_name)")")"
email="$(prompt "  Your work email (the mailbox to read)" "$(pdefault EMAIL "$(pull_get email)")")"
if [[ -z "$email" || -z "$display_name" ]]; then
    err "  a name and an email are required; skipping agenda watch"
    return 0 2>/dev/null || exit 0
fi
link_hosts="$(prompt "  Hosts whose links may appear in notes, space-separated (blank = no links)" "$(pdefault LINK_HOSTS "")")"
mcp_prefix="$(pdefault MCP_PREFIX "$(pull_get mcp_prefix)")"
[[ "$mcp_prefix" =~ ^mcp__[A-Za-z0-9_-]*[A-Za-z0-9-]$ ]] || mcp_prefix="mcp__claude_ai_Microsoft_365"

mkdir -p "$CONFIG_DIR"
python3 - "$CONFIG_FILE" "$display_name" "$email" "$mcp_prefix" "$link_hosts" <<'PYEOF'
import json, re, sys
from pathlib import Path

path, display_name, email, mcp_prefix, hosts = (Path(sys.argv[1]), sys.argv[2],
                                                sys.argv[3], sys.argv[4], sys.argv[5])
config = {}
if path.exists():
    try:
        config = json.loads(path.read_text())
    except json.JSONDecodeError:
        config = {}
config.update({"display_name": display_name, "email": email, "mcp_prefix": mcp_prefix,
               "link_hosts": [h.lower() for h in hosts.split()
                              if re.fullmatch(r"[A-Za-z0-9.-]{1,253}", h)]})
# Preserve the user's own tuning on re-runs.
for key, value in (("other_addresses", []), ("active_hours", [6, 18]),
                   ("weekdays_only", True), ("max_attendees", 15),
                   ("max_lookback_hours", 24), ("model", "sonnet")):
    config.setdefault(key, value)
path.write_text(json.dumps(config, indent=2) + "\n")
PYEOF
ok "  wrote: $CONFIG_FILE"

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
install_plist_and_load "Templates/Scripts/com.obsidian.agenda-watch.plist" "$LABEL"
ok "  loaded LaunchAgent: $LABEL (every 30 min, active hours only)"

echo
warn "  Validate it by hand before trusting the scheduled runs:"
info "     /usr/bin/python3 $RUNNER --dry-run   # lists watched meetings, renders the prompt, calls nothing"
info "     /usr/bin/python3 $RUNNER --force     # real run now; appends agendas to meeting notes"

ok "agenda-watch component complete"
