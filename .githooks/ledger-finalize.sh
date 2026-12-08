#!/usr/bin/env bash
#
# Post-commit hook: Finalize pending ledger entry and handle auto-sealing.
#
# Worktree-safe: reads ledger from .git/agent-ledger/ (shared common dir).

set -e

LEDGER_CLI="${HOME}/.claude/scripts/claude-ledger"
GIT_COMMON_DIR="$(git rev-parse --git-common-dir 2>/dev/null || git rev-parse --git-dir)"
GIT_DIR="$(git rev-parse --git-dir)"

LEDGER_FILE="${GIT_COMMON_DIR}/agent-ledger/chains.json"

# Check if ledger CLI exists
if [ ! -x "$LEDGER_CLI" ]; then
    exit 0
fi

# Ledger must exist
if [ ! -f "$LEDGER_FILE" ]; then
    exit 0
fi

# Resolve session ID from pre-commit env file
if [ -f "${GIT_DIR}/ledger-session-id.env" ]; then
    AGENT_SESSION_ID=$(grep -m1 '^AGENT_SESSION_ID=' "${GIT_DIR}/ledger-session-id.env" | cut -d= -f2-)
fi

# Fallback to active session on branch
if [ -z "$AGENT_SESSION_ID" ]; then
    BRANCH=$(git branch --show-current 2>/dev/null || git rev-parse --abbrev-ref HEAD)
    AGENT_SESSION_ID=$("$LEDGER_CLI" list --unsealed --branch "$BRANCH" --quiet 2>/dev/null | head -1 || echo "")
fi

if [ -z "$AGENT_SESSION_ID" ]; then
    exit 0
fi

COMMIT_SHA=$(git rev-parse HEAD 2>/dev/null || echo "")
if [ -z "$COMMIT_SHA" ]; then
    exit 0
fi

# Detect GPG signature - intent to cap/seal
COMMIT_SIG_STATUS=$(git show -s --format='%G?' HEAD 2>/dev/null || echo "N")
COMMIT_MSG=$(git show -s --format='%s' HEAD 2>/dev/null || echo "")
# --- Re-derive the instruction from the ACTUAL commit (fix 2026-12-04) ---
#
# ledger-add.sh reads the instruction from .git/COMMIT_EDITMSG during
# PRE-commit. git has not written the current message yet at that point, so the
# file still holds the message of the last ATTEMPTED commit. After any aborted
# commit the next entry is bound to a stale, unrelated instruction -- and that
# wrong value is folded into entry_hash and therefore chain_hash, while
# `claude-ledger verify` still reports "valid", because verify only checks that
# the record is internally consistent, not that it is true.
#
# Observed in ~/dogs: commit c0af3e7 ("Add agent-git and ledger hardening
# report") was recorded as "nidhoggr: correct documented legal range for
# reversalWindow to [27s, 60s]" -- text that appears nowhere in git history.
#
# post-commit is the first moment the real message is authoritative, and this
# script already recomputes entry_hash, so the correction is free here.
# Truncation/whitespace handling mirrors ledger-add.sh so the two agree.
REAL_INSTRUCTION=$(printf '%s' "$COMMIT_MSG" | sed 's/^[[:space:]]*//' | cut -c1-200)
REAL_INSTRUCTION_HASH="sha256:$(printf '%s' "$REAL_INSTRUCTION" \
    | (sha256sum 2>/dev/null || shasum -a 256) \
    | cut -d' ' -f1)"


# Finalize: patch the most-recent pending entry with commit_sha + diff_stat.
if [[ ! "$COMMIT_MSG" =~ ^Seal\ agent\ work: ]]; then
    # Compute diff stats
    SHORTSTAT=$(git diff HEAD~1..HEAD --shortstat 2>/dev/null || echo "")
    INSERTIONS=$(echo "$SHORTSTAT" | sed -n 's/.*[[:space:]]\([0-9][0-9]*\) insertion.*/\1/p')
    DELETIONS=$(echo  "$SHORTSTAT" | sed -n 's/.*[[:space:]]\([0-9][0-9]*\) deletion.*/\1/p')
    INSERTIONS="${INSERTIONS:-0}"
    DELETIONS="${DELETIONS:-0}"

    LEDGER_FILE="$LEDGER_FILE" \
    CHAIN_SESSION_ID="$AGENT_SESSION_ID" \
    CHAIN_COMMIT_SHA="$COMMIT_SHA" \
    LEDGER_INSERTIONS="$INSERTIONS" \
    LEDGER_DELETIONS="$DELETIONS" \
    LEDGER_REAL_INSTRUCTION="$REAL_INSTRUCTION" \
    LEDGER_REAL_INSTRUCTION_HASH="$REAL_INSTRUCTION_HASH" \
    python3 - <<'PYEOF'
import json, os, sys, hashlib

def compute_entry_hash(entry, previous_hash):
    content = (
        previous_hash +
        entry.get("commit_sha", "pending") +
        entry.get("instruction_hash", "") +
        ",".join(sorted(entry.get("files", []))) +
        entry.get("timestamp", "")
    )
    return "sha256:" + hashlib.sha256(content.encode()).hexdigest()

try:
    lf          = os.environ['LEDGER_FILE']
    session_id  = os.environ['CHAIN_SESSION_ID']
    commit_sha  = os.environ['CHAIN_COMMIT_SHA']
    insertions  = int(os.environ.get('LEDGER_INSERTIONS', '0'))
    deletions   = int(os.environ.get('LEDGER_DELETIONS',  '0'))

    with open(lf) as f:
        ledger = json.load(f)

    chain = ledger.get('chains', {}).get(session_id, {})
    entries = chain.get('entries', [])

    updated = False
    for i in range(len(entries) - 1, -1, -1):
        entry = entries[i]
        if entry.get('commit_sha') == 'pending':
            entry['commit_sha'] = commit_sha
            entry['diff_stat']  = {'insertions': insertions, 'deletions': deletions}

            # Correct the instruction recorded by pre-commit from the stale
            # COMMIT_EDITMSG. Keep what pre-commit saw, so the discrepancy is
            # auditable rather than quietly overwritten.
            real_instr = os.environ.get('LEDGER_REAL_INSTRUCTION', '')
            real_hash  = os.environ.get('LEDGER_REAL_INSTRUCTION_HASH', '')
            if real_instr and entry.get('instruction_summary') != real_instr:
                entry['instruction_summary_precommit'] = entry.get('instruction_summary')
                entry['instruction_hash_precommit'] = entry.get('instruction_hash')
                entry['instruction_corrected_at'] = 'post-commit'
            if real_instr:
                entry['instruction_summary'] = real_instr
            if real_hash:
                entry['instruction_hash'] = real_hash
            
            if i > 0:
                previous_hash = entries[i-1]['entry_hash']
            else:
                previous_hash = chain['started_at']
            
            entry['entry_hash'] = compute_entry_hash(entry, previous_hash)
            chain['chain_hash'] = entry['entry_hash']
            updated = True
            break

    if updated:
        with open(lf, 'w') as f:
            json.dump(ledger, f, indent=2)
            f.write('\n')
    sys.exit(0)
except Exception as e:
    print(f'[ledger-finalize] updater failed: {e}', file=sys.stderr)
    sys.exit(1)
PYEOF
fi

# Auto-Seal if commit is signed (human intent)
if [[ "$COMMIT_SIG_STATUS" != "N" ]] && [[ ! "$COMMIT_MSG" =~ ^Seal\ agent\ work: ]]; then
    echo "[ledger-finalize] Detected signed commit. Auto-sealing session: $AGENT_SESSION_ID"
    "$LEDGER_CLI" seal --session "$AGENT_SESSION_ID" --force || true
fi

rm -f "${GIT_DIR}/ledger-session-id.env"
exit 0
